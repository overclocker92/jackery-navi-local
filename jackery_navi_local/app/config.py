"""Typed configuration loader for Jackery Navi 2000 Local HA App."""

from __future__ import annotations

import json
import logging
import os
import socket
from dataclasses import dataclass
from typing import Any, Dict

logger = logging.getLogger("jackery.config")

OPTIONS_PATH = "/data/options.json"
DATA_DIR = os.environ.get("JACKERY_DATA_DIR", "/data")


def detect_host_ip() -> str:
    """Best-effort detection of the primary LAN IPv4 address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


@dataclass
class AppConfig:
    # Network & Interception
    ha_host_ip: str = ""
    dns_interception_enabled: bool = True
    dns_bind_ip: str = "223.5.5.5"
    dns_port: int = 53
    dns_upstream: str = "1.1.1.1"
    tls_proxy_enabled: bool = True
    tls_listen_port: int = 8883
    allowed_device_ip: str = ""

    # Local MQTT (HA Mosquitto)
    mqtt_host: str = "core-mosquitto"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_password: str = ""
    discovery_prefix: str = "homeassistant"

    # Device & Discovery
    gateway_sn: str = ""
    gateway_password: str = ""
    publish_unknown_registers: bool = False
    device_name: str = "Jackery Navi 2000"

    # Optional Cloud Bridge
    cloud_bridge_default: bool = False
    block_cloud_ota: bool = True
    cloud_broker_host: str = "prodeu-energymanagement-mqtts.hello-tech.com"
    cloud_broker_port: int = 8883
    cloud_mqtt_verify_tls: bool = False
    jackery_email: str = ""
    jackery_password: str = ""

    # Built-in Control & Zero-Export
    enable_fake_cloud: bool = True
    enable_controller: bool = True
    allow_over_800w_boost: bool = False
    smart_meter_entity: str = ""
    grid_target_w: int = 10
    deadband_w: int = 15
    ac_outlet_switch_entity: str = ""
    enable_standby_disconnect: bool = True
    deep_standby_night_silence: bool = True

    # Thermal Guard Limits
    pcs_temp_limit_c: float = 75.0
    cell_temp_charge_limit_c: float = 50.0
    cell_temp_boost_limit_c: float = 53.0

    # Polling intervals
    fast_poll_interval_s: float = 2.0
    slow_poll_interval_s: float = 300.0

    # HA Supervisor API (prefers Unix socket when SUPERVISOR_SOCKET is injected)
    supervisor_token: str = ""
    supervisor_socket: str = ""
    ha_api_url: str = "http://supervisor/core/api"
    ha_ws_url: str = "ws://supervisor/core/websocket"

    # Persistence & Logging
    data_dir: str = DATA_DIR
    log_level: str = "INFO"

    @property
    def max_ac_limit_w(self) -> int:
        return 1200 if self.allow_over_800w_boost else 800

    def resolve_ha_ip(self) -> str:
        if self.ha_host_ip and self.ha_host_ip.strip():
            return self.ha_host_ip.strip()
        return detect_host_ip()


def load_config(options_path: str = OPTIONS_PATH) -> AppConfig:
    raw: Dict[str, Any] = {}
    if os.path.isfile(options_path):
        try:
            with open(options_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Could not parse %s: %s", options_path, e)

    def _get(key: str, env_key: str, default: Any) -> Any:
        if key in raw and raw[key] is not None and raw[key] != "":
            return raw[key]
        env_val = os.environ.get(env_key)
        if env_val is not None and env_val != "":
            if isinstance(default, bool):
                return env_val.strip().lower() in ("1", "true", "yes", "on")
            if isinstance(default, int):
                return int(env_val)
            if isinstance(default, float):
                return float(env_val)
            return env_val
        return default

    return AppConfig(
        ha_host_ip=str(_get("ha_host_ip", "HA_HOST_IP", "")).strip(),
        dns_interception_enabled=bool(_get("dns_interception_enabled", "DNS_INTERCEPTION_ENABLED", True)),
        dns_bind_ip=str(_get("dns_bind_ip", "DNS_BIND_IP", "223.5.5.5")).strip(),
        dns_port=int(_get("dns_port", "DNS_PORT", 53)),
        dns_upstream=str(_get("dns_upstream", "DNS_UPSTREAM", "1.1.1.1")).strip(),
        tls_proxy_enabled=bool(_get("tls_proxy_enabled", "TLS_PROXY_ENABLED", True)),
        tls_listen_port=int(_get("tls_listen_port", "TLS_LISTEN_PORT", 8883)),
        allowed_device_ip=str(_get("allowed_device_ip", "ALLOWED_DEVICE_IP", "")).strip(),
        mqtt_host=str(_get("mqtt_host", "MQTT_HOST", "core-mosquitto")).strip(),
        mqtt_port=int(_get("mqtt_port", "MQTT_PORT", 1883)),
        mqtt_user=str(_get("mqtt_user", "MQTT_USER", "")),
        mqtt_password=str(_get("mqtt_password", "MQTT_PASSWORD", "")),
        discovery_prefix=str(_get("discovery_prefix", "DISCOVERY_PREFIX", "homeassistant")).strip().strip("/")
        or "homeassistant",
        gateway_sn=str(_get("gateway_sn", "JACKERY_GW_SN", "")).strip(),
        gateway_password=str(_get("gateway_password", "JACKERY_GATEWAY_PW", "")),
        publish_unknown_registers=bool(_get("publish_unknown_registers", "PUBLISH_UNKNOWN_REGISTERS", False)),
        device_name=str(_get("device_name", "DEVICE_NAME", "Jackery Navi 2000")).strip() or "Jackery Navi 2000",
        cloud_bridge_default=bool(_get("cloud_bridge_default", "CLOUD_BRIDGE_DEFAULT", False)),
        block_cloud_ota=bool(_get("block_cloud_ota", "BLOCK_CLOUD_OTA", True)),
        cloud_broker_host=str(
            _get("cloud_broker_host", "CLOUD_BROKER_HOST", "prodeu-energymanagement-mqtts.hello-tech.com")
        ).strip(),
        cloud_broker_port=int(_get("cloud_broker_port", "CLOUD_BROKER_PORT", 8883)),
        cloud_mqtt_verify_tls=bool(_get("cloud_mqtt_verify_tls", "CLOUD_MQTT_VERIFY_TLS", False)),
        jackery_email=str(_get("jackery_email", "JACKERY_EMAIL", "")).strip(),
        jackery_password=str(_get("jackery_password", "JACKERY_PASSWORD", "")),
        enable_fake_cloud=bool(_get("enable_fake_cloud", "ENABLE_FAKE_CLOUD", True)),
        enable_controller=bool(_get("enable_controller", "ENABLE_CONTROLLER", True)),
        allow_over_800w_boost=bool(_get("allow_over_800w_boost", "ALLOW_OVER_800W_BOOST", False)),
        smart_meter_entity=str(_get("smart_meter_entity", "SMART_METER_ENTITY", "")).strip(),
        grid_target_w=int(_get("grid_target_w", "GRID_TARGET_W", 10)),
        deadband_w=int(_get("deadband_w", "DEADBAND_W", 15)),
        ac_outlet_switch_entity=str(_get("ac_outlet_switch_entity", "AC_OUTLET_SWITCH_ENTITY", "")).strip(),
        enable_standby_disconnect=bool(_get("enable_standby_disconnect", "ENABLE_STANDBY_DISCONNECT", True)),
        deep_standby_night_silence=bool(_get("deep_standby_night_silence", "DEEP_STANDBY_NIGHT_SILENCE", True)),
        pcs_temp_limit_c=float(_get("pcs_temp_limit_c", "PCS_TEMP_LIMIT_C", 75.0)),
        cell_temp_charge_limit_c=float(_get("cell_temp_charge_limit_c", "CELL_TEMP_CHARGE_LIMIT_C", 50.0)),
        cell_temp_boost_limit_c=float(_get("cell_temp_boost_limit_c", "CELL_TEMP_BOOST_LIMIT_C", 53.0)),
        fast_poll_interval_s=float(_get("fast_poll_interval_s", "FAST_POLL_INTERVAL_S", 2.0)),
        slow_poll_interval_s=float(_get("slow_poll_interval_s", "SLOW_POLL_INTERVAL_S", 300.0)),
        supervisor_token=os.environ.get("SUPERVISOR_TOKEN", ""),
        supervisor_socket=os.environ.get("SUPERVISOR_SOCKET", ""),
        ha_api_url=os.environ.get("HA_API_URL", "http://supervisor/core/api"),
        ha_ws_url=os.environ.get("HA_WS_URL", "ws://supervisor/core/websocket"),
        data_dir=os.environ.get("JACKERY_DATA_DIR", DATA_DIR),
        log_level=str(_get("log_level", "LOG_LEVEL", "INFO")).strip().upper(),
    )
