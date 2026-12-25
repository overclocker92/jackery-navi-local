"""Home Assistant Ingress Web UI Configuration Wizard (port 8099).

Provides a guided, beginner-friendly setup experience directly inside Home Assistant:
- Live system & network preflight checks (Mosquitto, DNS 223.5.5.5:53, TLS 8883, Jackery pairing)
- Dynamic router static-route instructions pre-filled with the host's actual LAN IP
- Live Home Assistant entity picker for Smart Meter power sensors and AC outlet switches
- Safe validation & direct persistence to Home Assistant Supervisor (/addons/self/options)
- Strict Ingress-only peer allowlist (loopback + 172.30.32.0/23) so port 8099 is never exposed on LAN
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .config import AppConfig

logger = logging.getLogger("jackery.wizard")

try:
    from aiohttp import web  # type: ignore

    HAS_AIOHTTP_WEB = True
except ImportError:
    HAS_AIOHTTP_WEB = False

SUPERVISOR_INGRESS_NET = ipaddress.ip_network("172.30.32.0/23")

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

OPTION_KEYS = (
    "ha_host_ip",
    "dns_interception_enabled",
    "dns_bind_ip",
    "dns_upstream",
    "tls_proxy_enabled",
    "tls_listen_port",
    "allowed_device_ip",
    "discovery_prefix",
    "device_name",
    "publish_unknown_registers",
    "enable_fake_cloud",
    "enable_controller",
    "allow_over_800w_boost",
    "smart_meter_entity",
    "grid_target_w",
    "deadband_w",
    "ac_outlet_switch_entity",
    "enable_standby_disconnect",
    "deep_standby_night_silence",
    "pcs_temp_limit_c",
    "cell_temp_charge_limit_c",
    "cell_temp_boost_limit_c",
    "cloud_bridge_default",
    "block_cloud_ota",
    "cloud_broker_host",
    "cloud_mqtt_verify_tls",
    "jackery_email",
    "jackery_password",
    "log_level",
)

_METER_KEYWORDS = ("grid", "meter", "smart_meter", "netz", "strom", "zaehler", "zähler", "power", "leistung", "shelly")


def is_allowed_ingress_peer(remote_ip: Optional[str]) -> bool:
    """Allow only Home Assistant Supervisor Ingress (172.30.32.0/23) and local loopback."""
    if not remote_ip:
        return False
    clean = remote_ip.strip()
    if clean.startswith("::ffff:"):
        clean = clean[7:]
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in SUPERVISOR_INGRESS_NET:
        return True
    return False


def filter_ha_entities(entities: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """Filter HA /api/states into candidate Smart Meter power sensors and AC outlet switches."""
    power_sensors: List[Dict[str, str]] = []
    switches: List[Dict[str, str]] = []

    for ent in entities:
        eid = str(ent.get("entity_id", "")).strip()
        if not eid:
            continue
        lower_eid = eid.lower()
        name = str(ent.get("friendly_name", eid)).strip() or eid
        lower_name = name.lower()
        state = str(ent.get("state", ""))
        unit = str(ent.get("unit", ""))
        dev_cls = str(ent.get("device_class", "")).lower()

        # Exclude Jackery's own MQTT entities so users never create feedback loops
        if "jackery" in lower_eid or "jackery navi" in lower_name:
            continue

        if eid.startswith("sensor."):
            if dev_cls == "power" or unit in ("W", "kW", "VA"):
                power_sensors.append(
                    {
                        "entity_id": eid,
                        "friendly_name": name,
                        "state": state,
                        "unit": unit,
                    }
                )
        elif eid.startswith("switch.") or eid.startswith("input_boolean."):
            switches.append(
                {
                    "entity_id": eid,
                    "friendly_name": name,
                    "state": state,
                    "unit": "",
                }
            )

    def _meter_sort_key(item: Dict[str, str]) -> Tuple[int, str]:
        hay = f"{item['entity_id'].lower()} {item['friendly_name'].lower()}"
        score = 0 if any(k in hay for k in _METER_KEYWORDS) else 1
        return (score, item["friendly_name"].lower())

    power_sensors.sort(key=_meter_sort_key)
    switches.sort(key=lambda x: x["friendly_name"].lower())
    return {"power_sensors": power_sensors, "switches": switches}


def _validate_ipv4(val: str, field: str, allow_empty: bool = False) -> str:
    s = str(val or "").strip()
    if not s:
        if allow_empty:
            return ""
        raise ValueError(f"{field} must be a valid IPv4 address")
    try:
        return str(ipaddress.IPv4Address(s))
    except ValueError as e:
        raise ValueError(f"{field}: invalid IPv4 address '{s}'") from e


def _validate_int(val: Any, field: str, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{field}: must be an integer") from e
    if n < lo or n > hi:
        raise ValueError(f"{field}: must be between {lo} and {hi}")
    return n


def _validate_float(val: Any, field: str, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{field}: must be a number") from e
    if f < lo or f > hi:
        raise ValueError(f"{field}: must be between {lo} and {hi}")
    return round(f, 1)


def config_to_options_dict(cfg: AppConfig, mask_password: bool = True) -> Dict[str, Any]:
    """Serialize AppConfig into the 29-key HA options dictionary."""
    return {
        "ha_host_ip": cfg.ha_host_ip,
        "dns_interception_enabled": bool(cfg.dns_interception_enabled),
        "dns_bind_ip": cfg.dns_bind_ip,
        "dns_upstream": cfg.dns_upstream,
        "tls_proxy_enabled": bool(cfg.tls_proxy_enabled),
        "tls_listen_port": int(cfg.tls_listen_port),
        "allowed_device_ip": cfg.allowed_device_ip,
        "discovery_prefix": cfg.discovery_prefix,
        "device_name": cfg.device_name,
        "publish_unknown_registers": bool(cfg.publish_unknown_registers),
        "enable_fake_cloud": bool(cfg.enable_fake_cloud),
        "enable_controller": bool(cfg.enable_controller),
        "allow_over_800w_boost": bool(cfg.allow_over_800w_boost),
        "smart_meter_entity": cfg.smart_meter_entity,
        "grid_target_w": int(cfg.grid_target_w),
        "deadband_w": int(cfg.deadband_w),
        "ac_outlet_switch_entity": cfg.ac_outlet_switch_entity,
        "enable_standby_disconnect": bool(cfg.enable_standby_disconnect),
        "deep_standby_night_silence": bool(cfg.deep_standby_night_silence),
        "pcs_temp_limit_c": float(cfg.pcs_temp_limit_c),
        "cell_temp_charge_limit_c": float(cfg.cell_temp_charge_limit_c),
        "cell_temp_boost_limit_c": float(cfg.cell_temp_boost_limit_c),
        "cloud_bridge_default": bool(cfg.cloud_bridge_default),
        "block_cloud_ota": bool(cfg.block_cloud_ota),
        "cloud_broker_host": cfg.cloud_broker_host,
        "cloud_mqtt_verify_tls": bool(cfg.cloud_mqtt_verify_tls),
        "jackery_email": cfg.jackery_email,
        "jackery_password": "" if mask_password else cfg.jackery_password,
        "log_level": cfg.log_level,
    }


def validate_and_merge_options(
    current: AppConfig,
    incoming: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate wizard form payload against config.yaml schema and return full options dict."""
    if not isinstance(incoming, dict):
        raise ValueError("Payload must be a JSON object")

    base = config_to_options_dict(current, mask_password=False)
    merged: Dict[str, Any] = dict(base)
    for k in OPTION_KEYS:
        if k in incoming:
            merged[k] = incoming[k]

    # Password preservation: empty string keeps existing password unless explicit clear requested
    if incoming.get("clear_jackery_password") is True:
        merged["jackery_password"] = ""
    elif "jackery_password" in incoming and not str(incoming["jackery_password"]):
        merged["jackery_password"] = base["jackery_password"]
    else:
        merged["jackery_password"] = str(merged.get("jackery_password") or "")

    # Validate IP addresses
    merged["ha_host_ip"] = _validate_ipv4(str(merged.get("ha_host_ip", "")), "ha_host_ip", allow_empty=True)
    merged["dns_bind_ip"] = _validate_ipv4(str(merged.get("dns_bind_ip", "223.5.5.5")), "dns_bind_ip", allow_empty=False)
    merged["dns_upstream"] = _validate_ipv4(str(merged.get("dns_upstream", "1.1.1.1")), "dns_upstream", allow_empty=False)
    merged["allowed_device_ip"] = _validate_ipv4(
        str(merged.get("allowed_device_ip", "")), "allowed_device_ip", allow_empty=True
    )

    # Validate booleans
    for bkey in (
        "dns_interception_enabled",
        "tls_proxy_enabled",
        "publish_unknown_registers",
        "enable_fake_cloud",
        "enable_controller",
        "allow_over_800w_boost",
        "enable_standby_disconnect",
        "deep_standby_night_silence",
        "cloud_bridge_default",
        "block_cloud_ota",
        "cloud_mqtt_verify_tls",
    ):
        merged[bkey] = bool(merged[bkey])

    # Validate numeric ranges matching config.yaml schema 1:1
    merged["tls_listen_port"] = _validate_int(merged["tls_listen_port"], "tls_listen_port", 1024, 65535)
    merged["grid_target_w"] = _validate_int(merged["grid_target_w"], "grid_target_w", -50, 100)
    merged["deadband_w"] = _validate_int(merged["deadband_w"], "deadband_w", 5, 100)
    merged["pcs_temp_limit_c"] = _validate_float(merged["pcs_temp_limit_c"], "pcs_temp_limit_c", 55.0, 85.0)
    merged["cell_temp_charge_limit_c"] = _validate_float(
        merged["cell_temp_charge_limit_c"], "cell_temp_charge_limit_c", 35.0, 60.0
    )
    merged["cell_temp_boost_limit_c"] = _validate_float(
        merged["cell_temp_boost_limit_c"], "cell_temp_boost_limit_c", 40.0, 60.0
    )

    # Validate strings
    merged["discovery_prefix"] = str(merged.get("discovery_prefix", "homeassistant")).strip().strip("/") or "homeassistant"
    merged["device_name"] = str(merged.get("device_name", "Jackery Navi 2000")).strip() or "Jackery Navi 2000"
    merged["smart_meter_entity"] = str(merged.get("smart_meter_entity", "")).strip()
    merged["ac_outlet_switch_entity"] = str(merged.get("ac_outlet_switch_entity", "")).strip()
    merged["cloud_broker_host"] = (
        str(merged.get("cloud_broker_host", "")).strip() or "prodeu-energymanagement-mqtts.hello-tech.com"
    )
    merged["jackery_email"] = str(merged.get("jackery_email", "")).strip()

    log_level = str(merged.get("log_level", "INFO")).strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ValueError(f"log_level must be one of {', '.join(VALID_LOG_LEVELS)}")
    merged["log_level"] = log_level

    return {k: merged[k] for k in OPTION_KEYS}


WIZARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Jackery Navi 2000 Local — Setup Wizard</title>
<style>
  :root {
    --bg: #f4f6f8;
    --card: #ffffff;
    --card-alt: #f8fafc;
    --text: #1c2430;
    --muted: #5c6b7a;
    --border: #dde3ea;
    --primary: #03a9f4;
    --primary-dark: #0288d1;
    --ok: #1b873f;
    --ok-bg: #e7f6ec;
    --warn: #b25e09;
    --warn-bg: #fff4e5;
    --err: #c62828;
    --err-bg: #fdecec;
    --radius: 12px;
    --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #11161d;
      --card: #1b222c;
      --card-alt: #151b23;
      --text: #e7edf5;
      --muted: #98a6b8;
      --border: #2c3746;
      --primary: #29b6f6;
      --primary-dark: #039be5;
      --ok: #4ade80;
      --ok-bg: rgba(34, 197, 94, 0.14);
      --warn: #fbbf24;
      --warn-bg: rgba(245, 158, 11, 0.14);
      --err: #f87171;
      --err-bg: rgba(239, 68, 68, 0.15);
      --shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Oxygen, Ubuntu, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .wrap { max-width: 920px; margin: 0 auto; padding: 20px 16px 48px; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 18px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 42px; height: 42px; border-radius: 10px;
    background: linear-gradient(135deg, var(--primary), #00c853);
    display: flex; align-items: center; justify-content: center;
    color: #fff; font-weight: 700; font-size: 20px; flex-shrink: 0;
  }
  h1 { margin: 0; font-size: 1.25rem; }
  .subtitle { color: var(--muted); font-size: 0.88rem; margin: 2px 0 0; }
  .lang-switch {
    display: inline-flex; border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
    background: var(--card);
  }
  .lang-switch button {
    border: 0; background: transparent; color: var(--muted); padding: 6px 12px;
    cursor: pointer; font-weight: 600; font-size: 0.82rem;
  }
  .lang-switch button.active { background: var(--primary); color: #fff; }

  .stepper {
    display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; margin-bottom: 20px;
  }
  @media (max-width: 680px) { .stepper { grid-template-columns: repeat(2, 1fr); } }
  .step-btn {
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
    border-radius: 10px; padding: 10px 8px; cursor: pointer; text-align: left;
    display: flex; align-items: center; gap: 8px; font-size: 0.84rem; font-weight: 600;
    transition: border-color .15s, background .15s;
  }
  .step-btn .num {
    width: 24px; height: 24px; border-radius: 50%; background: var(--card-alt);
    border: 1px solid var(--border); display: inline-flex; align-items: center; justify-content: center;
    font-size: 0.78rem; flex-shrink: 0;
  }
  .step-btn.active { border-color: var(--primary); color: var(--text); }
  .step-btn.active .num { background: var(--primary); border-color: var(--primary); color: #fff; }

  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 20px; box-shadow: var(--shadow); margin-bottom: 16px;
  }
  .card h2 { margin: 0 0 8px; font-size: 1.1rem; }
  .card p.desc { margin: 0 0 16px; color: var(--muted); font-size: 0.92rem; }

  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  @media (max-width: 640px) { .grid-2 { grid-template-columns: 1fr; } }

  .check-tile {
    border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
    background: var(--card-alt); display: flex; flex-direction: column; gap: 4px;
  }
  .check-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-weight: 600; font-size: 0.92rem; }
  .check-sub { font-size: 0.82rem; color: var(--muted); word-break: break-word; }

  .badge {
    display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 0.75rem; font-weight: 700;
  }
  .badge.ok { background: var(--ok-bg); color: var(--ok); }
  .badge.warn { background: var(--warn-bg); color: var(--warn); }
  .badge.err { background: var(--err-bg); color: var(--err); }

  .alert {
    border-radius: 10px; padding: 12px 14px; font-size: 0.88rem; margin: 12px 0;
    border: 1px solid transparent;
  }
  .alert.ok { background: var(--ok-bg); color: var(--ok); border-color: var(--ok); }
  .alert.warn { background: var(--warn-bg); color: var(--warn); border-color: var(--warn); }
  .alert.err { background: var(--err-bg); color: var(--err); border-color: var(--err); }

  .route-box {
    background: var(--card-alt); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px; margin: 12px 0;
  }
  .route-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 6px 0; border-bottom: 1px dashed var(--border); font-size: 0.9rem;
  }
  .route-row:last-child { border-bottom: 0; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-weight: 600; }

  .tabs { display: flex; flex-wrap: wrap; gap: 6px; margin: 12px 0 8px; }
  .tab {
    border: 1px solid var(--border); background: var(--card-alt); color: var(--muted);
    border-radius: 8px; padding: 6px 12px; cursor: pointer; font-size: 0.83rem; font-weight: 600;
  }
  .tab.active { background: var(--primary); color: #fff; border-color: var(--primary); }
  .tab-body {
    background: var(--card-alt); border: 1px solid var(--border); border-radius: 10px;
    padding: 12px 14px; font-size: 0.88rem;
  }
  .tab-body ol { margin: 6px 0 0; padding-left: 20px; }
  .tab-body li { margin: 4px 0; }

  .field { margin-bottom: 14px; }
  .field label { display: block; font-weight: 600; font-size: 0.88rem; margin-bottom: 5px; }
  .field .hint { font-size: 0.8rem; color: var(--muted); margin-top: 4px; }
  input[type="text"], input[type="number"], input[type="password"], select {
    width: 100%; padding: 9px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--card-alt); color: var(--text); font-size: 0.92rem;
  }
  input:focus, select:focus { outline: 2px solid var(--primary); border-color: transparent; }

  .toggle-row {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 14px;
    padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px;
    background: var(--card-alt); margin-bottom: 10px;
  }
  .toggle-row .t-title { font-weight: 600; font-size: 0.9rem; }
  .toggle-row .t-desc { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }
  .toggle-row input[type="checkbox"] { width: 20px; height: 20px; margin-top: 2px; accent-color: var(--primary); flex-shrink: 0; }

  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    padding: 9px 16px; border-radius: 8px; cursor: pointer; font-weight: 600; font-size: 0.88rem;
  }
  .btn:hover { border-color: var(--primary); }
  .btn.primary { background: var(--primary); border-color: var(--primary); color: #fff; }
  .btn.primary:hover { background: var(--primary-dark); }
  .btn.danger { background: var(--err-bg); color: var(--err); border-color: var(--err); }
  .btn.sm { padding: 4px 10px; font-size: 0.78rem; }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }

  .nav-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 18px;
  }
  .summary-table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  .summary-table th, .summary-table td {
    text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border);
  }
  .summary-table tr.changed td { background: var(--ok-bg); }
  details { border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-top: 12px; background: var(--card-alt); }
  details summary { cursor: pointer; font-weight: 600; font-size: 0.9rem; }
  .hidden { display: none !important; }
  .inline-row { display: flex; gap: 8px; align-items: center; }
  .inline-row > :first-child { flex: 1; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="logo">J</div>
      <div>
        <h1>Jackery Navi 2000 Local</h1>
        <p class="subtitle" id="hdr-sub">Setup Wizard &amp; Live Diagnostics</p>
      </div>
    </div>
    <div style="display:flex;align-items:center;gap:10px;">
      <span class="badge ok" id="hdr-ver">v...</span>
      <div class="lang-switch">
        <button id="lang-en" onclick="setLang('en')">EN</button>
        <button id="lang-de" onclick="setLang('de')">DE</button>
      </div>
    </div>
  </header>

  <nav class="stepper" id="stepper">
    <button class="step-btn active" onclick="goStep(1)"><span class="num">1</span><span data-i18n="st1">System Check</span></button>
    <button class="step-btn" onclick="goStep(2)"><span class="num">2</span><span data-i18n="st2">Router &amp; LAN</span></button>
    <button class="step-btn" onclick="goStep(3)"><span class="num">3</span><span data-i18n="st3">Zero-Export</span></button>
    <button class="step-btn" onclick="goStep(4)"><span class="num">4</span><span data-i18n="st4">Safety &amp; Cloud</span></button>
    <button class="step-btn" onclick="goStep(5)"><span class="num">5</span><span data-i18n="st5">Save &amp; Apply</span></button>
  </nav>

  <!-- STEP 1: SYSTEM CHECK -->
  <section class="card step-pane" id="pane-1">
    <h2 data-i18n="s1_title">1. Live System &amp; Network Check</h2>
    <p class="desc" data-i18n="s1_desc">Automatically verifies Mosquitto, DNS interception, TLS Proxy (Port 8883), and your Jackery Navi 2000 connection.</p>
    <div class="grid-2" id="diag-grid"></div>
    <div id="s1-alerts"></div>
    <div class="nav-bar">
      <button class="btn" onclick="refreshStatus()" data-i18n="btn_refresh">Refresh Status</button>
      <button class="btn primary" onclick="goStep(2)" data-i18n="btn_next">Next →</button>
    </div>
  </section>

  <!-- STEP 2: ROUTER & LAN -->
  <section class="card step-pane hidden" id="pane-2">
    <h2 data-i18n="s2_title">2. Router Static Route &amp; Network</h2>
    <p class="desc" data-i18n="s2_desc">Add this single static IPv4 route on your router so the Jackery's DNS queries reach Home Assistant locally.</p>

    <div class="route-box">
      <div class="route-row">
        <span data-i18n="rt_dest">Destination Network</span>
        <span><span class="mono">223.5.5.5</span> <button class="btn sm" onclick="copyVal('223.5.5.5')">Copy</button></span>
      </div>
      <div class="route-row">
        <span data-i18n="rt_mask">Subnet Mask / Prefix</span>
        <span><span class="mono">255.255.255.255 (/32)</span> <button class="btn sm" onclick="copyVal('255.255.255.255')">Copy</button></span>
      </div>
      <div class="route-row">
        <span data-i18n="rt_gw">Gateway (Your Home Assistant LAN IP)</span>
        <span><span class="mono" id="rt-ha-ip">...</span> <button class="btn sm" onclick="copyVal(document.getElementById('rt-ha-ip').textContent)">Copy</button></span>
      </div>
    </div>

    <div id="s2-live-banner"></div>

    <div class="tabs" id="router-tabs">
      <button class="tab active" onclick="showRouter('fritz', this)">Fritz!Box</button>
      <button class="tab" onclick="showRouter('unifi', this)">UniFi</button>
      <button class="tab" onclick="showRouter('openwrt', this)">OpenWrt</button>
      <button class="tab" onclick="showRouter('opnsense', this)">OPNsense</button>
      <button class="tab" onclick="showRouter('other', this)" data-i18n="rt_other">Other</button>
    </div>
    <div class="tab-body" id="router-guide"></div>

    <div class="grid-2" style="margin-top:16px;">
      <div class="field">
        <label for="f-ha-ip" data-i18n="lbl_ha_ip">Home Assistant LAN IP (optional override)</label>
        <input type="text" id="f-ha-ip" placeholder="Auto-detected" oninput="updateRoutePreview()" />
        <div class="hint" data-i18n="hint_ha_ip">Leave empty for auto-detection. Set manually if your host has multiple NICs.</div>
      </div>
      <div class="field">
        <label for="f-allowed-ip" data-i18n="lbl_dev_ip">Allowed Jackery LAN IP (optional extra lock)</label>
        <div class="inline-row">
          <input type="text" id="f-allowed-ip" placeholder="e.g. 192.168.178.60" />
          <button class="btn sm" id="btn-use-dev-ip" onclick="useDetectedDevIp()" data-i18n="btn_use_detected">Use detected</button>
        </div>
        <div class="hint" data-i18n="hint_dev_ip">Adds an IP allowlist on port 8883 in addition to the automatic TOFU device lock.</div>
      </div>
    </div>

    <div class="field">
      <label for="f-dev-name" data-i18n="lbl_dev_name">Device Name in Home Assistant</label>
      <input type="text" id="f-dev-name" placeholder="Jackery Navi 2000" />
    </div>

    <div class="nav-bar">
      <button class="btn" onclick="goStep(1)" data-i18n="btn_back">← Back</button>
      <button class="btn primary" onclick="goStep(3)" data-i18n="btn_next">Next →</button>
    </div>
  </section>

  <!-- STEP 3: SMART METER & ZERO-EXPORT -->
  <section class="card step-pane hidden" id="pane-3">
    <h2 data-i18n="s3_title">3. Smart Meter, Zero-Export &amp; Standby Switch</h2>
    <p class="desc" data-i18n="s3_desc">Select your Home Assistant grid power sensor for automatic zero-export regulation and optionally a smart AC plug for Deep Standby.</p>

    <div class="toggle-row">
      <div>
        <div class="t-title" data-i18n="lbl_ctrl">Enable Built-in Control Plane &amp; Zero-Export</div>
        <div class="t-desc" data-i18n="hint_ctrl">Exposes operating modes, AC output limit, target-SOC grid charging, and automatic zero-export regulation.</div>
      </div>
      <input type="checkbox" id="f-enable-ctrl" />
    </div>

    <div class="field">
      <label for="f-meter-select" data-i18n="lbl_meter">Smart Meter Power Sensor (Watts: + import / − export)</label>
      <div class="inline-row" style="margin-bottom:6px;">
        <input type="text" id="f-meter-filter" placeholder="Filter power sensors..." oninput="renderEntityDropdowns()" />
        <button class="btn sm" onclick="loadEntities()" data-i18n="btn_reload_ent">Reload HA Entities</button>
      </div>
      <select id="f-meter-select" onchange="syncSelectToInput('f-meter-select','f-meter')"></select>
      <input type="text" id="f-meter" style="margin-top:6px;" placeholder="sensor.smart_meter_power (or leave empty)" />
      <div class="hint" data-i18n="hint_meter">Leave empty if you only want telemetry &amp; manual/mode control without automatic zero-export.</div>
    </div>

    <div class="grid-2">
      <div class="field">
        <label for="f-grid-target" data-i18n="lbl_grid_target">Grid Import Target (W)</label>
        <input type="number" id="f-grid-target" min="-50" max="100" step="1" />
        <div class="hint" data-i18n="hint_grid_target">Small import buffer to avoid unwanted export (default: 10 W).</div>
      </div>
      <div class="field">
        <label for="f-deadband" data-i18n="lbl_deadband">Controller Deadband (±W)</label>
        <input type="number" id="f-deadband" min="5" max="100" step="1" />
        <div class="hint" data-i18n="hint_deadband">Ignore grid jitter inside this window (default: 15 W).</div>
      </div>
    </div>

    <div class="field" style="margin-top:8px;">
      <label for="f-outlet-select" data-i18n="lbl_outlet">Optional Switchable AC Outlet / Relay (Standby Protection)</label>
      <input type="text" id="f-outlet-filter" style="margin-bottom:6px;" placeholder="Filter switches..." oninput="renderEntityDropdowns()" />
      <select id="f-outlet-select" onchange="syncSelectToInput('f-outlet-select','f-outlet')"></select>
      <input type="text" id="f-outlet" style="margin-top:6px;" placeholder="switch.jackery_ac_outlet (optional)" />
      <div class="hint" data-i18n="hint_outlet">Disconnects AC after 5 min idle when empty/Hold mode (saves 15–25 W) and enables Deep Standby.</div>
    </div>

    <div class="toggle-row">
      <div>
        <div class="t-title" data-i18n="lbl_standby">Enable Automatic AC Standby Disconnect</div>
        <div class="t-desc" data-i18n="hint_standby">Turns off the configured AC switch after 5 min idle and turns it back on when solar starts (&gt;120 W) or SOC recovers.</div>
      </div>
      <input type="checkbox" id="f-standby" />
    </div>
    <div class="toggle-row">
      <div>
        <div class="t-title" data-i18n="lbl_night">Deep Standby Radio Silence</div>
        <div class="t-desc" data-i18n="hint_night">Mutes polling overnight / after idle disconnect when PV = 0 (after one 15 s snapshot); resumes on PV start or sunrise.</div>
      </div>
      <input type="checkbox" id="f-night" />
    </div>

    <div class="nav-bar">
      <button class="btn" onclick="goStep(2)" data-i18n="btn_back">← Back</button>
      <button class="btn primary" onclick="goStep(4)" data-i18n="btn_next">Next →</button>
    </div>
  </section>

  <!-- STEP 4: SAFETY, BOOST & CLOUD -->
  <section class="card step-pane hidden" id="pane-4">
    <h2 data-i18n="s4_title">4. Safety Limits &amp; Optional Cloud Bridge</h2>
    <p class="desc" data-i18n="s4_desc">Configure AC power cap, thermal protection, and optional live-toggleable Cloud Bridge.</p>

    <div class="toggle-row">
      <div>
        <div class="t-title" data-i18n="lbl_boost">Unlock AC Output Limit &gt; 800 W (up to 1200 W)</div>
        <div class="t-desc" data-i18n="hint_boost">Default: OFF (strict 800 W limit). Only enable if your home circuit wiring and local grid regulations allow &gt; 800 W.</div>
      </div>
      <input type="checkbox" id="f-boost" onchange="toggleBoostWarn()" />
    </div>
    <div class="alert warn hidden" id="boost-warn" data-i18n="warn_boost">
      Warning: Enabling &gt; 800 W is at your own risk. Verify your circuit breaker, wiring, and local plug-in solar regulations first.
    </div>

    <div class="toggle-row" style="margin-top:14px;">
      <div>
        <div class="t-title" data-i18n="lbl_block_ota">Block Cloud Firmware / OTA Updates</div>
        <div class="t-desc" data-i18n="hint_block_ota">Default: ON. Blocks OTA/firmware downlink commands in Cloud Bridge and returns NXDOMAIN for non-MQTT vendor API domains.</div>
      </div>
      <input type="checkbox" id="f-block-ota" />
    </div>

    <div class="toggle-row">
      <div>
        <div class="t-title" data-i18n="lbl_cloud_def">Enable Cloud Bridge on Startup</div>
        <div class="t-desc" data-i18n="hint_cloud_def">Default: OFF (100% local). You can always toggle Cloud Bridge live anytime via switch.cloud_bridge in Home Assistant.</div>
      </div>
      <input type="checkbox" id="f-cloud-def" />
    </div>

    <div class="field">
      <label for="f-cloud-host" data-i18n="lbl_cloud_host">Regional Jackery Cloud MQTT Broker</label>
      <div class="tabs" style="margin-top:0;">
        <button class="tab" type="button" onclick="setBroker('prodeu-energymanagement-mqtts.hello-tech.com')">EU (Default)</button>
        <button class="tab" type="button" onclick="setBroker('produs-energymanagement-mqtts.hello-tech.com')">US</button>
      </div>
      <input type="text" id="f-cloud-host" />
    </div>

    <details>
      <summary data-i18n="sec_adv">Advanced Settings (Thermal Limits, Cloud Login, TOFU Lock, Log Level)</summary>
      <div style="margin-top:12px;">
        <div class="grid-2">
          <div class="field">
            <label for="f-pcs-temp">Inverter / PCS Thermal Limit (°C)</label>
            <input type="number" id="f-pcs-temp" min="55" max="85" step="0.5" />
          </div>
          <div class="field">
            <label for="f-cell-charge-temp">LFP Cell Charge Limit (°C)</label>
            <input type="number" id="f-cell-charge-temp" min="35" max="60" step="0.5" />
          </div>
          <div class="field">
            <label for="f-cell-boost-temp">LFP Cell Boost &gt;800 W Limit (°C)</label>
            <input type="number" id="f-cell-boost-temp" min="40" max="60" step="0.5" />
          </div>
          <div class="field">
            <label for="f-log-level">Log Level</label>
            <select id="f-log-level">
              <option value="INFO">INFO</option>
              <option value="DEBUG">DEBUG</option>
              <option value="WARNING">WARNING</option>
              <option value="ERROR">ERROR</option>
            </select>
          </div>
        </div>
        <div class="grid-2">
          <div class="field">
            <label for="f-email" data-i18n="lbl_email">Jackery Account Email (optional)</label>
            <input type="text" id="f-email" placeholder="Leave empty for auto-discovered credentials" />
          </div>
          <div class="field">
            <label for="f-pw" data-i18n="lbl_pw">Jackery Account Password (optional)</label>
            <input type="password" id="f-pw" placeholder="Leave empty to keep current" />
          </div>
        </div>
        <div class="toggle-row">
          <div>
            <div class="t-title" data-i18n="lbl_dns">Built-in 223.5.5.5 DNS Responder</div>
            <div class="t-desc" data-i18n="hint_dns">Disable only if using custom router DNAT/DNS rules.</div>
          </div>
          <input type="checkbox" id="f-dns-en" />
        </div>
        <div class="toggle-row">
          <div>
            <div class="t-title" data-i18n="lbl_tls">Zero-Config TLS MQTT Proxy (Port 8883)</div>
            <div class="t-desc" data-i18n="hint_tls">Disable only if Mosquitto terminates TLS 8883 directly.</div>
          </div>
          <input type="checkbox" id="f-tls-en" />
        </div>
        <div style="margin-top:10px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <span class="hint" id="tofu-info">TOFU Device Lock: ...</span>
          <button class="btn danger sm" type="button" onclick="resetTofuLock()" data-i18n="btn_reset_lock">Reset TOFU Device Lock</button>
        </div>
      </div>
    </details>

    <div class="nav-bar">
      <button class="btn" onclick="goStep(3)" data-i18n="btn_back">← Back</button>
      <button class="btn primary" onclick="goStep(5)" data-i18n="btn_next">Next →</button>
    </div>
  </section>

  <!-- STEP 5: REVIEW & APPLY -->
  <section class="card step-pane hidden" id="pane-5">
    <h2 data-i18n="s5_title">5. Review &amp; Apply Configuration</h2>
    <p class="desc" data-i18n="s5_desc">Review your settings below. Saving writes directly to the Home Assistant App configuration.</p>

    <table class="summary-table">
      <thead><tr><th data-i18n="th_opt">Option</th><th data-i18n="th_val">Value</th></tr></thead>
      <tbody id="summary-body"></tbody>
    </table>

    <div id="save-result"></div>

    <div class="nav-bar">
      <button class="btn" onclick="goStep(4)" data-i18n="btn_back">← Back</button>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="btn-save-only" onclick="saveOptions(false)" data-i18n="btn_save">Save Only</button>
        <button class="btn primary" id="btn-save-restart" onclick="saveOptions(true)" data-i18n="btn_save_restart">Save &amp; Restart App</button>
      </div>
    </div>
  </section>
</div>

<script>
const I18N = {
  en: {
    hdr_sub: "Setup Wizard & Live Diagnostics",
    st1: "System Check", st2: "Router & LAN", st3: "Zero-Export", st4: "Safety & Cloud", st5: "Save & Apply",
    s1_title: "1. Live System & Network Check",
    s1_desc: "Automatically verifies Mosquitto, DNS interception, TLS Proxy (Port 8883), and your Jackery Navi 2000 connection.",
    btn_refresh: "Refresh Status", btn_next: "Next →", btn_back: "← Back",
    s2_title: "2. Router Static Route & Network",
    s2_desc: "Add this single static IPv4 route on your router so the Jackery's DNS queries reach Home Assistant locally.",
    rt_dest: "Destination Network", rt_mask: "Subnet Mask / Prefix", rt_gw: "Gateway (Your Home Assistant LAN IP)",
    rt_other: "Other", lbl_ha_ip: "Home Assistant LAN IP (optional override)",
    hint_ha_ip: "Leave empty for auto-detection. Set manually if your host has multiple network interfaces.",
    lbl_dev_ip: "Allowed Jackery LAN IP (optional extra lock)", btn_use_detected: "Use detected",
    hint_dev_ip: "Adds an IP allowlist on port 8883 in addition to the automatic TOFU device lock.",
    lbl_dev_name: "Device Name in Home Assistant",
    s3_title: "3. Smart Meter, Zero-Export & Standby Switch",
    s3_desc: "Select your Home Assistant grid power sensor for automatic zero-export regulation and optionally a smart AC plug for Deep Standby.",
    lbl_ctrl: "Enable Built-in Control Plane & Zero-Export",
    hint_ctrl: "Exposes operating modes, AC output limit, target-SOC grid charging, and automatic zero-export regulation.",
    lbl_meter: "Smart Meter Power Sensor (Watts: + import / − export)", btn_reload_ent: "Reload HA Entities",
    hint_meter: "Leave empty if you only want telemetry & manual/mode control without automatic zero-export.",
    lbl_grid_target: "Grid Import Target (W)", hint_grid_target: "Small import buffer to avoid unwanted export (default: 10 W).",
    lbl_deadband: "Controller Deadband (±W)", hint_deadband: "Ignore grid jitter inside this window (default: 15 W).",
    lbl_outlet: "Optional Switchable AC Outlet / Relay (Standby Protection)",
    hint_outlet: "Disconnects AC after 5 min idle when empty/Hold mode (saves 15–25 W) and enables Deep Standby.",
    lbl_standby: "Enable Automatic AC Standby Disconnect",
    hint_standby: "Turns off the configured AC switch after 5 min idle and turns it back on when solar starts (>120 W) or SOC recovers.",
    lbl_night: "Deep Standby Radio Silence",
    hint_night: "Mutes polling overnight / after idle disconnect when PV = 0 (after one 15 s snapshot); resumes on PV start or sunrise.",
    s4_title: "4. Safety Limits & Optional Cloud Bridge",
    s4_desc: "Configure AC power cap, thermal protection, and optional live-toggleable Cloud Bridge.",
    lbl_boost: "Unlock AC Output Limit > 800 W (up to 1200 W)",
    hint_boost: "Default: OFF (strict 800 W limit). Only enable if your home circuit wiring and local grid regulations allow > 800 W.",
    warn_boost: "Warning: Enabling > 800 W is at your own risk. Verify your circuit breaker, wiring, and local plug-in solar regulations first.",
    lbl_block_ota: "Block Cloud Firmware / OTA Updates",
    hint_block_ota: "Default: ON. Blocks OTA/firmware downlink commands in Cloud Bridge and returns NXDOMAIN for non-MQTT vendor API domains.",
    lbl_cloud_def: "Enable Cloud Bridge on Startup",
    hint_cloud_def: "Default: OFF (100% local). You can always toggle Cloud Bridge live anytime via switch.cloud_bridge in Home Assistant.",
    lbl_cloud_host: "Regional Jackery Cloud MQTT Broker",
    sec_adv: "Advanced Settings (Thermal Limits, Cloud Login, TOFU Lock, Log Level)",
    lbl_email: "Jackery Account Email (optional)", lbl_pw: "Jackery Account Password (optional)",
    lbl_dns: "Built-in 223.5.5.5 DNS Responder", hint_dns: "Disable only if using custom router DNAT/DNS rules.",
    lbl_tls: "Zero-Config TLS MQTT Proxy (Port 8883)", hint_tls: "Disable only if Mosquitto terminates TLS 8883 directly.",
    btn_reset_lock: "Reset TOFU Device Lock",
    s5_title: "5. Review & Apply Configuration",
    s5_desc: "Review your settings below. Saving writes directly to the Home Assistant App configuration.",
    th_opt: "Option", th_val: "Value", btn_save: "Save Only", btn_save_restart: "Save & Restart App",
    pick_none: "— None / Not configured —",
    st_ok: "OK", st_wait: "Waiting", st_err: "Action Required", st_off: "Disabled",
    err_port8883: "Port 8883 is currently occupied (usually by Mosquitto broker). Go to Settings → Apps → Mosquitto broker → Configuration → Network, clear the 8883/tcp field, restart Mosquitto, then restart this App.",
    err_loopback: "Auto-detected HA LAN IP is 127.0.0.1! Please enter your real Home Assistant LAN IP in Step 2.",
    dev_connected: "Jackery Navi 2000 detected & connected!",
    dev_waiting: "Waiting for Jackery connection... After adding the router route, briefly reconnect the Jackery's Wi-Fi or power-cycle its AC outlet for 10 seconds.",
    saved_ok: "Configuration saved to Home Assistant Supervisor!",
    restarting: "App is restarting to apply changes... reconnecting automatically.",
    reconnected: "App restarted and is back online!"
  },
  de: {
    hdr_sub: "Konfigurations-Assistent & Live-Diagnose",
    st1: "System-Check", st2: "Router & LAN", st3: "Nulleinspeisung", st4: "Schutz & Cloud", st5: "Speichern",
    s1_title: "1. Live System- & Netzwerk-Check",
    s1_desc: "Prüft automatisch Mosquitto, DNS-Responder (223.5.5.5), TLS-Proxy (Port 8883) und die Verbindung zum Jackery Navi 2000.",
    btn_refresh: "Status aktualisieren", btn_next: "Weiter →", btn_back: "← Zurück",
    s2_title: "2. Statische Router-Route & Netzwerk",
    s2_desc: "Lege diese eine statische IPv4-Route im Router an, damit DNS-Anfragen des Jackery lokal bei Home Assistant landen.",
    rt_dest: "Ziel-Netzwerk", rt_mask: "Subnetzmaske / Präfix", rt_gw: "Gateway (Deine Home Assistant LAN-IP)",
    rt_other: "Andere", lbl_ha_ip: "Home Assistant LAN-IP (optionale Vorgabe)",
    hint_ha_ip: "Leer lassen für automatische Erkennung. Manuell setzen bei mehreren Netzwerkkarten.",
    lbl_dev_ip: "Erlaubte Jackery LAN-IP (optionaler Zusatzschutz)", btn_use_detected: "Erkannte IP",
    hint_dev_ip: "Zusätzliche IP-Sperre auf Port 8883 zusätzlich zur automatischen TOFU-Gerätesperre.",
    lbl_dev_name: "Gerätename in Home Assistant",
    s3_title: "3. Smart Meter, Nulleinspeisung & Standby-Steckdose",
    s3_desc: "Wähle deinen Stromzähler-Sensor für automatische Nulleinspeisung sowie optional eine schaltbare AC-Steckdose für Deep Standby.",
    lbl_ctrl: "Eingebaute Steuerung & Nulleinspeisung aktivieren",
    hint_ctrl: "Stellt Betriebsmodi, AC-Limit, Ziel-SOC-Netzladung und automatische Nulleinspeisung als HA-Entitäten bereit.",
    lbl_meter: "Smart-Meter-Sensor (Watt: + Bezug / − Einspeisung)", btn_reload_ent: "HA-Entitäten laden",
    hint_meter: "Leer lassen, wenn nur Telemetrie & manuelle Steuerung ohne Nulleinspeisung gewünscht sind.",
    lbl_grid_target: "Ziel-Netzbezug (W)", hint_grid_target: "Kleiner Puffer gegen ungewollte Einspeisung (Standard: 10 W).",
    lbl_deadband: "Regler-Totband (±W)", hint_deadband: "Ignoriert kleine Schwankungen in diesem Fenster (Standard: 15 W).",
    lbl_outlet: "Optionale schaltbare AC-Steckdose / Relais (Standby-Schutz)",
    hint_outlet: "Trennt AC nach 5 Min. Leerlauf bei leerem Akku/Halten (spart 15–25 W) und ermöglicht Deep Standby.",
    lbl_standby: "Automatischen AC-Standby-Schutz aktivieren",
    hint_standby: "Schaltet die Steckdose nach 5 Min. Leerlauf ab und bei PV-Start (>120 W) oder SOC-Erholung wieder ein.",
    lbl_night: "Funkstille für Deep Standby",
    hint_night: "Pausiert Polling nachts / nach Leerlauf-Trennung bei PV = 0 (nach 15-s-Snapshot); wacht bei PV oder Sonnenaufgang auf.",
    s4_title: "4. Sicherheit & optionale Cloud-Bridge",
    s4_desc: "Konfiguriere AC-Ausgangslimit, Temperaturschutz und die optional zuschaltbare Cloud-Bridge.",
    lbl_boost: "AC-Ausgangslimit > 800 W freischalten (bis 1200 W)",
    hint_boost: "Standard: AUS (strikt 800 W). Nur aktivieren, wenn Hausleitung und Vorschriften > 800 W zulassen.",
    warn_boost: "Achtung: > 800 W erfolgt auf eigene Verantwortung. Prüfe vorher Leitungsschutz, Verkabelung und lokale VDE-/Netzbetreiber-Regeln.",
    lbl_block_ota: "Cloud Firmware- / OTA-Updates blockieren",
    hint_block_ota: "Standard: EIN. Blockiert OTA-/Firmware-Befehle in der Cloud-Bridge und liefert NXDOMAIN für Nicht-MQTT-Herstellerdomains.",
    lbl_cloud_def: "Cloud-Bridge beim Start standardmäßig aktivieren",
    hint_cloud_def: "Standard: AUS (100 % lokal). Kann jederzeit live über switch.cloud_bridge in Home Assistant umgeschaltet werden.",
    lbl_cloud_host: "Regionaler Jackery Cloud MQTT-Broker",
    sec_adv: "Erweiterte Einstellungen (Temperatur-Limits, Cloud-Login, TOFU-Lock, Log-Level)",
    lbl_email: "Jackery Account E-Mail (optional)", lbl_pw: "Jackery Account Passwort (optional)",
    lbl_dns: "Eingebauter 223.5.5.5 DNS-Responder", hint_dns: "Nur deaktivieren, wenn eigene Router-DNAT/DNS-Regeln genutzt werden.",
    lbl_tls: "Zero-Config TLS-MQTT-Proxy (Port 8883)", hint_tls: "Nur deaktivieren, wenn Mosquitto TLS 8883 direkt bedient.",
    btn_reset_lock: "TOFU-Gerätesperre zurücksetzen",
    s5_title: "5. Prüfen & Konfiguration übernehmen",
    s5_desc: "Prüfe deine Einstellungen. Beim Speichern werden sie direkt in die Home Assistant App-Konfiguration geschrieben.",
    th_opt: "Option", th_val: "Wert", btn_save: "Nur speichern", btn_save_restart: "Speichern & App neu starten",
    pick_none: "— Keine / Nicht konfiguriert —",
    st_ok: "OK", st_wait: "Wartet", st_err: "Handlung nötig", st_off: "Aus",
    err_port8883: "Port 8883 ist aktuell belegt (meist durch Mosquitto broker). Öffne Einstellungen → Apps → Mosquitto broker → Konfiguration → Netzwerk, leere das Feld 8883/tcp, starte Mosquitto neu und danach diese App.",
    err_loopback: "Auto-erkannte HA LAN-IP ist 127.0.0.1! Bitte trage deine echte Home Assistant LAN-IP in Schritt 2 ein.",
    dev_connected: "Jackery Navi 2000 erkannt & verbunden!",
    dev_waiting: "Warte auf Jackery-Verbindung... Nach dem Anlegen der Router-Route kurz WLAN am Jackery trennen oder AC-Steckdose für 10 Sek. aus-/einschalten.",
    saved_ok: "Konfiguration erfolgreich in Home Assistant gespeichert!",
    restarting: "App wird neu gestartet... Verbindung wird automatisch wiederhergestellt.",
    reconnected: "App neu gestartet und wieder online!"
  }
};

const ROUTER_GUIDES = {
  fritz: {
    en: "<ol><li>Open <b>Home Network → Network → Network Settings → IPv4 Routes → New IPv4 Route</b>.</li><li>Set IPv4 network to <code>223.5.5.5</code>, Subnet mask to <code>255.255.255.255</code>, Gateway to <code>{IP}</code>.</li><li>Check <b>IPv4 route active</b> and click <b>Apply</b>.</li></ol>",
    de: "<ol><li>Öffne <b>Heimnetz → Netzwerk → Netzwerkeinstellungen → IPv4-Routen → Neue IPv4-Route</b>.</li><li>IPv4-Netzwerk: <code>223.5.5.5</code>, Subnetzmaske: <code>255.255.255.255</code>, Gateway: <code>{IP}</code>.</li><li>Haken bei <b>IPv4-Route aktiv</b> setzen und <b>Übernehmen</b>.</li></ol>"
  },
  unifi: {
    en: "<ol><li>Open <b>Settings → Routing → Static Routes → Create Entry</b>.</li><li>Type: <code>Next Hop</code>, Destination Network: <code>223.5.5.5/32</code>, Next Hop: <code>{IP}</code>, Distance: <code>1</code>.</li><li>Click <b>Add</b>.</li></ol>",
    de: "<ol><li>Öffne <b>Einstellungen → Routing → Statische Routen → Eintrag erstellen</b>.</li><li>Typ: <code>Next Hop</code>, Zielnetz: <code>223.5.5.5/32</code>, Next Hop: <code>{IP}</code>, Distanz: <code>1</code>.</li><li>Auf <b>Hinzufügen</b> klicken.</li></ol>"
  },
  openwrt: {
    en: "<ol><li>Open <b>Network → Routing → Static IPv4 Routes → Add</b>.</li><li>Interface: <code>lan</code>, Target: <code>223.5.5.5/32</code>, IPv4-Gateway: <code>{IP}</code>.</li><li>Click <b>Save &amp; Apply</b>.</li></ol>",
    de: "<ol><li>Öffne <b>Netzwerk → Routing → Statische IPv4-Routen → Hinzufügen</b>.</li><li>Schnittstelle: <code>lan</code>, Ziel: <code>223.5.5.5/32</code>, IPv4-Gateway: <code>{IP}</code>.</li><li>Auf <b>Speichern &amp; Anwenden</b> klicken.</li></ol>"
  },
  opnsense: {
    en: "<ol><li>Add <code>{IP}</code> as a LAN gateway under <b>System → Gateways → Configuration</b>.</li><li>Add a route under <b>System → Routes → Configuration</b>: Network <code>223.5.5.5/32</code> → Gateway <code>{IP}</code>.</li><li>Apply changes.</li></ol>",
    de: "<ol><li>Lege <code>{IP}</code> als LAN-Gateway unter <b>System → Gateways → Konfiguration</b> an.</li><li>Erstelle unter <b>System → Routen → Konfiguration</b> die Route <code>223.5.5.5/32</code> → Gateway <code>{IP}</code>.</li><li>Änderungen anwenden.</li></ol>"
  },
  other: {
    en: "<ol><li>Open your router's <b>LAN → Static Routing</b> (or <b>Advanced Routing</b>) settings.</li><li>Add a host route: Destination <code>223.5.5.5</code>, Mask <code>255.255.255.255</code>, Gateway <code>{IP}</code>.</li><li>Save &amp; apply.</li></ol>",
    de: "<ol><li>Öffne im Router die Seite <b>LAN → Statisches Routing</b> (oder <b>Erweitertes Routing</b>).</li><li>Host-Route anlegen: Ziel <code>223.5.5.5</code>, Maske <code>255.255.255.255</code>, Gateway <code>{IP}</code>.</li><li>Speichern &amp; übernehmen.</li></ol>"
  }
};

let lang = (navigator.language || "en").toLowerCase().startsWith("de") ? "de" : "en";
let currentStep = 1;
let currentRouter = "fritz";
let initialOptions = null;
let lastStatus = null;
let cachedEntities = { power_sensors: [], switches: [] };
let formInitialized = false;

function t(key) { return (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key; }

function setLang(l) {
  lang = l === "de" ? "de" : "en";
  document.getElementById("lang-en").classList.toggle("active", lang === "en");
  document.getElementById("lang-de").classList.toggle("active", lang === "de");
  document.getElementById("hdr-sub").textContent = t("hdr_sub");
  document.querySelectorAll("[data-i18n]").forEach(el => { el.textContent = t(el.dataset.i18n); });
  updateRouterGuide();
  renderEntityDropdowns();
  if (lastStatus) renderStatus(lastStatus);
  if (currentStep === 5) renderSummary();
}

function goStep(n) {
  currentStep = n;
  document.querySelectorAll(".step-pane").forEach((el, idx) => el.classList.toggle("hidden", idx + 1 !== n));
  document.querySelectorAll(".step-btn").forEach((el, idx) => el.classList.toggle("active", idx + 1 === n));
  if (n === 3 && cachedEntities.power_sensors.length === 0) loadEntities();
  if (n === 5) renderSummary();
}

function showRouter(key, btn) {
  currentRouter = key;
  document.querySelectorAll("#router-tabs .tab").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  updateRouterGuide();
}

function effectiveHaIp() {
  const manual = document.getElementById("f-ha-ip").value.trim();
  return manual || (lastStatus && lastStatus.detected_ha_ip) || "192.168.178.50";
}

function updateRoutePreview() {
  document.getElementById("rt-ha-ip").textContent = effectiveHaIp();
  updateRouterGuide();
}

function updateRouterGuide() {
  const tpl = (ROUTER_GUIDES[currentRouter] && ROUTER_GUIDES[currentRouter][lang]) || "";
  document.getElementById("router-guide").innerHTML = tpl.replaceAll("{IP}", escapeHtml(effectiveHaIp()));
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function copyVal(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).catch(() => {});
  }
}

function setBroker(host) {
  document.getElementById("f-cloud-host").value = host;
}

function toggleBoostWarn() {
  document.getElementById("boost-warn").classList.toggle("hidden", !document.getElementById("f-boost").checked);
}

function useDetectedDevIp() {
  const ip = (lastStatus && (lastStatus.tls.last_peer_ip || lastStatus.dns.last_client_ip)) || "";
  if (ip) document.getElementById("f-allowed-ip").value = ip;
}

function syncSelectToInput(selId, inpId) {
  const val = document.getElementById(selId).value;
  document.getElementById(inpId).value = val;
}

function populateForm(opts) {
  initialOptions = JSON.parse(JSON.stringify(opts));
  document.getElementById("f-ha-ip").value = opts.ha_host_ip || "";
  document.getElementById("f-allowed-ip").value = opts.allowed_device_ip || "";
  document.getElementById("f-dev-name").value = opts.device_name || "Jackery Navi 2000";
  document.getElementById("f-enable-ctrl").checked = !!opts.enable_controller;
  document.getElementById("f-meter").value = opts.smart_meter_entity || "";
  document.getElementById("f-grid-target").value = opts.grid_target_w;
  document.getElementById("f-deadband").value = opts.deadband_w;
  document.getElementById("f-outlet").value = opts.ac_outlet_switch_entity || "";
  document.getElementById("f-standby").checked = !!opts.enable_standby_disconnect;
  document.getElementById("f-night").checked = !!opts.deep_standby_night_silence;
  document.getElementById("f-boost").checked = !!opts.allow_over_800w_boost;
  document.getElementById("f-block-ota").checked = opts.block_cloud_ota !== false;
  document.getElementById("f-cloud-def").checked = !!opts.cloud_bridge_default;
  document.getElementById("f-cloud-host").value = opts.cloud_broker_host || "prodeu-energymanagement-mqtts.hello-tech.com";
  document.getElementById("f-pcs-temp").value = opts.pcs_temp_limit_c;
  document.getElementById("f-cell-charge-temp").value = opts.cell_temp_charge_limit_c;
  document.getElementById("f-cell-boost-temp").value = opts.cell_temp_boost_limit_c;
  document.getElementById("f-log-level").value = opts.log_level || "INFO";
  document.getElementById("f-email").value = opts.jackery_email || "";
  document.getElementById("f-pw").value = "";
  document.getElementById("f-dns-en").checked = !!opts.dns_interception_enabled;
  document.getElementById("f-tls-en").checked = !!opts.tls_proxy_enabled;
  toggleBoostWarn();
  updateRoutePreview();
  renderEntityDropdowns();
}

function collectFormOptions() {
  const base = Object.assign({}, initialOptions || {});
  base.ha_host_ip = document.getElementById("f-ha-ip").value.trim();
  base.allowed_device_ip = document.getElementById("f-allowed-ip").value.trim();
  base.device_name = document.getElementById("f-dev-name").value.trim() || "Jackery Navi 2000";
  base.enable_controller = document.getElementById("f-enable-ctrl").checked;
  base.smart_meter_entity = document.getElementById("f-meter").value.trim();
  base.grid_target_w = parseInt(document.getElementById("f-grid-target").value, 10);
  base.deadband_w = parseInt(document.getElementById("f-deadband").value, 10);
  base.ac_outlet_switch_entity = document.getElementById("f-outlet").value.trim();
  base.enable_standby_disconnect = document.getElementById("f-standby").checked;
  base.deep_standby_night_silence = document.getElementById("f-night").checked;
  base.allow_over_800w_boost = document.getElementById("f-boost").checked;
  base.block_cloud_ota = document.getElementById("f-block-ota").checked;
  base.cloud_bridge_default = document.getElementById("f-cloud-def").checked;
  base.cloud_broker_host = document.getElementById("f-cloud-host").value.trim();
  base.pcs_temp_limit_c = parseFloat(document.getElementById("f-pcs-temp").value);
  base.cell_temp_charge_limit_c = parseFloat(document.getElementById("f-cell-charge-temp").value);
  base.cell_temp_boost_limit_c = parseFloat(document.getElementById("f-cell-boost-temp").value);
  base.log_level = document.getElementById("f-log-level").value;
  base.jackery_email = document.getElementById("f-email").value.trim();
  base.jackery_password = document.getElementById("f-pw").value;
  base.dns_interception_enabled = document.getElementById("f-dns-en").checked;
  base.tls_proxy_enabled = document.getElementById("f-tls-en").checked;
  return base;
}

function renderStatus(st) {
  lastStatus = st;
  document.getElementById("hdr-ver").textContent = "v" + st.version;
  if (!formInitialized && st.options) {
    populateForm(st.options);
    formInitialized = true;
  }
  updateRoutePreview();

  const tiles = [];
  tiles.push({
    title: "Mosquitto Broker",
    cls: st.mqtt.connected ? "ok" : "err",
    badge: st.mqtt.connected ? t("st_ok") : t("st_err"),
    sub: st.mqtt.host + ":" + st.mqtt.port
  });
  tiles.push({
    title: "TLS Proxy (Port " + st.tls.listen_port + ")",
    cls: !st.tls.enabled ? "warn" : (st.tls.running ? "ok" : "err"),
    badge: !st.tls.enabled ? t("st_off") : (st.tls.running ? t("st_ok") : t("st_err")),
    sub: st.tls.error ? st.tls.error : ("Sessions: " + st.tls.active_sessions + (st.tls.locked_sn ? " · SN " + st.tls.locked_sn : ""))
  });
  tiles.push({
    title: "DNS Responder (" + st.dns.bind_ip + ":53)",
    cls: !st.dns.enabled ? "warn" : (st.dns.running ? "ok" : "err"),
    badge: !st.dns.enabled ? t("st_off") : (st.dns.running ? t("st_ok") : t("st_err")),
    sub: st.dns.error ? st.dns.error : ("Intercepts: " + st.dns.intercept_count + (st.dns.last_client_ip ? " · Last: " + st.dns.last_client_ip : ""))
  });
  const devOnline = st.device.online || st.tls.active_sessions > 0;
  tiles.push({
    title: "Jackery Navi 2000",
    cls: devOnline ? "ok" : "warn",
    badge: devOnline ? t("st_ok") : t("st_wait"),
    sub: devOnline
      ? ("SN: " + (st.device.gw_sn || "?") + " · SOC: " + (st.device.soc ?? "–") + "% · PV: " + (st.device.pv_w ?? 0) + " W")
      : (st.device.gw_sn ? ("Paired SN: " + st.device.gw_sn + " (offline/standby)") : "Not paired yet")
  });
  tiles.push({
    title: "Home Assistant API",
    cls: st.ha_api_enabled ? "ok" : "warn",
    badge: st.ha_api_enabled ? t("st_ok") : t("st_off"),
    sub: "HA LAN IP: " + st.detected_ha_ip
  });
  tiles.push({
    title: "Cloud Bridge",
    cls: st.cloud.connected ? "ok" : "warn",
    badge: st.cloud.enabled ? (st.cloud.connected ? "Online" : "Connecting") : "Local Only",
    sub: st.cloud.broker_host
  });

  document.getElementById("diag-grid").innerHTML = tiles.map(x =>
    `<div class="check-tile"><div class="check-top"><span>${escapeHtml(x.title)}</span><span class="badge ${x.cls}">${escapeHtml(x.badge)}</span></div><div class="check-sub">${escapeHtml(x.sub)}</div></div>`
  ).join("");

  const alerts = [];
  if (st.tls.error) alerts.push(`<div class="alert err">${escapeHtml(t("err_port8883"))}<br><small>${escapeHtml(st.tls.error)}</small></div>`);
  if (st.dns.enabled && st.detected_ha_ip === "127.0.0.1") alerts.push(`<div class="alert warn">${escapeHtml(t("err_loopback"))}</div>`);
  document.getElementById("s1-alerts").innerHTML = alerts.join("");

  const banner = document.getElementById("s2-live-banner");
  if (devOnline || st.dns.intercept_count > 0) {
    const detIp = st.tls.last_peer_ip || st.dns.last_client_ip || "";
    banner.innerHTML = `<div class="alert ok">${escapeHtml(t("dev_connected"))}${detIp ? " (" + escapeHtml(detIp) + ")" : ""}</div>`;
  } else {
    banner.innerHTML = `<div class="alert warn">${escapeHtml(t("dev_waiting"))}</div>`;
  }

  const detIp = st.tls.last_peer_ip || st.dns.last_client_ip || "";
  document.getElementById("btn-use-dev-ip").disabled = !detIp;
  document.getElementById("tofu-info").textContent = "TOFU Device Lock: " + (st.tls.locked_sn || "not paired yet");
}

function renderEntityDropdowns() {
  const mFilter = (document.getElementById("f-meter-filter").value || "").toLowerCase();
  const oFilter = (document.getElementById("f-outlet-filter").value || "").toLowerCase();
  const curMeter = document.getElementById("f-meter").value.trim();
  const curOutlet = document.getElementById("f-outlet").value.trim();

  const mSel = document.getElementById("f-meter-select");
  const mItems = cachedEntities.power_sensors.filter(e =>
    !mFilter || e.entity_id.toLowerCase().includes(mFilter) || e.friendly_name.toLowerCase().includes(mFilter)
  );
  mSel.innerHTML = `<option value="">${escapeHtml(t("pick_none"))}</option>` + mItems.map(e =>
    `<option value="${escapeHtml(e.entity_id)}" ${e.entity_id === curMeter ? "selected" : ""}>${escapeHtml(e.friendly_name)} (${escapeHtml(e.entity_id)}) [${escapeHtml(e.state)} ${escapeHtml(e.unit)}]</option>`
  ).join("");

  const oSel = document.getElementById("f-outlet-select");
  const oItems = cachedEntities.switches.filter(e =>
    !oFilter || e.entity_id.toLowerCase().includes(oFilter) || e.friendly_name.toLowerCase().includes(oFilter)
  );
  oSel.innerHTML = `<option value="">${escapeHtml(t("pick_none"))}</option>` + oItems.map(e =>
    `<option value="${escapeHtml(e.entity_id)}" ${e.entity_id === curOutlet ? "selected" : ""}>${escapeHtml(e.friendly_name)} (${escapeHtml(e.entity_id)}) [${escapeHtml(e.state)}]</option>`
  ).join("");
}

function renderSummary() {
  const opts = collectFormOptions();
  const keys = [
    "ha_host_ip","allowed_device_ip","device_name","enable_controller","smart_meter_entity",
    "grid_target_w","deadband_w","ac_outlet_switch_entity","enable_standby_disconnect",
    "deep_standby_night_silence","allow_over_800w_boost","block_cloud_ota","cloud_bridge_default","cloud_broker_host",
    "pcs_temp_limit_c","cell_temp_charge_limit_c","cell_temp_boost_limit_c","dns_interception_enabled",
    "tls_proxy_enabled","log_level"
  ];
  document.getElementById("summary-body").innerHTML = keys.map(k => {
    const val = opts[k];
    const orig = initialOptions ? initialOptions[k] : undefined;
    const changed = initialOptions && String(val) !== String(orig);
    const disp = val === "" ? "<em>(auto / empty)</em>" : escapeHtml(String(val));
    return `<tr class="${changed ? "changed" : ""}"><td class="mono">${escapeHtml(k)}</td><td>${disp}</td></tr>`;
  }).join("");
}

async function refreshStatus() {
  try {
    const r = await fetch("./api/status", { cache: "no-store" });
    if (r.ok) renderStatus(await r.json());
  } catch (_) {}
}

async function loadEntities() {
  try {
    const r = await fetch("./api/entities", { cache: "no-store" });
    if (r.ok) {
      cachedEntities = await r.json();
      renderEntityDropdowns();
    }
  } catch (_) {}
}

async function saveOptions(restart) {
  const resEl = document.getElementById("save-result");
  const b1 = document.getElementById("btn-save-only");
  const b2 = document.getElementById("btn-save-restart");
  b1.disabled = b2.disabled = true;
  resEl.innerHTML = "";
  try {
    const payload = { options: collectFormOptions(), restart: !!restart };
    const r = await fetch("./api/options", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await r.json();
    if (!r.ok || !data.ok) {
      resEl.innerHTML = `<div class="alert err">${escapeHtml(data.error || "Save failed")}</div>`;
      b1.disabled = b2.disabled = false;
      return;
    }
    if (!restart) {
      initialOptions = Object.assign({}, collectFormOptions(), { jackery_password: "" });
      resEl.innerHTML = `<div class="alert ok">${escapeHtml(t("saved_ok"))}</div>`;
      b1.disabled = b2.disabled = false;
      renderSummary();
      return;
    }
    resEl.innerHTML = `<div class="alert warn">${escapeHtml(t("restarting"))}</div>`;
    let attempts = 0;
    const poll = setInterval(async () => {
      attempts++;
      try {
        const pr = await fetch("./api/status", { cache: "no-store" });
        if (pr.ok && attempts >= 3) {
          clearInterval(poll);
          formInitialized = false;
          renderStatus(await pr.json());
          resEl.innerHTML = `<div class="alert ok">${escapeHtml(t("reconnected"))}</div>`;
          b1.disabled = b2.disabled = false;
          renderSummary();
        }
      } catch (_) {}
      if (attempts > 30) {
        clearInterval(poll);
        b1.disabled = b2.disabled = false;
      }
    }, 2000);
  } catch (e) {
    resEl.innerHTML = `<div class="alert err">${escapeHtml(String(e))}</div>`;
    b1.disabled = b2.disabled = false;
  }
}

async function resetTofuLock() {
  if (!confirm("Reset TOFU device lock so a replacement Jackery can pair?")) return;
  try {
    const r = await fetch("./api/reset-lock", { method: "POST" });
    if (r.ok) refreshStatus();
  } catch (_) {}
}

setLang(lang);
refreshStatus();
setInterval(refreshStatus, 3500);
</script>
</body>
</html>
"""


class SetupWizardServer:
    """Async aiohttp Ingress web server hosting the Configuration Wizard."""

    def __init__(
        self,
        get_status_fn: Callable[[], Dict[str, Any]],
        get_config_fn: Callable[[], AppConfig],
        list_entities_fn: Callable[[], Any],
        save_options_fn: Callable[[Dict[str, Any]], Any],
        restart_self_fn: Callable[[], Any],
        reset_tofu_lock_fn: Callable[[], bool],
        listen_port: int = 8099,
        listen_host: str = "0.0.0.0",
    ):
        self._get_status = get_status_fn
        self._get_config = get_config_fn
        self._list_entities = list_entities_fn
        self._save_options = save_options_fn
        self._restart_self = restart_self_fn
        self._reset_tofu_lock = reset_tofu_lock_fn
        self.listen_port = listen_port
        self.listen_host = listen_host
        self._runner: Optional[Any] = None
        self._site: Optional[Any] = None

    def build_app(self) -> "web.Application":
        @web.middleware
        async def ingress_only_middleware(request: "web.Request", handler: Any) -> "web.StreamResponse":
            if not is_allowed_ingress_peer(request.remote):
                logger.warning("Blocked direct non-Ingress request to Setup Wizard from %s", request.remote)
                return web.Response(status=403, text="Forbidden: Home Assistant Ingress access only")
            return await handler(request)

        app = web.Application(middlewares=[ingress_only_middleware])
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/entities", self._handle_entities)
        app.router.add_post("/api/options", self._handle_save_options)
        app.router.add_post("/api/reset-lock", self._handle_reset_lock)
        return app

    async def _handle_index(self, _request: "web.Request") -> "web.Response":
        return web.Response(
            text=WIZARD_HTML,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_status(self, _request: "web.Request") -> "web.Response":
        data = self._get_status()
        data["version"] = __version__
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def _handle_entities(self, _request: "web.Request") -> "web.Response":
        raw = await self._list_entities()
        filtered = filter_ha_entities(raw if isinstance(raw, list) else [])
        return web.json_response(filtered, headers={"Cache-Control": "no-store"})

    async def _handle_save_options(self, request: "web.Request") -> "web.Response":
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)

        incoming_opts = body.get("options", body)
        want_restart = bool(body.get("restart", False))
        try:
            validated = validate_and_merge_options(self._get_config(), incoming_opts)
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)

        ok, msg = await self._save_options(validated)
        if not ok:
            return web.json_response({"ok": False, "error": msg}, status=502)

        logger.info("Setup Wizard saved App configuration via Supervisor API (restart=%s)", want_restart)
        if want_restart:
            # Schedule restart slightly after sending the HTTP 200 response to the browser
            asyncio.get_running_loop().call_later(0.4, lambda: asyncio.create_task(self._restart_self()))
        return web.json_response({"ok": True, "restarting": want_restart})

    async def _handle_reset_lock(self, _request: "web.Request") -> "web.Response":
        ok = self._reset_tofu_lock()
        return web.json_response({"ok": ok})

    async def start(self) -> None:
        if not HAS_AIOHTTP_WEB:
            logger.warning("aiohttp unavailable — Setup Wizard Ingress UI disabled")
            return
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.listen_host, self.listen_port)
        await self._site.start()
        logger.info(
            "Setup Wizard Ingress UI listening on %s:%d (Ingress-only peer allowlist active)",
            self.listen_host,
            self.listen_port,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
