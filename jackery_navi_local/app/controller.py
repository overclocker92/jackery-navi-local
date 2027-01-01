"""All-in-One Jackery Navi 2000 Control Engine.

Implements:
- Zero-Export Controller via PCS Direct (register 52702209):
    * 6.0s deadtime guard with sign-guarded in-flight compensation up to 7.0s
    * 3.0s emergency brake with 0.95 one-shot gain on heavy steady-state load drops (|e| > 250W)
    * BMS low-SOC discharge hysteresis (+3% SOC unlock or observed battery discharge)
    * Reconnect-sync & 90s grid-sync startup anti-windup guard + 1-sample small-step edge debounce
    * Asymmetric P-gains (0.75 up / 0.85 down / 0.95 heavy steady drop) + deadband (+/- 15W around target)
- Operating modes: Automatik, Netz-Ladung bis Ziel-SOC, Akku halten, Festwert
- Dynamic AC Output Limit (600-800 W, opt-in up to 1200 W via EMS 23231489 -> PCS 56694785)
- Device controls: Reboot (22027265), Standby (23133185), Auto-Standby & 2h Deep-Standby via
  safe read-modify-write on feature-flag register (23375873), Anti-Backflow (23134209),
  Feed-in Power Limit (23286785), Force-Charge Start/End SOC (23143425/23144449)
- Verified config writes (echo check + up to 3 retries + targeted data_get reconciliation)
- Thermal protection (PCS / LFP cell temperature limits with 2 min hysteresis)
- Adaptive polling (2s active / 60s fast & 15m slow 16S cell diagnostics / auto PCS+BMS alarm poll)
- Optional AC outlet standby disconnect (saves 15-25W AC standby & enables Deep Standby)
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from .config import AppConfig
from .discovery import AFTER_CHARGE_MODES, MODES
from .fake_cloud import (
    build_cell_poll_payload,
    build_data_set_payload,
    build_history_poll_payloads,
    build_poll_payload,
    build_single_get_payload,
)
from .registers import POLL_ALARM_BMS_METERS, POLL_ALARM_PCS_METERS, scale_register_value

logger = logging.getLogger("jackery.controller")

# Consistent device-online timeout across tick() and is_device_online() (covers 10-min night heartbeat)
DEVICE_ONLINE_TIMEOUT_S = 900.0
# Post-reconnect window during which 60s grid-sync & initial startup ramp settle
VDE_STARTUP_WINDOW_S = 90.0
# BMS low-SOC discharge hysteresis unlock delta above soc_min (%)
BMS_DISCHARGE_UNLOCK_DELTA_PCT = 3.0
# Standby-disconnect SOC tolerance above soc_min (%) to absorb 1-2% LFP resting voltage rebound & HA restarts
STANDBY_SOC_TOLERANCE_PCT = 2.0
# Verified config write parameters
CONFIG_WRITE_RETRY_INTERVAL_S = 5.0
CONFIG_WRITE_MAX_ATTEMPTS = 3
# Periodic 16S cell diagnostics polling cadence (fast vs slow mode)
CELL_POLL_INTERVAL_S = 60.0
CELL_POLL_SLOW_INTERVAL_S = 900.0
# Periodic hardware 15-day battery history polling cadence (30 min; skipped in night_silent)
HISTORY_POLL_INTERVAL_S = 1800.0
# Feature-flag register (23375873) bit positions
BIT_AUTO_STANDBY = 1 << 2     # bit 2: Low-Power / Auto-Standby
BIT_DEEP_STANDBY_2H = 1 << 5  # bit 5: 2h Deep-Standby Shutdown


@dataclass
class DeviceTelemetry:
    soc: float = 0.0
    pv_w: float = 0.0
    ac_ist_w: float = 0.0
    bms_current_a: float = 0.0
    grid_voltage_v: float = 0.0
    pcs_state: int = 0  # 1=Active, 4=Standby
    pcs_temp_heatsink_c: float = 0.0
    pcs_temp_inverter_c: float = 0.0
    stack_cell_temp_max_c: float = 0.0
    ems_ac_limit_w: int = 800
    ems_device_mode: int = 2  # 2=Auto/Self-consumption, 3=AC Grid Charge
    eps_hw_on: bool = False
    standby_on: bool = False
    enable_config_mask: Optional[int] = None
    anti_backflow_on: bool = False
    feed_power_limit_w: int = 800
    force_charge_start_soc: int = 5
    force_charge_end_soc: int = 50
    last_seen_ts: float = 0.0


@dataclass
class ControllerState:
    mode: str = "Automatik (Nulleinspeisung)"
    after_charge_mode: str = "Automatik (Nulleinspeisung)"
    ac_limit_soll_w: int = 800
    charge_target_soc: int = 80
    manual_output_w: int = 0
    soc_min: int = 10
    soc_max: int = 100
    eps_on: bool = False
    standby_on: bool = False
    auto_standby: bool = False
    deep_standby_2h: bool = False
    anti_backflow_on: bool = False
    feed_power_limit_w: int = 800
    force_charge_start_soc: int = 5
    force_charge_end_soc: int = 50
    setpoint_w: int = 0
    last_setpoint_change_ts: float = 0.0
    last_setpoint_sent_ts: float = 0.0

    # External HA context
    sun_below_horizon: bool = False
    ac_outlet_on: bool = True
    ac_outlet_changed_ts: float = 0.0
    disconnect_snapshot_pending: bool = False
    reconnect_sync_pending: bool = False
    disconnected_for_idle: bool = False

    # Timers for hysteresis / thermal / standby
    standby_idle_since: Optional[float] = None
    reconnect_ready_since: Optional[float] = None
    pcs_overtemp_since: Optional[float] = None
    cell_charge_overtemp_since: Optional[float] = None
    cell_boost_overtemp_since: Optional[float] = None

    # Polling state
    last_poll_ts: float = 0.0
    last_cell_poll_ts: float = 0.0
    last_history_poll_ts: float = 0.0
    polling_mode_label: str = "slow"


def compute_zero_export_setpoint(
    grid_power_w: float,
    ac_ist_w: float,
    current_setpoint_w: int,
    max_available_w: float,
    dt_since_last_change_s: float,
    target_grid_w: float = 10.0,
    deadband_w: float = 15.0,
    ac_ist_rising: bool = False,
    allow_saturation_clamp: bool = True,
) -> Optional[int]:
    """Pure zero-export control law.

    Returns new integer setpoint (W) if an update should be applied, else None.
    """
    e_raw = grid_power_w - target_grid_w
    if abs(e_raw) <= deadband_w:
        return None

    in_flight = float(current_setpoint_w) - ac_ist_w
    ramp_reversal = (e_raw < -250.0 and in_flight > 50.0) or (e_raw > 250.0 and in_flight < -50.0)
    heavy_overexport = e_raw < -250.0 and current_setpoint_w > 0
    emergency_brake = dt_since_last_change_s >= 3.0 and (ramp_reversal or heavy_overexport)
    if dt_since_last_change_s < 6.0 and not emergency_brake:
        return None

    if max_available_w <= 0 and current_setpoint_w <= 0:
        return None

    if dt_since_last_change_s >= 6.0 and e_raw > 0 and in_flight >= 40.0:
        if (ac_ist_w + e_raw) >= (float(current_setpoint_w) - 30.0):
            if dt_since_last_change_s < 10.0 or ac_ist_rising or not allow_saturation_clamp:
                return None
            sat_cap = int(math.ceil(max(0.0, min(max_available_w, ac_ist_w + 60.0))))
            if abs(sat_cap - current_setpoint_w) < 10:
                return None
            return sat_cap

    if dt_since_last_change_s < 7.0 and (dt_since_last_change_s < 6.0 or abs(in_flight) >= 15.0):
        e = e_raw - in_flight
        if dt_since_last_change_s >= 6.0 and e * e_raw <= 0.0:
            return None
        basis = float(current_setpoint_w)
    else:
        e = e_raw
        basis = ac_ist_w

    if e < 0:
        p_gain = 0.95 if (e_raw < -250.0 and abs(in_flight) < 50.0) else 0.85
    else:
        p_gain = 0.75

    d_raw = e * p_gain
    if d_raw != 0 and abs(d_raw) < 10.0:
        d = 10.0 if d_raw > 0 else -10.0
    else:
        d = d_raw

    d = max(d, e) if e < 0 else min(d, e)
    raw_target = basis + d
    capped = int(math.ceil(max(0.0, min(max_available_w, raw_target))))

    if abs(capped - current_setpoint_w) < 10:
        return None
    return capped


def determine_poll_mode(
    tel: DeviceTelemetry,
    st: ControllerState,
    deep_standby_night_silence: bool = True,
) -> str:
    """Determine active polling mode: 'night_silent' | 'fast' | 'slow'."""
    charging_or_manual = st.mode in ("Netz-Ladung bis Ziel-SOC", "Manuelle Ausgabe (Festwert)")
    idle_silent = (
        st.disconnected_for_idle
        and not st.disconnect_snapshot_pending
        and tel.pv_w < 10.0
    )
    if (
        deep_standby_night_silence
        and not st.ac_outlet_on
        and (st.sun_below_horizon or idle_silent)
        and not charging_or_manual
        and not st.eps_on
    ):
        return "night_silent"

    energy_active = (
        tel.pv_w > 20.0
        or abs(tel.ac_ist_w) > 10.0
        or abs(tel.bms_current_a) > 1.0
        or st.setpoint_w > 10
        or charging_or_manual
    )
    return "fast" if energy_active else "slow"


class JackeryController:
    """Stateful control plane driving one Jackery Navi 2000 over local MQTT."""

    def __init__(
        self,
        config: AppConfig,
        publish_fn: Callable[[str, str, bool], None],
        set_outlet_fn: Optional[Callable[[bool], None]] = None,
    ):
        self.cfg = config
        self.publish = publish_fn
        self.set_outlet = set_outlet_fn
        self.gw_sn: str = config.gateway_sn
        self.product_key: str = "5VeFHt5hvJS"
        self.tel = DeviceTelemetry()
        self.st = ControllerState()
        self._state_file = os.path.join(config.data_dir, "controller_state.json")
        self._last_watchdog_ts: float = 0.0
        self._reconnect_voltage_seen_ts: Optional[float] = None
        self._last_published_online: Optional[bool] = None
        self._pending_initial_poll_ts: Optional[float] = None
        self._pending_cell_poll_ts: Optional[float] = None
        self._pending_history_poll_ts: Optional[float] = None
        self._saved_soc_max: Optional[int] = None
        self._stale_warned: bool = False
        self._outlet_seeded: bool = False
        self._last_wakeup_poll_ts: float = 0.0
        self._ac_ist_history: list[tuple[float, float]] = []
        self._bms_discharge_locked: bool = False
        self._small_pos_err_since: Optional[float] = None
        # Alarm-detail auto-poll state (triggers targeted PCS/BMS bitmask reads when EMS alarm/fault changes)
        self._last_ems_alarm_raw: Optional[int] = None
        self._last_ems_fault_raw: Optional[int] = None
        # Pending verified config writes: reg_id -> (dev_prefix, expected_raw, sent_ts, attempts)
        self._pending_writes: Dict[str, tuple[str, str, float, int]] = {}
        self._load_persisted_state()

    def _load_persisted_state(self) -> None:
        if not os.path.isfile(self._state_file):
            return
        try:
            with open(self._state_file, encoding="utf-8") as f:
                data = json.load(f)
            max_w = self.cfg.max_ac_limit_w
            if data.get("mode") in MODES:
                self.st.mode = str(data["mode"])
            if data.get("after_charge_mode") in AFTER_CHARGE_MODES:
                self.st.after_charge_mode = str(data["after_charge_mode"])
            if "ac_limit_soll_w" in data:
                self.st.ac_limit_soll_w = max(600, min(max_w, int(data["ac_limit_soll_w"])))
            if "charge_target_soc" in data:
                self.st.charge_target_soc = max(20, min(100, int(data["charge_target_soc"])))
            if "manual_output_w" in data:
                self.st.manual_output_w = max(0, min(max_w, int(data["manual_output_w"])))
            if "soc_min" in data:
                self.st.soc_min = max(10, min(50, int(data["soc_min"])))
            if "soc_max" in data:
                self.st.soc_max = max(20, min(100, int(data["soc_max"])))
            if self.st.soc_min >= self.st.soc_max:
                self.st.soc_min = min(self.st.soc_min, max(10, self.st.soc_max - 5))
            if data.get("saved_soc_max") is not None:
                self._saved_soc_max = max(20, min(100, int(data["saved_soc_max"])))
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
            logger.warning("Could not load persisted controller state: %s", e)

    def _save_persisted_state(self) -> None:
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            tmp = f"{self._state_file}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "mode": self.st.mode,
                        "after_charge_mode": self.st.after_charge_mode,
                        "ac_limit_soll_w": self.st.ac_limit_soll_w,
                        "charge_target_soc": self.st.charge_target_soc,
                        "manual_output_w": self.st.manual_output_w,
                        "soc_min": self.st.soc_min,
                        "soc_max": self.st.soc_max,
                        "saved_soc_max": self._saved_soc_max,
                    },
                    f,
                    indent=2,
                )
            os.replace(tmp, self._state_file)
        except OSError as e:
            logger.warning("Could not persist controller state: %s", e)

    def set_device_identity(self, gw_sn: str, product_key: Optional[str] = None) -> None:
        if gw_sn:
            self.gw_sn = gw_sn
        if product_key and product_key != "device":
            self.product_key = product_key

    def _cloud_topic(self) -> str:
        return f"v1/iot_gw/cloud/{self.product_key}/{self.gw_sn}"

    def _send_data_set(self, dev_prefix: str, meter_pairs: list[list[str]]) -> None:
        if not self.gw_sn:
            return
        payload = build_data_set_payload(self.gw_sn, dev_prefix, meter_pairs)
        self.publish(self._cloud_topic(), payload, False)

    def _send_data_get(self, dev_prefix: str, meter_ids: list[str]) -> None:
        if not self.gw_sn:
            return
        payload = build_single_get_payload(self.gw_sn, dev_prefix, meter_ids)
        self.publish(self._cloud_topic(), payload, False)

    def _send_verified_config(self, dev_prefix: str, reg_id: str, raw_val: str) -> None:
        """Send a config write and track it for echo confirmation + bounded retries."""
        if not self.gw_sn:
            return
        now = time.monotonic()
        self._send_data_set(dev_prefix, [[reg_id, str(raw_val)]])
        self._pending_writes[reg_id] = (dev_prefix, str(raw_val), now, 1)

    def _send_poll(self, full: bool = False) -> None:
        if not self.gw_sn:
            return
        self.publish(self._cloud_topic(), build_poll_payload(self.gw_sn, full=full), False)
        self.st.last_poll_ts = time.monotonic()

    def _send_cell_poll(self) -> None:
        if not self.gw_sn:
            return
        self.publish(self._cloud_topic(), build_cell_poll_payload(self.gw_sn), False)
        self.st.last_cell_poll_ts = time.monotonic()

    def _send_history_poll(self) -> None:
        if not self.gw_sn:
            return
        for payload in build_history_poll_payloads(self.gw_sn):
            self.publish(self._cloud_topic(), payload, False)
        self.st.last_history_poll_ts = time.monotonic()

    def _send_alarm_detail_poll(self) -> None:
        if not self.gw_sn:
            return
        self._send_data_get("pcs", POLL_ALARM_PCS_METERS)
        self._send_data_get("bms1", POLL_ALARM_BMS_METERS)

    def _verify_pending_writes(self, updates: Dict[str, float]) -> None:
        if not self._pending_writes:
            return
        for reg_id in list(self._pending_writes.keys()):
            if reg_id not in updates:
                continue
            _, expected_raw, _, attempts = self._pending_writes[reg_id]
            actual = updates[reg_id]
            if reg_id == "23375873":
                matched = (int(round(actual)) & 0xFFFFFFFF) == (int(expected_raw) & 0xFFFFFFFF)
            else:
                _, expected_num = scale_register_value(reg_id, expected_raw)
                matched = expected_num is not None and abs(actual - expected_num) <= 0.5
            if matched:
                logger.info("Verified config write %s=%s confirmed on attempt %d", reg_id, expected_raw, attempts)
                del self._pending_writes[reg_id]

    def _process_pending_write_retries(self, now: float) -> None:
        if not self._pending_writes or not self.is_device_online():
            return
        for reg_id in list(self._pending_writes.keys()):
            dev_prefix, expected_raw, sent_ts, attempts = self._pending_writes[reg_id]
            if (now - sent_ts) < CONFIG_WRITE_RETRY_INTERVAL_S:
                continue
            if attempts >= CONFIG_WRITE_MAX_ATTEMPTS:
                logger.warning(
                    "Config write %s=%s unconfirmed after %d attempts — requesting current device state",
                    reg_id,
                    expected_raw,
                    attempts,
                )
                del self._pending_writes[reg_id]
                self._send_data_get(dev_prefix, [reg_id])
                continue
            self._send_data_set(dev_prefix, [[reg_id, expected_raw]])
            self._send_data_get(dev_prefix, [reg_id])
            self._pending_writes[reg_id] = (dev_prefix, expected_raw, now, attempts + 1)
            logger.debug("Retrying config write %s=%s (attempt %d/%d)", reg_id, expected_raw, attempts + 1, CONFIG_WRITE_MAX_ATTEMPTS)

    def mark_seen(self) -> None:
        """Record any valid gateway uplink frame and immediately reflect online state."""
        self.tel.last_seen_ts = time.monotonic()
        if self.gw_sn and self._last_published_online is not True:
            self._last_published_online = True
            self.publish(f"jackery_local/{self.gw_sn}/diag/device_online", "ON", True)

    def mark_offline(self) -> None:
        """Immediately reflect an explicit gateway LWT offline event."""
        self.tel.last_seen_ts = 0.0
        if self.gw_sn and self._last_published_online is not False:
            self._last_published_online = False
            self.publish(f"jackery_local/{self.gw_sn}/diag/device_online", "OFF", True)

    def is_device_online(self) -> bool:
        """Return True if the physical Jackery gateway was seen recently."""
        return self.tel.last_seen_ts > 0 and (time.monotonic() - self.tel.last_seen_ts) < DEVICE_ONLINE_TIMEOUT_S

    def schedule_initial_poll(self, delay_s: float = 2.0) -> None:
        """Schedule paced initial full snapshot (+ cell poll +5s, history poll +10s) after gateway login."""
        now = time.monotonic()
        self._pending_initial_poll_ts = now + max(0.5, delay_s)
        self._pending_cell_poll_ts = now + max(0.5, delay_s) + 5.0
        self._pending_history_poll_ts = now + max(0.5, delay_s) + 10.0
        self.st.last_history_poll_ts = now

    def on_ha_connected(self) -> None:
        """Refresh live non-retained sensors right after HA Core reconnects."""
        if self.tel.last_seen_ts <= 0:
            return
        poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
        if poll_mode != "night_silent":
            logger.info("HA Core connected -> refreshing live Jackery telemetry")
            self._send_poll()
            self._send_cell_poll()
            self._send_history_poll()
            if (self._last_ems_alarm_raw or 0) != 0 or (self._last_ems_fault_raw or 0) != 0:
                self._send_alarm_detail_poll()

    def _restore_saved_soc_max(self) -> None:
        if self._saved_soc_max is None:
            return
        restored = self._saved_soc_max
        self._saved_soc_max = None
        if restored != self.st.soc_max:
            self.st.soc_max = restored
            if self.st.ac_outlet_on or self.is_device_online():
                self._send_verified_config("ems", "23135233", str(self.st.soc_max * 10))
            logger.info("Restored SOC Max to %d%% after grid charge", restored)

    def _update_bms_discharge_lock(self) -> None:
        """Track Navi 2000 BMS low-SOC discharge hysteresis (~3% above soc_min)."""
        if self.tel.soc <= self.st.soc_min:
            self._bms_discharge_locked = True
        elif self._bms_discharge_locked and (
            self.tel.soc >= (self.st.soc_min + BMS_DISCHARGE_UNLOCK_DELTA_PCT)
            or self.tel.ac_ist_w > (self.tel.pv_w * 0.95 + 30.0)
        ):
            self._bms_discharge_locked = False

    def _toggle_enable_config_bit(self, bit: int, enabled: bool, label: str) -> None:
        """Safely toggle one bit of EMS feature-flag register (23375873) via read-modify-write."""
        base_mask: Optional[int] = None
        if "23375873" in self._pending_writes:
            base_mask = int(self._pending_writes["23375873"][1]) & 0xFFFFFFFF
        elif self.tel.enable_config_mask is not None:
            base_mask = self.tel.enable_config_mask & 0xFFFFFFFF

        if base_mask is None:
            logger.warning(
                "Cannot toggle %s: feature-flag register (23375873) not yet read from device — requesting snapshot",
                label,
            )
            self._send_data_get("ems", ["23375873"])
            return

        new_mask = (base_mask | bit) if enabled else (base_mask & ~bit)
        if bit == BIT_AUTO_STANDBY:
            self.st.auto_standby = enabled
        elif bit == BIT_DEEP_STANDBY_2H:
            self.st.deep_standby_2h = enabled
        logger.info("Updating feature-flag register (23375873) %s=%s (mask %d -> %d)", label, enabled, base_mask, new_mask)
        self._send_verified_config("ems", "23375873", str(new_mask))

    def publish_control_states(self) -> None:
        if not self.gw_sn:
            return
        base = f"jackery_local/{self.gw_sn}"
        self.publish(f"{base}/ctrl/mode/state", self.st.mode, True)
        self.publish(f"{base}/ctrl/after_charge/state", self.st.after_charge_mode, True)
        self.publish(f"{base}/ctrl/ac_limit/state", str(self.st.ac_limit_soll_w), True)
        self.publish(f"{base}/ctrl/charge_target_soc/state", str(self.st.charge_target_soc), True)
        self.publish(f"{base}/ctrl/manual_output/state", str(self.st.manual_output_w), True)
        self.publish(f"{base}/ctrl/soc_min/state", str(self.st.soc_min), True)
        self.publish(f"{base}/ctrl/soc_max/state", str(self.st.soc_max), True)
        self.publish(f"{base}/ctrl/eps/state", "ON" if self.st.eps_on else "OFF", True)
        self.publish(f"{base}/ctrl/standby/state", "ON" if self.st.standby_on else "OFF", True)
        self.publish(f"{base}/ctrl/auto_standby/state", "ON" if self.st.auto_standby else "OFF", True)
        self.publish(f"{base}/ctrl/deep_standby_2h/state", "ON" if self.st.deep_standby_2h else "OFF", True)
        self.publish(f"{base}/ctrl/anti_backflow/state", "ON" if self.st.anti_backflow_on else "OFF", True)
        self.publish(f"{base}/ctrl/feed_power_limit/state", str(self.st.feed_power_limit_w), True)
        self.publish(f"{base}/ctrl/force_charge_start_soc/state", str(self.st.force_charge_start_soc), True)
        self.publish(f"{base}/ctrl/force_charge_end_soc/state", str(self.st.force_charge_end_soc), True)
        self.publish(f"{base}/diag/setpoint_w", str(self.st.setpoint_w), False)
        self.publish(f"{base}/diag/polling_mode", self.st.polling_mode_label, True)

    def _apply_setpoint(self, watts: int, force_send: bool = False) -> None:
        watts = max(0, min(self.st.ac_limit_soll_w, int(watts)))
        now = time.monotonic()
        changed = watts != self.st.setpoint_w
        self.st.setpoint_w = watts
        if changed:
            self.st.last_setpoint_change_ts = now
        if self.st.ac_outlet_on and self.st.mode != "Netz-Ladung bis Ziel-SOC" and (changed or force_send):
            self._send_data_set("pcs", [["52702209", str(watts)]])
            self.st.last_setpoint_sent_ts = now
            if self.gw_sn:
                self.publish(f"jackery_local/{self.gw_sn}/diag/setpoint_w", str(watts), False)

    def _apply_ems_mode(self, mode_val: int, include_ac_limit: bool = True) -> None:
        pairs = [["23132161", str(mode_val)]]
        if include_ac_limit:
            pairs.append(["23231489", str(self.st.ac_limit_soll_w)])
        self._send_data_set("ems", pairs)

    def on_telemetry(self, updates: Dict[str, float]) -> None:
        now = time.monotonic()
        self.tel.last_seen_ts = now
        self._verify_pending_writes(updates)

        if "21548033" in updates:
            self.tel.soc = updates["21548033"]
        if "16932865" in updates:
            self.tel.pv_w = updates["16932865"]
            if self.st.disconnected_for_idle and self.tel.pv_w > 15.0:
                self.st.disconnected_for_idle = False
        if "16934913" in updates:
            self.tel.ac_ist_w = updates["16934913"]
            ac_pos = max(0.0, self.tel.ac_ist_w)
            self._ac_ist_history.append((now, ac_pos))
            cutoff = now - 20.0
            self._ac_ist_history = [p for p in self._ac_ist_history if p[0] >= cutoff]
        if "21548033" in updates or "16934913" in updates or "16932865" in updates:
            self._update_bms_discharge_lock()
        if "33606657" in updates:
            self.tel.bms_current_a = updates["33606657"]
        if "50382849" in updates:
            self.tel.grid_voltage_v = updates["50382849"]
        if "55220225" in updates:
            self.tel.pcs_state = int(updates["55220225"])
        if "50894849" in updates:
            self.tel.pcs_temp_heatsink_c = updates["50894849"]
        if "50895873" in updates:
            self.tel.pcs_temp_inverter_c = updates["50895873"]
        if "234943489" in updates:
            self.tel.stack_cell_temp_max_c = updates["234943489"]
        if "23231489" in updates:
            self.tel.ems_ac_limit_w = int(updates["23231489"])
        if "23132161" in updates:
            self.tel.ems_device_mode = int(updates["23132161"])

        # Auto-fetch PCS/BMS detailed alarm bitmasks whenever EMS alarm/fault changes or becomes active
        alarm_changed = False
        if "21535745" in updates:
            raw_a = int(round(updates["21535745"])) & 0xFFFFFFFF
            if raw_a != self._last_ems_alarm_raw:
                self._last_ems_alarm_raw = raw_a
                if raw_a != 0:
                    alarm_changed = True
        if "21534721" in updates:
            raw_f = int(round(updates["21534721"])) & 0xFFFFFFFF
            if raw_f != self._last_ems_fault_raw:
                self._last_ems_fault_raw = raw_f
                if raw_f != 0:
                    alarm_changed = True
        if alarm_changed:
            logger.info(
                "EMS alarm/fault active (alarm=%s, fault=%s) -> polling PCS/BMS alarm bitmasks",
                self._last_ems_alarm_raw,
                self._last_ems_fault_raw,
            )
            self._send_alarm_detail_poll()

        # Bidirectional sync for switches & limits
        if "23120897" in updates:
            hw_eps = int(round(updates["23120897"])) == 1
            self.tel.eps_hw_on = hw_eps
            if hw_eps != self.st.eps_on:
                self.st.eps_on = hw_eps
                if self.gw_sn:
                    self.publish(f"jackery_local/{self.gw_sn}/ctrl/eps/state", "ON" if hw_eps else "OFF", True)

        if "23133185" in updates:
            raw_sb = int(round(updates["23133185"]))
            if raw_sb in (1, 2):
                hw_standby = raw_sb == 1
                self.tel.standby_on = hw_standby
                if hw_standby != self.st.standby_on:
                    self.st.standby_on = hw_standby
                    if self.gw_sn:
                        self.publish(
                            f"jackery_local/{self.gw_sn}/ctrl/standby/state",
                            "ON" if hw_standby else "OFF",
                            True,
                        )

        if "23375873" in updates:
            mask = int(round(updates["23375873"])) & 0xFFFFFFFF
            self.tel.enable_config_mask = mask
            hw_auto = bool(mask & BIT_AUTO_STANDBY)
            hw_deep = bool(mask & BIT_DEEP_STANDBY_2H)
            if hw_auto != self.st.auto_standby or hw_deep != self.st.deep_standby_2h:
                self.st.auto_standby = hw_auto
                self.st.deep_standby_2h = hw_deep
                if self.gw_sn:
                    self.publish(
                        f"jackery_local/{self.gw_sn}/ctrl/auto_standby/state",
                        "ON" if hw_auto else "OFF",
                        True,
                    )
                    self.publish(
                        f"jackery_local/{self.gw_sn}/ctrl/deep_standby_2h/state",
                        "ON" if hw_deep else "OFF",
                        True,
                    )

        if "23134209" in updates:
            hw_ab = int(round(updates["23134209"])) == 1
            self.tel.anti_backflow_on = hw_ab
            if hw_ab != self.st.anti_backflow_on:
                self.st.anti_backflow_on = hw_ab
                if self.gw_sn:
                    self.publish(
                        f"jackery_local/{self.gw_sn}/ctrl/anti_backflow/state",
                        "ON" if hw_ab else "OFF",
                        True,
                    )

        if "23286785" in updates:
            hw_feed = int(round(updates["23286785"]))
            self.tel.feed_power_limit_w = hw_feed
            if hw_feed != self.st.feed_power_limit_w:
                self.st.feed_power_limit_w = hw_feed
                if self.gw_sn:
                    self.publish(f"jackery_local/{self.gw_sn}/ctrl/feed_power_limit/state", str(hw_feed), True)

        if "23143425" in updates:
            hw_fs = int(round(updates["23143425"]))
            self.tel.force_charge_start_soc = hw_fs
            if hw_fs != self.st.force_charge_start_soc:
                self.st.force_charge_start_soc = hw_fs
                if self.gw_sn:
                    self.publish(f"jackery_local/{self.gw_sn}/ctrl/force_charge_start_soc/state", str(hw_fs), True)

        if "23144449" in updates:
            hw_fe = int(round(updates["23144449"]))
            self.tel.force_charge_end_soc = hw_fe
            if hw_fe != self.st.force_charge_end_soc:
                self.st.force_charge_end_soc = hw_fe
                if self.gw_sn:
                    self.publish(f"jackery_local/{self.gw_sn}/ctrl/force_charge_end_soc/state", str(hw_fe), True)

        # Auto-stop AC grid charge when target SOC reached
        if (
            self.cfg.enable_controller
            and self.st.mode == "Netz-Ladung bis Ziel-SOC"
            and self.tel.soc >= self.st.charge_target_soc
        ):
            logger.info(
                "Target SOC %d%% reached (current %.1f%%) -> switching to %s",
                self.st.charge_target_soc,
                self.tel.soc,
                self.st.after_charge_mode,
            )
            self.handle_control_command("mode", self.st.after_charge_mode)

    def handle_control_command(self, control_name: str, payload: str) -> None:
        val = payload.strip()

        if control_name == "refresh_diag":
            logger.info("Manual diagnostics, 16S cell & 15d history refresh requested for %s", self.gw_sn)
            self._send_poll(full=True)
            self._send_cell_poll()
            self._send_history_poll()
            return

        if control_name == "reboot":
            logger.warning("Sending remote reboot command (22027265=1) to Jackery %s", self.gw_sn)
            self._send_data_set("ems", [["22027265", "1"]])
            return

        if control_name == "mode" and val in MODES:
            was_charging = self.st.mode == "Netz-Ladung bis Ziel-SOC"
            self.st.mode = val
            if val == "Netz-Ladung bis Ziel-SOC":
                if self.tel.last_seen_ts > 0 and self.tel.soc >= self.st.charge_target_soc:
                    self.st.mode = self.st.after_charge_mode
                    self._restore_saved_soc_max()
                    if self.st.ac_outlet_on:
                        self._apply_ems_mode(2, include_ac_limit=True)
                else:
                    self._apply_setpoint(0)
                    if self.st.charge_target_soc > self.st.soc_max:
                        if self._saved_soc_max is None:
                            self._saved_soc_max = self.st.soc_max
                        self.st.soc_max = self.st.charge_target_soc
                    if not self.st.ac_outlet_on and self.set_outlet:
                        self.st.disconnected_for_idle = False
                        self.set_outlet(True)
                    else:
                        self._send_verified_config("ems", "23135233", str(self.st.soc_max * 10))
                        self._apply_ems_mode(3, include_ac_limit=False)
            elif val == "Akku halten (Nur PV)":
                if was_charging:
                    self._restore_saved_soc_max()
                self._apply_setpoint(0, force_send=True)
                if self.st.ac_outlet_on:
                    self._apply_ems_mode(2, include_ac_limit=True)
            elif val == "Manuelle Ausgabe (Festwert)":
                if was_charging:
                    self._restore_saved_soc_max()
                self.st.setpoint_w = max(0, min(self.st.ac_limit_soll_w, self.st.manual_output_w))
                if not self.st.ac_outlet_on and self.set_outlet:
                    self.st.disconnected_for_idle = False
                    self.set_outlet(True)
                else:
                    self._apply_ems_mode(2, include_ac_limit=True)
                    self._apply_setpoint(self.st.manual_output_w, force_send=True)
            elif val == "Automatik (Nulleinspeisung)":
                if was_charging:
                    self._restore_saved_soc_max()
                if (
                    not self.st.ac_outlet_on
                    and self.set_outlet
                    and (self.tel.soc > (self.st.soc_min + STANDBY_SOC_TOLERANCE_PCT) or self.tel.pv_w > 120.0)
                ):
                    self.st.disconnected_for_idle = False
                    self.set_outlet(True)
                elif self.st.ac_outlet_on:
                    self._apply_ems_mode(2, include_ac_limit=True)

        elif control_name == "after_charge" and val in AFTER_CHARGE_MODES:
            self.st.after_charge_mode = val

        elif control_name == "ac_limit":
            try:
                limit = max(600, min(self.cfg.max_ac_limit_w, int(float(val))))
                self.st.ac_limit_soll_w = limit
                if self.st.ac_outlet_on:
                    self._send_verified_config("ems", "23231489", str(limit))
                if self.st.setpoint_w > limit:
                    self._apply_setpoint(limit, force_send=True)
            except ValueError:
                return

        elif control_name == "charge_target_soc":
            try:
                self.st.charge_target_soc = max(20, min(100, int(float(val))))
                if self.st.mode == "Netz-Ladung bis Ziel-SOC":
                    if self.tel.last_seen_ts > 0 and self.tel.soc >= self.st.charge_target_soc:
                        self._restore_saved_soc_max()
                        if self.st.ac_outlet_on:
                            self._apply_ems_mode(2, include_ac_limit=True)
                        self.st.mode = self.st.after_charge_mode
                    elif self.st.charge_target_soc > self.st.soc_max:
                        if self._saved_soc_max is None:
                            self._saved_soc_max = self.st.soc_max
                        self.st.soc_max = self.st.charge_target_soc
                        if self.st.ac_outlet_on:
                            self._send_verified_config("ems", "23135233", str(self.st.soc_max * 10))
            except ValueError:
                return

        elif control_name == "manual_output":
            try:
                w = max(0, min(self.cfg.max_ac_limit_w, int(float(val))))
                self.st.manual_output_w = w
                if self.st.mode == "Manuelle Ausgabe (Festwert)":
                    self._apply_setpoint(w, force_send=True)
            except ValueError:
                return

        elif control_name == "soc_min":
            try:
                requested = max(10, min(50, int(float(val))))
                self.st.soc_min = min(requested, max(10, self.st.soc_max - 5))
                self._update_bms_discharge_lock()
                if self.st.ac_outlet_on:
                    self._send_verified_config("ems", "23136257", str(self.st.soc_min * 10))
            except ValueError:
                return

        elif control_name == "soc_max":
            try:
                requested = max(20, min(100, int(float(val))))
                self.st.soc_max = max(requested, min(100, self.st.soc_min + 5))
                self._saved_soc_max = None
                if self.st.ac_outlet_on:
                    self._send_verified_config("ems", "23135233", str(self.st.soc_max * 10))
            except ValueError:
                return

        elif control_name == "eps":
            on = val.upper() in ("ON", "1", "TRUE")
            self.st.eps_on = on
            self._send_verified_config("ems", "23120897", "1" if on else "0")

        elif control_name == "standby":
            on = val.upper() in ("ON", "1", "TRUE")
            self.st.standby_on = on
            self._send_verified_config("ems", "23133185", "1" if on else "2")

        elif control_name == "auto_standby":
            on = val.upper() in ("ON", "1", "TRUE")
            self._toggle_enable_config_bit(BIT_AUTO_STANDBY, on, "auto_standby")

        elif control_name == "deep_standby_2h":
            on = val.upper() in ("ON", "1", "TRUE")
            self._toggle_enable_config_bit(BIT_DEEP_STANDBY_2H, on, "deep_standby_2h")

        elif control_name == "anti_backflow":
            on = val.upper() in ("ON", "1", "TRUE")
            self.st.anti_backflow_on = on
            self._send_verified_config("ems", "23134209", "1" if on else "0")

        elif control_name == "feed_power_limit":
            try:
                raw_w = max(0, min(self.cfg.max_ac_limit_w, int(round(float(val) / 10.0) * 10)))
                self.st.feed_power_limit_w = raw_w
                self._send_verified_config("ems", "23286785", str(raw_w))
            except ValueError:
                return

        elif control_name == "force_charge_start_soc":
            try:
                pct = max(1, min(30, int(round(float(val)))))
                pct = min(pct, max(1, self.st.force_charge_end_soc - 1))
                self.st.force_charge_start_soc = pct
                self._send_verified_config("ems", "23143425", str(pct * 10))
            except ValueError:
                return

        elif control_name == "force_charge_end_soc":
            try:
                pct = max(10, min(100, int(round(float(val)))))
                pct = max(pct, min(100, self.st.force_charge_start_soc + 1))
                self.st.force_charge_end_soc = pct
                self._send_verified_config("ems", "23144449", str(pct * 10))
            except ValueError:
                return

        self._save_persisted_state()
        self.publish_control_states()

    def on_ha_state_change(self, entity_id: str, state: str) -> None:
        now = time.monotonic()

        if entity_id == "sun.sun":
            if state not in ("above_horizon", "below_horizon"):
                return
            was_below = self.st.sun_below_horizon
            self.st.sun_below_horizon = state == "below_horizon"
            if was_below and state == "above_horizon":
                self.st.disconnected_for_idle = False
                logger.info("Sunrise detected -> waking adaptive polling")
                self._send_poll()

        elif entity_id == self.cfg.ac_outlet_switch_entity:
            if state not in ("on", "off"):
                logger.debug("Ignoring transient AC outlet state '%s'", state)
                return
            is_on = state == "on"
            if not self._outlet_seeded:
                self._outlet_seeded = True
                self.st.ac_outlet_on = is_on
                if not is_on:
                    self.st.setpoint_w = 0
            elif is_on != self.st.ac_outlet_on:
                self.st.ac_outlet_on = is_on
                self.st.ac_outlet_changed_ts = now
                self._small_pos_err_since = None
                if not is_on:
                    self.st.disconnect_snapshot_pending = True
                    self.st.reconnect_sync_pending = False
                    self.st.disconnected_for_idle = self.tel.pv_w < 10.0
                    self.st.setpoint_w = 0
                else:
                    self.st.reconnect_sync_pending = True
                    self.st.disconnect_snapshot_pending = False
                    self.st.disconnected_for_idle = False

        elif entity_id == self.cfg.smart_meter_entity and self.cfg.enable_controller:
            self._on_smart_meter_update(state)

    def _is_ac_ist_rising(self, now: float) -> bool:
        """Return True if AC output climbed >= 4 W over the last 5-15s (e.g. soft-start ramp)."""
        if not self._ac_ist_history:
            return False
        current_ac = max(0.0, self.tel.ac_ist_w)
        ref_val: Optional[float] = None
        for ts, val in self._ac_ist_history:
            age = now - ts
            if 5.0 <= age <= 15.0:
                ref_val = val
                break
        if ref_val is None:
            oldest_ts, oldest_val = self._ac_ist_history[0]
            if (now - oldest_ts) >= 2.0:
                ref_val = oldest_val
        return ref_val is not None and (current_ac - ref_val) >= 4.0

    def _on_smart_meter_update(self, state: str) -> None:
        if not self.st.ac_outlet_on or self.st.mode != "Automatik (Nulleinspeisung)":
            return
        if self.st.reconnect_sync_pending:
            return
        try:
            grid_w = float(state)
        except ValueError:
            return

        self._update_bms_discharge_lock()

        if (self.tel.soc <= self.st.soc_min or self._bms_discharge_locked) and self.tel.pv_w < 10.0:
            p_avail = 0.0
        elif self.tel.soc <= self.st.soc_min or self._bms_discharge_locked:
            p_avail = min(float(self.st.ac_limit_soll_w), self.tel.pv_w * 0.90)
        else:
            p_avail = float(self.st.ac_limit_soll_w)

        if p_avail <= 0.0 and self.st.setpoint_w <= 0:
            self._stale_warned = False
            self._small_pos_err_since = None
            return

        now = time.monotonic()
        if self.tel.last_seen_ts <= 0:
            return
        age = now - self.tel.last_seen_ts
        if age > 25.0:
            poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
            max_expected_age = (
                self.cfg.slow_poll_interval_s + 30.0 if poll_mode == "slow" else 25.0
            )
            if poll_mode == "slow" and age < max_expected_age:
                if abs(grid_w - float(self.cfg.grid_target_w)) > float(self.cfg.deadband_w):
                    if (now - self._last_wakeup_poll_ts) >= 10.0:
                        self._last_wakeup_poll_ts = now
                        self._send_poll()
                return
            if not self._stale_warned:
                logger.warning("Zero-export paused: Jackery telemetry older than %.0fs", age)
                self._stale_warned = True
            return
        self._stale_warned = False
        if self.tel.ac_ist_w < -25.0:
            return

        e_raw = grid_w - float(self.cfg.grid_target_w)
        deadband = float(self.cfg.deadband_w)
        if deadband < e_raw < 60.0:
            if self._small_pos_err_since is None or (now - self._small_pos_err_since) > 5.0:
                self._small_pos_err_since = now
                return
        else:
            self._small_pos_err_since = None

        dt = now - self.st.last_setpoint_change_ts
        in_vde_startup = (
            self.st.ac_outlet_changed_ts > 0.0
            and (now - self.st.ac_outlet_changed_ts) < VDE_STARTUP_WINDOW_S
        )
        new_sp = compute_zero_export_setpoint(
            grid_power_w=grid_w,
            ac_ist_w=max(0.0, self.tel.ac_ist_w),
            current_setpoint_w=self.st.setpoint_w,
            max_available_w=p_avail,
            dt_since_last_change_s=dt,
            target_grid_w=float(self.cfg.grid_target_w),
            deadband_w=deadband,
            ac_ist_rising=self._is_ac_ist_rising(now),
            allow_saturation_clamp=not in_vde_startup,
        )
        if new_sp is not None:
            self._small_pos_err_since = None
            self._apply_setpoint(new_sp)

    def tick(self) -> None:
        """Called every 1 second by the orchestrator loop."""
        if not self.gw_sn:
            return
        now = time.monotonic()

        online = (now - self.tel.last_seen_ts) < DEVICE_ONLINE_TIMEOUT_S if self.tel.last_seen_ts > 0 else False
        if self.gw_sn and online != self._last_published_online:
            self._last_published_online = online
            self.publish(f"jackery_local/{self.gw_sn}/diag/device_online", "ON" if online else "OFF", True)

        if self._pending_initial_poll_ts is not None and now >= self._pending_initial_poll_ts:
            self._pending_initial_poll_ts = None
            poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
            if poll_mode != "night_silent":
                logger.info("Sending initial full telemetry snapshot for %s", self.gw_sn)
                self._send_poll(full=True)

        if self._pending_cell_poll_ts is not None and now >= self._pending_cell_poll_ts:
            self._pending_cell_poll_ts = None
            poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
            if poll_mode != "night_silent":
                logger.info("Sending initial 16S cell & diagnostics poll for %s", self.gw_sn)
                self._send_cell_poll()

        if self._pending_history_poll_ts is not None and now >= self._pending_history_poll_ts:
            self._pending_history_poll_ts = None
            poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
            if poll_mode != "night_silent":
                logger.info("Sending initial 15-day battery history poll for %s", self.gw_sn)
                self._send_history_poll()

        if not self.cfg.enable_controller:
            return

        self._process_pending_write_retries(now)

        # 1. One-shot post-disconnect snapshot (15s after outlet OFF)
        if self.st.disconnect_snapshot_pending and (now - self.st.ac_outlet_changed_ts) >= 15.0:
            self.st.disconnect_snapshot_pending = False
            logger.info("Sending final post-disconnect telemetry snapshot before Deep Standby")
            self._send_poll()

        # 2. One-shot post-reconnect sync (once grid voltage > 180V + 2s settle, or 25s fallback)
        if self.st.reconnect_sync_pending:
            elapsed = now - self.st.ac_outlet_changed_ts
            if self.tel.grid_voltage_v > 180.0 and elapsed >= 3.0:
                if self._reconnect_voltage_seen_ts is None:
                    self._reconnect_voltage_seen_ts = now
            else:
                self._reconnect_voltage_seen_ts = None

            voltage_settled = (
                self._reconnect_voltage_seen_ts is not None
                and (now - self._reconnect_voltage_seen_ts) >= 2.0
            )
            if voltage_settled or elapsed >= 25.0:
                self.st.reconnect_sync_pending = False
                self._reconnect_voltage_seen_ts = None
                logger.info(
                    "Outlet reconnected (%.0fs, %.1fV) -> syncing AC limit, mode & telemetry",
                    elapsed,
                    self.tel.grid_voltage_v,
                )
                self._send_poll()
                self._send_alarm_detail_poll()
                if self.st.mode == "Netz-Ladung bis Ziel-SOC":
                    self._send_verified_config("ems", "23135233", str(self.st.soc_max * 10))
                    self._apply_ems_mode(3, include_ac_limit=False)
                else:
                    self._apply_ems_mode(2, include_ac_limit=True)
                    target_sp = self.st.manual_output_w if self.st.mode == "Manuelle Ausgabe (Festwert)" else self.st.setpoint_w
                    self._apply_setpoint(target_sp, force_send=True)

        # 3. Adaptive polling loop
        poll_mode = determine_poll_mode(self.tel, self.st, self.cfg.deep_standby_night_silence)
        if poll_mode != self.st.polling_mode_label:
            self.st.polling_mode_label = poll_mode
            self.publish(f"jackery_local/{self.gw_sn}/diag/polling_mode", poll_mode, True)

        if self.tel.last_seen_ts > 0:
            if poll_mode == "fast":
                if self._pending_initial_poll_ts is None and (now - self.st.last_poll_ts) >= self.cfg.fast_poll_interval_s:
                    self._send_poll()
                if self._pending_cell_poll_ts is None and (now - self.st.last_cell_poll_ts) >= CELL_POLL_INTERVAL_S:
                    self._send_cell_poll()
                if self._pending_history_poll_ts is None and (now - self.st.last_history_poll_ts) >= HISTORY_POLL_INTERVAL_S:
                    self._send_history_poll()
            elif poll_mode == "slow":
                if self._pending_initial_poll_ts is None and (now - self.st.last_poll_ts) >= self.cfg.slow_poll_interval_s:
                    self._send_poll()
                if self._pending_cell_poll_ts is None and (now - self.st.last_cell_poll_ts) >= CELL_POLL_SLOW_INTERVAL_S:
                    self._send_cell_poll()
                if self._pending_history_poll_ts is None and (now - self.st.last_history_poll_ts) >= HISTORY_POLL_INTERVAL_S:
                    self._send_history_poll()

        # 4. Periodic 60s PCS-Direct keepalive ONLY when AC outlet is ON and device has been seen
        if (
            self.cfg.enable_controller
            and self.tel.last_seen_ts > 0
            and self.st.ac_outlet_on
            and self.st.mode != "Netz-Ladung bis Ziel-SOC"
            and (now - self.st.last_setpoint_sent_ts) >= 60.0
        ):
            self._apply_setpoint(self.st.setpoint_w, force_send=True)

        # 5. Thermal Protection (2 min hysteresis)
        self._check_thermal_guards(now)

        # 6. Optional AC Standby-Schutz
        self._check_standby_protection(now)

        # 7. 5-min mode & AC-limit watchdog (ONLY when outlet is ON and reconnect settle finished)
        if (
            self.cfg.enable_controller
            and self.st.ac_outlet_on
            and not self.st.reconnect_sync_pending
            and (now - self._last_watchdog_ts) >= 300.0
        ):
            self._last_watchdog_ts = now
            desired_hw = 3 if self.st.mode == "Netz-Ladung bis Ziel-SOC" else 2
            if self.tel.last_seen_ts > 0:
                if self.tel.ems_device_mode != desired_hw:
                    self._apply_ems_mode(desired_hw, include_ac_limit=(desired_hw == 2))
                elif desired_hw == 2 and self.tel.ems_ac_limit_w != self.st.ac_limit_soll_w:
                    self._send_verified_config("ems", "23231489", str(self.st.ac_limit_soll_w))

    def _check_thermal_guards(self, now: float) -> None:
        if not self.cfg.enable_controller or self.tel.last_seen_ts == 0:
            return
        pcs_max = max(self.tel.pcs_temp_heatsink_c, self.tel.pcs_temp_inverter_c)
        cell_max = self.tel.stack_cell_temp_max_c

        if pcs_max > self.cfg.pcs_temp_limit_c:
            self.st.pcs_overtemp_since = self.st.pcs_overtemp_since or now
        else:
            self.st.pcs_overtemp_since = None

        if 0 < cell_max < 95 and cell_max > self.cfg.cell_temp_charge_limit_c:
            self.st.cell_charge_overtemp_since = self.st.cell_charge_overtemp_since or now
        else:
            self.st.cell_charge_overtemp_since = None

        if 0 < cell_max < 95 and cell_max > self.cfg.cell_temp_boost_limit_c:
            self.st.cell_boost_overtemp_since = self.st.cell_boost_overtemp_since or now
        else:
            self.st.cell_boost_overtemp_since = None

        pcs_tripped = self.st.pcs_overtemp_since is not None and (now - self.st.pcs_overtemp_since) >= 120.0
        cell_charge_tripped = (
            self.st.cell_charge_overtemp_since is not None and (now - self.st.cell_charge_overtemp_since) >= 120.0
        )
        cell_boost_tripped = (
            self.st.cell_boost_overtemp_since is not None and (now - self.st.cell_boost_overtemp_since) >= 120.0
        )

        if self.st.mode == "Netz-Ladung bis Ziel-SOC" and (pcs_tripped or cell_charge_tripped):
            logger.warning("Thermal guard: aborting AC grid charge (PCS=%.1f°C, Cell=%.1f°C)", pcs_max, cell_max)
            self.handle_control_command("mode", "Akku halten (Nur PV)")

        if self.st.ac_limit_soll_w > 800 and (pcs_tripped or cell_boost_tripped):
            logger.warning("Thermal guard: reducing AC limit to 800 W (PCS=%.1f°C, Cell=%.1f°C)", pcs_max, cell_max)
            self.handle_control_command("ac_limit", "800")

    def _check_standby_protection(self, now: float) -> None:
        if not (self.cfg.enable_standby_disconnect and self.cfg.ac_outlet_switch_entity and self.set_outlet):
            return
        if self.tel.last_seen_ts == 0:
            return

        if self.st.ac_outlet_on:
            hold_mode_idle = (
                self.st.mode == "Akku halten (Nur PV)"
                and abs(self.tel.ac_ist_w) <= 10.0
                and not self.st.eps_on
            )
            empty_and_idle = (
                self.tel.soc <= (self.st.soc_min + STANDBY_SOC_TOLERANCE_PCT)
                and self.tel.pv_w < 5.0
                and abs(self.tel.ac_ist_w) <= 10.0
                and not self.st.eps_on
                and self.st.mode not in ("Netz-Ladung bis Ziel-SOC", "Manuelle Ausgabe (Festwert)")
            )
            if empty_and_idle or hold_mode_idle:
                self.st.standby_idle_since = self.st.standby_idle_since or now
                if (now - self.st.standby_idle_since) >= 300.0:
                    logger.info(
                        "Standby-Schutz: disconnecting AC outlet (mode=%s, SOC=%.1f%%, PV=%.1fW)",
                        self.st.mode,
                        self.tel.soc,
                        self.tel.pv_w,
                    )
                    self._apply_setpoint(0, force_send=True)
                    self.st.disconnected_for_idle = True
                    self.set_outlet(False)
                    self.st.standby_idle_since = None
            else:
                self.st.standby_idle_since = None
            self.st.reconnect_ready_since = None
        else:
            if self.st.mode == "Akku halten (Nur PV)":
                self.st.reconnect_ready_since = None
                self.st.standby_idle_since = None
                return
            ready = self.tel.pv_w > 120.0 or self.tel.soc >= (self.st.soc_min + 6.0)
            if ready:
                self.st.reconnect_ready_since = self.st.reconnect_ready_since or now
                if (now - self.st.reconnect_ready_since) >= 120.0:
                    logger.info("Standby-Schutz: reconnecting AC outlet (SOC=%.1f%%, PV=%.1fW)", self.tel.soc, self.tel.pv_w)
                    self.st.disconnected_for_idle = False
                    self.set_outlet(True)
                    self.st.reconnect_ready_since = None
            else:
                self.st.reconnect_ready_since = None
            self.st.standby_idle_since = None
