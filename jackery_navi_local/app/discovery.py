"""Home Assistant MQTT Discovery manager for Jackery Navi 2000 sensors, diagnostics and controls."""

from __future__ import annotations

import datetime
import json
import logging
import math
from typing import Any, Callable, Dict, Set

from .registers import (
    BMS_ALARM_A_BITS,
    BMS_ALARM_B_BITS,
    BMS_ALARM_C_BITS,
    BMS_ALARM_D_BITS,
    CELL_BAL_BASE_ID,
    CELL_COUNT_MAX,
    CELL_TEMP_BASE_ID,
    CELL_VOLT_BASE_ID,
    DISABLED_BY_DEFAULT_IDS,
    ENABLE_CONFIG_BITS,
    EMS_ALARM_BITS,
    EMS_FAULT_BITS,
    HIST_15D_CHARGE_BASE_ID,
    HIST_15D_DAYS,
    HIST_15D_DISCHARGE_BASE_ID,
    KNOWN_SENSORS,
    LIFETIME_MONOTONIC_IDS,
    PCS_ALARM_A_BITS,
    PCS_ALARM_B_BITS,
    PCS_ALARM_C_BITS,
    PCS_ALARM_D_BITS,
    ROUTINE_ALARM_REPORT_IDS,
    STACK_HIST_15D_CHARGE_BASE_ID,
    STACK_HIST_15D_DISCHARGE_BASE_ID,
    TEXT_REGISTER_IDS,
    decode_active_bits,
    decode_alarm_register_text,
    decode_bitmask,
    decode_csq_signed,
    decode_pcs_error_code,
    get_module_prefix,
    is_invalid_sentinel,
    scale_register_value,
    should_retain,
)

logger = logging.getLogger("jackery.discovery")

AVAILABILITY_TOPIC = "jackery_local/app/availability"

MODES = [
    "Automatik (Nulleinspeisung)",
    "Netz-Ladung bis Ziel-SOC",
    "Akku halten (Nur PV)",
    "Manuelle Ausgabe (Festwert)",
]

AFTER_CHARGE_MODES = [
    "Automatik (Nulleinspeisung)",
    "Akku halten (Nur PV)",
]

# Scalar diagnostics tracked for the hw_diagnostics summary entity
_DIAG_SCALAR_MAP: Dict[str, str] = {
    "25166849": "ems_hw_version",
    "25167873": "ems_fw_version",
    "25749505": "wifi_fw_version",
    "25753601": "bootloader_version",
    "58722305": "pcs_fw_version",
    "59592705": "pcs_safety_fw_version",
    "41945089": "bms_fw_version",
    "37824513": "cycle_num",
    "37837825": "fan",
    "37838849": "heat_film",
    "37832705": "main_relay",
    "37834753": "chag_mos",
    "37835777": "dischag_mos",
    "55222273": "total_run_time_h",
    "50396161": "power_factor",
    "50393089": "apparent_power_va",
    "50395137": "reactive_power_var",
    "50397185": "active_p_l1_w",
    "55192577": "p_limit_state",
    "51011585": "iso_pcs_kohm",
    "37829633": "iso_bms_pos_kohm",
    "37830657": "iso_bms_neg_kohm",
    "37806081": "max_cell_u_idx",
    "37808129": "min_cell_u_idx",
    "37803009": "bms_soh",
    "37804033": "bms_avg_cell_mv",
    "21542913": "power_packs",
    "21547009": "ct_conn_status",
    "21550081": "rated_energy_wh",
    "21554177": "system_soh",
    "23134209": "anti_backflow",
    "23150593": "dynamic_mode",
    "33614849": "bms_max_cell_t",
}


class DiscoveryManager:
    """Publishes HA MQTT Discovery configs, parsed sensor states, cell & HW diagnostics."""

    def __init__(
        self,
        publish_fn: Callable[[str, str, bool], None],
        discovery_prefix: str = "homeassistant",
        device_name: str = "Jackery Navi 2000",
        publish_unknown: bool = False,
        enable_controller: bool = True,
        max_ac_limit_w: int = 800,
    ):
        self.publish = publish_fn
        self.prefix = discovery_prefix
        self.device_name = device_name
        self.publish_unknown = publish_unknown
        self.enable_controller = enable_controller
        self.max_ac_limit_w = max(800, min(1200, int(max_ac_limit_w)))
        self._published_sensors: Set[str] = set()
        self._published_controls_for: Set[str] = set()

        # Monotonicity guard state (kept across broker reconnects)
        self._last_monotonic_values: Dict[str, float] = {}

        # Individual 16S cell aggregator & STACK fallback
        self._cell_voltages: Dict[int, int] = {}
        self._cell_balancing: Dict[int, int] = {}
        self._cell_temps: Dict[int, float] = {}
        self._stack_cell_max_mv: int = 0
        self._stack_cell_min_mv: int = 0
        self._stack_cell_avg_mv: int = 0

        # Publish deduplication for sensor values (reduces HA Recorder churn)
        self._last_published_sensor_values: Dict[str, str] = {}

        # Hardware diagnostics & decoded bitmasks
        self._diag_state: Dict[str, Any] = {}
        self._fault_raw: int = 0
        self._alarm_raw: int = 0
        self._enable_config_raw: int | None = None
        self._pcs_alarm_raw: Dict[str, int] = {}
        self._bms_alarm_raw: Dict[str, int] = {}

        # Hardware 15-day battery energy history (Wh, indexed by days_ago 0..14)
        self._hist_bms_charge_wh: Dict[int, int] = {}
        self._hist_bms_discharge_wh: Dict[int, int] = {}
        self._hist_stack_charge_wh: Dict[int, int] = {}
        self._hist_stack_discharge_wh: Dict[int, int] = {}
        self._last_published_history_sig: str = ""

    def reset_cache(self) -> None:
        """Clear discovery cache on MQTT reconnect while preserving guards & snapshots."""
        self._published_sensors.clear()
        self._published_controls_for.clear()
        self._last_published_sensor_values.clear()
        self._last_published_history_sig = ""

    def clear_value_cache(self) -> None:
        """Clear publish deduplication cache (e.g. on HA Core reconnect) so live non-retained sensors re-publish."""
        self._last_published_sensor_values.clear()

    def _device_block(self, gw_sn: str) -> Dict[str, Any]:
        return {
            "identifiers": [f"jackery_navi_{gw_sn}"],
            "name": self.device_name,
            "manufacturer": "Jackery",
            "model": "Navi 2000",
            "serial_number": gw_sn,
        }

    def publish_control_entities(self, gw_sn: str) -> None:
        """Publish all App-managed control, cell-overview & diagnostic entities."""
        if not gw_sn or gw_sn in self._published_controls_for:
            return
        dev = self._device_block(gw_sn)
        base = f"jackery_local/{gw_sn}"
        avail = AVAILABILITY_TOPIC

        entities = [
            # Bridge & connectivity diagnostics (always published)
            (
                "switch",
                "cloud_bridge",
                {
                    "name": "Cloud-Bridge",
                    "unique_id": f"jackery_local_{gw_sn}_cloud_bridge",
                    "command_topic": f"{base}/ctrl/cloud_bridge/set",
                    "state_topic": f"{base}/ctrl/cloud_bridge/state",
                    "availability_topic": avail,
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:cloud-sync",
                    "entity_category": "config",
                },
            ),
            (
                "binary_sensor",
                "cloud_connected",
                {
                    "name": "Cloud Verbunden",
                    "unique_id": f"jackery_local_{gw_sn}_cloud_connected",
                    "state_topic": f"{base}/diag/cloud_connected",
                    "availability_topic": avail,
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "connectivity",
                    "icon": "mdi:cloud-check-outline",
                    "entity_category": "diagnostic",
                },
            ),
            (
                "sensor",
                "cloud_status",
                {
                    "name": "Cloud-Bridge Status",
                    "unique_id": f"jackery_local_{gw_sn}_cloud_status",
                    "state_topic": f"{base}/diag/cloud_status",
                    "json_attributes_topic": f"{base}/diag/cloud_attributes",
                    "availability_topic": avail,
                    "icon": "mdi:cloud-outline",
                    "entity_category": "diagnostic",
                },
            ),
            (
                "binary_sensor",
                "device_online",
                {
                    "name": "Gerät Online",
                    "unique_id": f"jackery_local_{gw_sn}_device_online",
                    "state_topic": f"{base}/diag/device_online",
                    "availability_topic": avail,
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "connectivity",
                    "entity_category": "diagnostic",
                },
            ),
            # Cell-balance & Hardware Diagnostics summary entities
            (
                "sensor",
                "cell_overview",
                {
                    "name": "Zell-Balance Übersicht",
                    "unique_id": f"jackery_local_{gw_sn}_cell_overview",
                    "state_topic": f"{base}/diag/cell_overview",
                    "json_attributes_topic": f"{base}/diag/cell_overview_attrs",
                    "availability_topic": avail,
                    "unit_of_measurement": "mV",
                    "device_class": "voltage",
                    "state_class": "measurement",
                    "icon": "mdi:battery-check",
                },
            ),
            (
                "sensor",
                "hw_diagnostics",
                {
                    "name": "Hardware-Diagnose & Flags",
                    "unique_id": f"jackery_local_{gw_sn}_hw_diagnostics",
                    "state_topic": f"{base}/diag/hw_diagnostics",
                    "json_attributes_topic": f"{base}/diag/hw_diagnostics_attrs",
                    "availability_topic": avail,
                    "icon": "mdi:chip",
                    "entity_category": "diagnostic",
                },
            ),
            (
                "button",
                "refresh_diagnostics",
                {
                    "name": "Diagnose & Zellen abfragen",
                    "unique_id": f"jackery_local_{gw_sn}_refresh_diagnostics",
                    "command_topic": f"{base}/ctrl/refresh_diag/set",
                    "availability_topic": avail,
                    "payload_press": "PRESS",
                    "icon": "mdi:refresh",
                    "entity_category": "diagnostic",
                },
            ),
            (
                "sensor",
                "battery_15d_history",
                {
                    "name": "Akku 15-Tage-Statistik",
                    "unique_id": f"jackery_local_{gw_sn}_battery_15d_history",
                    "state_topic": f"{base}/diag/battery_15d_history",
                    "json_attributes_topic": f"{base}/diag/battery_15d_history_attrs",
                    "availability_topic": avail,
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "icon": "mdi:chart-bar",
                    "suggested_display_precision": 2,
                },
            ),
        ]

        if self.enable_controller:
            entities.extend(
                [
                    (
                        "select",
                        "operating_mode",
                        {
                            "name": "Steuerungsmodus",
                            "unique_id": f"jackery_local_{gw_sn}_operating_mode",
                            "command_topic": f"{base}/ctrl/mode/set",
                            "state_topic": f"{base}/ctrl/mode/state",
                            "availability_topic": avail,
                            "options": MODES,
                            "icon": "mdi:battery-sync",
                        },
                    ),
                    (
                        "select",
                        "after_charge_mode",
                        {
                            "name": "Nach Netz-Ladung",
                            "unique_id": f"jackery_local_{gw_sn}_after_charge_mode",
                            "command_topic": f"{base}/ctrl/after_charge/set",
                            "state_topic": f"{base}/ctrl/after_charge/state",
                            "availability_topic": avail,
                            "options": AFTER_CHARGE_MODES,
                            "icon": "mdi:arrow-right-circle-outline",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "number",
                        "ac_limit_target",
                        {
                            "name": "AC-Ausgangslimit Soll",
                            "unique_id": f"jackery_local_{gw_sn}_ac_limit_target",
                            "command_topic": f"{base}/ctrl/ac_limit/set",
                            "state_topic": f"{base}/ctrl/ac_limit/state",
                            "availability_topic": avail,
                            "min": 600,
                            "max": self.max_ac_limit_w,
                            "step": 50,
                            "mode": "slider",
                            "unit_of_measurement": "W",
                            "device_class": "power",
                            "icon": "mdi:speedometer",
                        },
                    ),
                    (
                        "number",
                        "charge_target_soc",
                        {
                            "name": "Netz-Ladung Ziel-SOC",
                            "unique_id": f"jackery_local_{gw_sn}_charge_target_soc",
                            "command_topic": f"{base}/ctrl/charge_target_soc/set",
                            "state_topic": f"{base}/ctrl/charge_target_soc/state",
                            "availability_topic": avail,
                            "min": 20,
                            "max": 100,
                            "step": 5,
                            "mode": "slider",
                            "unit_of_measurement": "%",
                            "icon": "mdi:battery-charging-80",
                        },
                    ),
                    (
                        "number",
                        "manual_output_w",
                        {
                            "name": "Manuelle Ausgabe (Festwert)",
                            "unique_id": f"jackery_local_{gw_sn}_manual_output_w",
                            "command_topic": f"{base}/ctrl/manual_output/set",
                            "state_topic": f"{base}/ctrl/manual_output/state",
                            "availability_topic": avail,
                            "min": 0,
                            "max": self.max_ac_limit_w,
                            "step": 10,
                            "mode": "slider",
                            "unit_of_measurement": "W",
                            "device_class": "power",
                            "icon": "mdi:flash",
                        },
                    ),
                    (
                        "number",
                        "soc_min",
                        {
                            "name": "Entladegrenze (SOC Min)",
                            "unique_id": f"jackery_local_{gw_sn}_soc_min",
                            "command_topic": f"{base}/ctrl/soc_min/set",
                            "state_topic": f"{base}/ctrl/soc_min/state",
                            "availability_topic": avail,
                            "min": 10,
                            "max": 50,
                            "step": 5,
                            "mode": "slider",
                            "unit_of_measurement": "%",
                            "icon": "mdi:battery-arrow-down",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "number",
                        "soc_max",
                        {
                            "name": "Ladeobergrenze (SOC Max)",
                            "unique_id": f"jackery_local_{gw_sn}_soc_max",
                            "command_topic": f"{base}/ctrl/soc_max/set",
                            "state_topic": f"{base}/ctrl/soc_max/state",
                            "availability_topic": avail,
                            "min": 20,
                            "max": 100,
                            "step": 5,
                            "mode": "slider",
                            "unit_of_measurement": "%",
                            "icon": "mdi:battery-arrow-up",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "switch",
                        "eps_outlet",
                        {
                            "name": "EPS Notstromsteckdose",
                            "unique_id": f"jackery_local_{gw_sn}_eps_outlet",
                            "command_topic": f"{base}/ctrl/eps/set",
                            "state_topic": f"{base}/ctrl/eps/state",
                            "availability_topic": avail,
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:power-socket-de",
                        },
                    ),
                    # Extended device controls
                    (
                        "button",
                        "device_reboot",
                        {
                            "name": "Gerät Neu starten",
                            "unique_id": f"jackery_local_{gw_sn}_device_reboot",
                            "command_topic": f"{base}/ctrl/reboot/set",
                            "availability_topic": avail,
                            "payload_press": "PRESS",
                            "icon": "mdi:restart-alert",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "switch",
                        "device_standby",
                        {
                            "name": "Gerät Standby",
                            "unique_id": f"jackery_local_{gw_sn}_device_standby",
                            "command_topic": f"{base}/ctrl/standby/set",
                            "state_topic": f"{base}/ctrl/standby/state",
                            "availability_topic": avail,
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:power-sleep",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "switch",
                        "auto_standby",
                        {
                            "name": "Auto-Standby (Low-Power)",
                            "unique_id": f"jackery_local_{gw_sn}_auto_standby",
                            "command_topic": f"{base}/ctrl/auto_standby/set",
                            "state_topic": f"{base}/ctrl/auto_standby/state",
                            "availability_topic": avail,
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:sleep",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "switch",
                        "deep_standby_2h",
                        {
                            "name": "2h Deep-Standby Abschaltung",
                            "unique_id": f"jackery_local_{gw_sn}_deep_standby_2h",
                            "command_topic": f"{base}/ctrl/deep_standby_2h/set",
                            "state_topic": f"{base}/ctrl/deep_standby_2h/state",
                            "availability_topic": avail,
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:timer-off-outline",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "switch",
                        "anti_backflow",
                        {
                            "name": "Rückfluss-Sperre (Anti-Backflow)",
                            "unique_id": f"jackery_local_{gw_sn}_anti_backflow",
                            "command_topic": f"{base}/ctrl/anti_backflow/set",
                            "state_topic": f"{base}/ctrl/anti_backflow/state",
                            "availability_topic": avail,
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:transmission-tower-off",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "number",
                        "feed_power_limit",
                        {
                            "name": "Netzeinspeise-Überschusslimit",
                            "unique_id": f"jackery_local_{gw_sn}_feed_power_limit",
                            "command_topic": f"{base}/ctrl/feed_power_limit/set",
                            "state_topic": f"{base}/ctrl/feed_power_limit/state",
                            "availability_topic": avail,
                            "min": 0,
                            "max": self.max_ac_limit_w,
                            "step": 10,
                            "mode": "slider",
                            "unit_of_measurement": "W",
                            "device_class": "power",
                            "icon": "mdi:transmission-tower-export",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "number",
                        "force_charge_start_soc",
                        {
                            "name": "Zwangsladung Start-SOC",
                            "unique_id": f"jackery_local_{gw_sn}_force_charge_start_soc",
                            "command_topic": f"{base}/ctrl/force_charge_start_soc/set",
                            "state_topic": f"{base}/ctrl/force_charge_start_soc/state",
                            "availability_topic": avail,
                            "min": 1,
                            "max": 30,
                            "step": 1,
                            "mode": "slider",
                            "unit_of_measurement": "%",
                            "icon": "mdi:battery-alert",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "number",
                        "force_charge_end_soc",
                        {
                            "name": "Zwangsladung Ende-SOC",
                            "unique_id": f"jackery_local_{gw_sn}_force_charge_end_soc",
                            "command_topic": f"{base}/ctrl/force_charge_end_soc/set",
                            "state_topic": f"{base}/ctrl/force_charge_end_soc/state",
                            "availability_topic": avail,
                            "min": 10,
                            "max": 100,
                            "step": 5,
                            "mode": "slider",
                            "unit_of_measurement": "%",
                            "icon": "mdi:battery-charging-50",
                            "entity_category": "config",
                        },
                    ),
                    (
                        "sensor",
                        "controller_setpoint",
                        {
                            "name": "Regler Sollwert (PCS Direkt)",
                            "unique_id": f"jackery_local_{gw_sn}_controller_setpoint",
                            "state_topic": f"{base}/diag/setpoint_w",
                            "availability_topic": avail,
                            "unit_of_measurement": "W",
                            "device_class": "power",
                            "state_class": "measurement",
                            "icon": "mdi:math-integral",
                        },
                    ),
                    (
                        "sensor",
                        "polling_mode",
                        {
                            "name": "Polling-Modus",
                            "unique_id": f"jackery_local_{gw_sn}_polling_mode",
                            "state_topic": f"{base}/diag/polling_mode",
                            "availability_topic": avail,
                            "icon": "mdi:radar",
                            "entity_category": "diagnostic",
                        },
                    ),
                ]
            )

        for domain, obj_id, cfg in entities:
            cfg["device"] = dev
            topic = f"{self.prefix}/{domain}/jackery_local_{gw_sn}/{obj_id}/config"
            self.publish(topic, json.dumps(cfg, separators=(",", ":")), True)

        self.publish(avail, "online", True)
        self._published_controls_for.add(gw_sn)
        logger.info("Published HA MQTT Discovery control entities for %s", gw_sn)

    def _ensure_sensor_discovered(self, dev_sn: str, gw_sn: str, sensor_id: str, default_name: str = "") -> str:
        sensor_key = f"{dev_sn}_{sensor_id}"
        state_topic = f"jackery_local/{gw_sn}/parsed/{dev_sn}/{sensor_id}"

        if sensor_key not in self._published_sensors:
            mod_prefix = get_module_prefix(dev_sn)
            meta = KNOWN_SENSORS.get(sensor_id)
            display_name = (
                f"[{mod_prefix}] {meta['name']}"
                if meta
                else f"[{mod_prefix}] {default_name or f'Register {sensor_id}'}"
            )
            cfg: Dict[str, Any] = {
                "name": display_name,
                "unique_id": f"jackery_local_{sensor_key}",
                "state_topic": state_topic,
                "device": self._device_block(gw_sn),
            }
            if meta:
                if meta.get("unit"):
                    cfg["unit_of_measurement"] = meta["unit"]
                if meta.get("dev_cls"):
                    cfg["device_class"] = meta["dev_cls"]
                if meta.get("st_cls"):
                    cfg["state_class"] = meta["st_cls"]
                if meta.get("icon"):
                    cfg["icon"] = meta["icon"]
                if meta.get("entity_category"):
                    cfg["entity_category"] = meta["entity_category"]
            if sensor_id in DISABLED_BY_DEFAULT_IDS:
                cfg["enabled_by_default"] = False

            disc_topic = f"{self.prefix}/sensor/jackery_local_{dev_sn}/{sensor_id}/config"
            self.publish(disc_topic, json.dumps(cfg, separators=(",", ":")), True)
            self._published_sensors.add(sensor_key)

        return state_topic

    def _ingest_cell_multipoint(self, s_id: str, raw: str, num_val: float) -> bool:
        """Capture 16S individual cell registers into the cell-overview aggregator."""
        try:
            pid = int(s_id)
        except ValueError:
            return False

        if CELL_VOLT_BASE_ID <= pid < CELL_VOLT_BASE_ID + CELL_COUNT_MAX:
            idx = pid - CELL_VOLT_BASE_ID
            mv = int(round(num_val))
            if 500 <= mv <= 5000:
                self._cell_voltages[idx] = mv
            return True

        if CELL_BAL_BASE_ID <= pid < CELL_BAL_BASE_ID + CELL_COUNT_MAX:
            idx = pid - CELL_BAL_BASE_ID
            self._cell_balancing[idx] = 1 if int(round(num_val)) != 0 else 0
            return True

        if CELL_TEMP_BASE_ID <= pid < CELL_TEMP_BASE_ID + CELL_COUNT_MAX:
            idx = pid - CELL_TEMP_BASE_ID
            temp_c = num_val
            # Auto-detect deci-°C integers (e.g. 201 -> 20.1 °C) when matching BMS max cell temp
            ref_max_t = self._diag_state.get("bms_max_cell_t")
            if "." not in raw and ref_max_t is not None:
                if abs((num_val / 10.0) - float(ref_max_t)) < abs(num_val - float(ref_max_t)):
                    temp_c = round(num_val / 10.0, 1)
            elif abs(num_val) > 100.0:
                temp_c = round(num_val / 10.0, 1)
            if -60.0 <= temp_c <= 150.0:
                self._cell_temps[idx] = round(temp_c, 1)
            return True

        return False

    def _publish_cell_overview(self, gw_sn: str) -> None:
        sorted_v_keys = sorted(self._cell_voltages.keys())
        voltages = [self._cell_voltages[k] for k in sorted_v_keys]
        balancing = [self._cell_balancing.get(k, 0) for k in sorted_v_keys] if sorted_v_keys else [
            self._cell_balancing[k] for k in sorted(self._cell_balancing.keys())
        ]
        temps = [self._cell_temps[k] for k in sorted(self._cell_temps.keys())]

        if len(voltages) >= 2:
            min_mv = min(voltages)
            max_mv = max(voltages)
            avg_mv = round(sum(voltages) / len(voltages), 1)
            delta_mv = max_mv - min_mv
        elif self._stack_cell_max_mv > 0 and self._stack_cell_min_mv > 0:
            min_mv = self._stack_cell_min_mv
            max_mv = self._stack_cell_max_mv
            avg_mv = self._stack_cell_avg_mv or round((min_mv + max_mv) / 2.0, 1)
            delta_mv = max(0, max_mv - min_mv)
        else:
            min_mv = max_mv = avg_mv = delta_mv = 0

        attrs = {
            "voltages_mv": voltages,
            "cell_indices": [k + 1 for k in sorted_v_keys],
            "balancing": balancing,
            "balancing_active": any(b != 0 for b in balancing),
            "temps_c": temps,
            "min_mv": min_mv,
            "max_mv": max_mv,
            "avg_mv": avg_mv,
            "delta_mv": delta_mv,
            "cell_count": len(voltages),
            "stack_max_mv": self._stack_cell_max_mv,
            "stack_min_mv": self._stack_cell_min_mv,
            "stack_avg_mv": self._stack_cell_avg_mv,
        }
        base = f"jackery_local/{gw_sn}/diag"
        self.publish(f"{base}/cell_overview", str(delta_mv), True)
        self.publish(f"{base}/cell_overview_attrs", json.dumps(attrs, separators=(",", ":")), True)

    def _publish_hw_diagnostics(self, gw_sn: str) -> None:
        fault_flags = decode_bitmask(self._fault_raw, EMS_FAULT_BITS)
        alarm_flags = decode_bitmask(self._alarm_raw, EMS_ALARM_BITS)
        fault_active = [k for k, v in fault_flags.items() if v]
        alarm_active = [k for k, v in alarm_flags.items() if v]

        if fault_active or self._fault_raw != 0:
            state_txt = "Fehler"
        elif alarm_active or self._alarm_raw != 0:
            state_txt = "Alarm"
        else:
            state_txt = "OK"

        enable_flags = (
            decode_bitmask(self._enable_config_raw, ENABLE_CONFIG_BITS)
            if self._enable_config_raw is not None
            else {}
        )
        pcs_alarm_details = (
            decode_active_bits(self._pcs_alarm_raw.get("a", 0), PCS_ALARM_A_BITS, "A")
            + decode_active_bits(self._pcs_alarm_raw.get("b", 0), PCS_ALARM_B_BITS, "B")
            + decode_active_bits(self._pcs_alarm_raw.get("c", 0), PCS_ALARM_C_BITS, "C")
            + decode_active_bits(self._pcs_alarm_raw.get("d", 0), PCS_ALARM_D_BITS, "D")
        )
        bms_alarm_details = (
            decode_active_bits(self._bms_alarm_raw.get("a", 0), BMS_ALARM_A_BITS, "BMS-A")
            + decode_active_bits(self._bms_alarm_raw.get("b", 0), BMS_ALARM_B_BITS, "BMS-B")
            + decode_active_bits(self._bms_alarm_raw.get("c", 0), BMS_ALARM_C_BITS, "BMS-C")
            + decode_active_bits(self._bms_alarm_raw.get("d", 0), BMS_ALARM_D_BITS, "BMS-D")
        )
        pcs_error_raw = self._pcs_alarm_raw.get("err", 0)
        pcs_error_text = decode_pcs_error_code(pcs_error_raw)
        attrs = {
            **self._diag_state,
            "fault_raw": self._fault_raw,
            "fault_active": fault_active,
            "alarm_raw": self._alarm_raw,
            "alarm_active": alarm_active,
            "pcs_alarm_a_raw": self._pcs_alarm_raw.get("a", 0),
            "pcs_alarm_b_raw": self._pcs_alarm_raw.get("b", 0),
            "pcs_alarm_c_raw": self._pcs_alarm_raw.get("c", 0),
            "pcs_alarm_d_raw": self._pcs_alarm_raw.get("d", 0),
            "pcs_error_raw": pcs_error_raw,
            "pcs_error_text": pcs_error_text,
            "pcs_alarm_details": pcs_alarm_details,
            "bms_alarm_raw": dict(self._bms_alarm_raw),
            "bms_alarm_details": bms_alarm_details,
            "enable_config_raw": self._enable_config_raw,
            "enable_config_flags": enable_flags,
        }
        base = f"jackery_local/{gw_sn}/diag"
        self.publish(f"{base}/hw_diagnostics", state_txt, True)
        self.publish(f"{base}/hw_diagnostics_attrs", json.dumps(attrs, separators=(",", ":")), True)

    def _ingest_history_15d(self, s_id: str, num_val: float) -> bool:
        """Capture hardware 15-day battery charge/discharge registers (Wh) into the aggregator."""
        try:
            pid = int(s_id)
        except ValueError:
            return False

        wh = max(0, int(round(num_val)))
        if HIST_15D_CHARGE_BASE_ID <= pid < HIST_15D_CHARGE_BASE_ID + HIST_15D_DAYS:
            self._hist_bms_charge_wh[pid - HIST_15D_CHARGE_BASE_ID] = wh
            return True
        if HIST_15D_DISCHARGE_BASE_ID <= pid < HIST_15D_DISCHARGE_BASE_ID + HIST_15D_DAYS:
            self._hist_bms_discharge_wh[pid - HIST_15D_DISCHARGE_BASE_ID] = wh
            return True
        if STACK_HIST_15D_CHARGE_BASE_ID <= pid < STACK_HIST_15D_CHARGE_BASE_ID + HIST_15D_DAYS:
            self._hist_stack_charge_wh[pid - STACK_HIST_15D_CHARGE_BASE_ID] = wh
            return True
        if STACK_HIST_15D_DISCHARGE_BASE_ID <= pid < STACK_HIST_15D_DISCHARGE_BASE_ID + HIST_15D_DAYS:
            self._hist_stack_discharge_wh[pid - STACK_HIST_15D_DISCHARGE_BASE_ID] = wh
            return True
        return False

    def _publish_battery_15d_history(self, gw_sn: str) -> None:
        now_local = datetime.datetime.now().astimezone()
        today = now_local.date()
        days = []
        total_chg_wh = 0
        total_dis_wh = 0
        active_days = 0

        for days_ago in range(HIST_15D_DAYS - 1, -1, -1):
            chg_wh = self._hist_bms_charge_wh.get(days_ago, self._hist_stack_charge_wh.get(days_ago, 0))
            dis_wh = self._hist_bms_discharge_wh.get(days_ago, self._hist_stack_discharge_wh.get(days_ago, 0))
            day_date = today - datetime.timedelta(days=days_ago)
            total_chg_wh += chg_wh
            total_dis_wh += dis_wh
            if chg_wh > 0 or dis_wh > 0:
                active_days += 1
            days.append(
                {
                    "date": day_date.isoformat(),
                    "label": day_date.strftime("%d.%m."),
                    "days_ago": days_ago,
                    "charge_wh": chg_wh,
                    "discharge_wh": dis_wh,
                    "charge_kwh": round(chg_wh / 1000.0, 3),
                    "discharge_kwh": round(dis_wh / 1000.0, 3),
                }
            )

        sum_chg_kwh = round(total_chg_wh / 1000.0, 2)
        sum_dis_kwh = round(total_dis_wh / 1000.0, 2)
        eff_pct = round((total_dis_wh / total_chg_wh) * 100.0, 1) if total_chg_wh > 0 else None
        today_entry = days[-1]

        sig = json.dumps(days, separators=(",", ":"))
        if sig == self._last_published_history_sig:
            return
        self._last_published_history_sig = sig

        attrs = {
            "days": days,
            "sum_charge_kwh": sum_chg_kwh,
            "sum_discharge_kwh": sum_dis_kwh,
            "avg_charge_kwh": round(total_chg_wh / 1000.0 / HIST_15D_DAYS, 2),
            "avg_discharge_kwh": round(total_dis_wh / 1000.0 / HIST_15D_DAYS, 2),
            "efficiency_pct": eff_pct,
            "today_charge_kwh": today_entry["charge_kwh"],
            "today_discharge_kwh": today_entry["discharge_kwh"],
            "active_days": active_days,
            "updated": now_local.isoformat(timespec="seconds"),
        }
        base = f"jackery_local/{gw_sn}/diag"
        self.publish(f"{base}/battery_15d_history", str(sum_dis_kwh), True)
        self.publish(f"{base}/battery_15d_history_attrs", json.dumps(attrs, separators=(",", ":")), True)

    def _iter_meter_entries(self, info: Dict[str, Any], gw_sn: str) -> list[tuple[str, str, str]]:
        """Normalize both nested dev_list dicts and flat alarm_list 4-tuples into (dev_sn, s_id, raw)."""
        entries: list[tuple[str, str, str]] = []
        for list_key in ("dev_list", "alarm_list"):
            items = info.get(list_key, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, list):
                    # Flat alarm_list entry: [dev_sn, register_id, raw_value, timestamp]
                    if len(item) >= 3:
                        entries.append((str(item[0]), str(item[1]), str(item[2])))
                    continue
                if not isinstance(item, dict):
                    continue
                current_sn = str(item.get("dev_sn", gw_sn))
                meter_list = item.get("meter_list", [])
                if not isinstance(meter_list, list):
                    continue
                for meter in meter_list:
                    if not isinstance(meter, list):
                        continue
                    if len(meter) == 2:
                        entries.append((current_sn, str(meter[0]), str(meter[1])))
                    elif len(meter) >= 4:
                        entries.append((str(meter[0]), str(meter[1]), str(meter[2])))
        return entries

    def process_gateway_payload(self, payload: Dict[str, Any]) -> Dict[str, float]:
        """Parse an uplink gateway frame, publish HA sensor states, and return numeric metrics."""
        cmd = payload.get("cmd")
        info = payload.get("info", {})
        gw_sn = str(payload.get("gw_sn", ""))
        if not gw_sn or not isinstance(info, dict):
            return {}

        self.publish_control_entities(gw_sn)
        numeric_updates: Dict[str, float] = {}
        cells_dirty = False
        diag_dirty = False
        history_dirty = False

        if cmd == "alarm_report":
            al = info.get("alarm_list")
            only_routine = (
                isinstance(al, list)
                and len(al) > 0
                and all(isinstance(x, list) and len(x) >= 2 and str(x[1]) in ROUTINE_ALARM_REPORT_IDS for x in al)
            )
            if only_routine:
                logger.debug("Gateway routine alarm_report for %s (%d items)", gw_sn, len(al))
            else:
                logger.info("Gateway alarm_report for %s: %s", gw_sn, json.dumps(info, ensure_ascii=False))

        if cmd in ("data_report", "alarm_report", "data_get", "data_set"):
            for current_sn, s_id, raw in self._iter_meter_entries(info, gw_sn):
                str_val, num_val = scale_register_value(s_id, raw)

                if s_id not in TEXT_REGISTER_IDS:
                    if num_val is None or not math.isfinite(num_val) or is_invalid_sentinel(s_id, num_val):
                        continue

                    # Monotonicity guard on lifetime total_increasing counters
                    sensor_key = f"{current_sn}_{s_id}"
                    if s_id in LIFETIME_MONOTONIC_IDS:
                        prev = self._last_monotonic_values.get(sensor_key)
                        if prev is not None and num_val < (prev - 0.05):
                            logger.warning(
                                "Ignoring decreasing lifetime register %s (%s -> %s)",
                                sensor_key,
                                prev,
                                num_val,
                            )
                            continue
                        self._last_monotonic_values[sensor_key] = num_val

                    numeric_updates[s_id] = num_val

                    # Aggregate hardware 15-day battery history (never emit 60 individual sensors)
                    if self._ingest_history_15d(s_id, num_val):
                        history_dirty = True
                        continue

                    # Aggregate individual 16S cells
                    if self._ingest_cell_multipoint(s_id, raw, num_val):
                        cells_dirty = True

                    # Track STACK cell voltage aggregates as fallback
                    if s_id == "239134721":
                        self._stack_cell_max_mv = int(round(num_val))
                        cells_dirty = True
                    elif s_id == "239135745":
                        self._stack_cell_min_mv = int(round(num_val))
                        cells_dirty = True
                    elif s_id == "239136769":
                        self._stack_cell_avg_mv = int(round(num_val))
                        cells_dirty = True

                    # Track bitmasks & scalar diagnostics
                    if s_id == "21534721":
                        self._fault_raw = int(round(num_val)) & 0xFFFFFFFF
                        diag_dirty = True
                    elif s_id == "21535745":
                        self._alarm_raw = int(round(num_val)) & 0xFFFFFFFF
                        diag_dirty = True
                    elif s_id == "23375873":
                        self._enable_config_raw = int(round(num_val)) & 0xFFFFFFFF
                        diag_dirty = True
                    elif s_id in ("55193601", "55193602", "55193603", "55193613", "55194625"):
                        key_map = {"55193601": "a", "55193602": "b", "55193603": "c", "55193613": "d", "55194625": "err"}
                        self._pcs_alarm_raw[key_map[s_id]] = int(round(num_val)) & 0xFFFFFFFF
                        diag_dirty = True
                    elif s_id in ("37953537", "37953538", "37953539", "37953540"):
                        key_map = {"37953537": "a", "37953538": "b", "37953539": "c", "37953540": "d"}
                        self._bms_alarm_raw[key_map[s_id]] = int(round(num_val)) & 0xFFFFFFFF
                        diag_dirty = True
                    elif s_id in _DIAG_SCALAR_MAP:
                        self._diag_state[_DIAG_SCALAR_MAP[s_id]] = num_val
                        diag_dirty = True
                else:
                    if s_id in _DIAG_SCALAR_MAP and str_val:
                        self._diag_state[_DIAG_SCALAR_MAP[s_id]] = str_val
                        diag_dirty = True

                if s_id not in KNOWN_SENSORS and not self.publish_unknown:
                    continue

                publish_val = str_val
                if num_val is not None:
                    decoded_alarm = decode_alarm_register_text(s_id, int(round(num_val)))
                    if decoded_alarm is not None:
                        publish_val = decoded_alarm

                topic = self._ensure_sensor_discovered(current_sn, gw_sn, s_id)
                dedup_key = f"{current_sn}_{s_id}"
                if self._last_published_sensor_values.get(dedup_key) != publish_val:
                    self._last_published_sensor_values[dedup_key] = publish_val
                    self.publish(topic, publish_val, should_retain(s_id))

        elif cmd == "device_report":
            for key, val in info.items():
                if key in ("dev_list", "result", "reason"):
                    continue
                if key == "csq":
                    val_str = decode_csq_signed(val)
                else:
                    val_str = str(val)
                if not self.publish_unknown and key != "csq":
                    continue
                topic = self._ensure_sensor_discovered(gw_sn, gw_sn, key, default_name=f"System {key}")
                self.publish(topic, val_str, True)

        if cells_dirty:
            self._publish_cell_overview(gw_sn)
        if diag_dirty:
            self._publish_hw_diagnostics(gw_sn)
        if history_dirty:
            self._publish_battery_15d_history(gw_sn)

        return numeric_updates
