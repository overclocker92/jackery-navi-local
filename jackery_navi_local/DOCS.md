# Jackery Navi 2000 Local — Documentation

100% local control, zero-export regulation, and full telemetry for the **Jackery Navi 2000** in Home Assistant — no cloud dependency, no custom DNS server, and no manual extraction of device certificates or passwords.

> **Important — Use at Your Own Risk:** This is an unofficial open-source community project not affiliated with Jackery Inc., Hello-Tech, or Geneverse. Because it communicates directly with your hardware and writes control settings, **damage to the Jackery device, battery, inverter, or connected equipment — as well as warranty implications — cannot be ruled out**. Provided *"as is"* without warranty (MIT License). You are solely responsible for electrical safety and compliance with local grid regulations.

---

## Quick Setup (3 Steps)

### 1. Free Port `8883` in Mosquitto Broker

This App terminates `MQTTS` from the Jackery on port `8883` and forwards it to Mosquitto on port `1883`:

1. Open **Settings → Apps → Mosquitto broker → Configuration → Network**.
2. Clear the **Normal MQTT with SSL (`8883/tcp`)** field (leave it blank).
3. Click **Save** and restart **Mosquitto broker**.

### 2. Add One Static IPv4 Route on Your Router

Redirect the firmware's hardcoded DNS IP (`223.5.5.5`) to your Home Assistant LAN IP:

- **Destination Network:** `223.5.5.5`
- **Subnet Mask / Prefix:** `255.255.255.255` (`/32`)
- **Gateway / Next Hop:** `<Home Assistant LAN IP>` *(e.g., `192.168.178.50`)*

Example for **AVM Fritz!Box**: *Home Network → Network → Network Settings → IPv4 Routes → New IPv4 Route*. Works identically on UniFi, OpenWrt, OPNsense, Asus, TP-Link, and Synology routers.

*(If you already use custom router DNAT/DNS rules pointing port `8883` directly to Mosquitto, you can disable `dns_interception_enabled` and `tls_proxy_enabled` in the configuration.)*

### 3. Start the App & Open the Setup Wizard

1. Enable **Start on boot** and **Watchdog**, then click **Start**.
2. Click **Open Web UI** to launch the built-in **Setup Wizard** (English & German):
   - Verifies Mosquitto, Port `8883`, DNS (`223.5.5.5:53`), and live Jackery connection status.
   - Displays your router static route pre-filled with your detected Home Assistant LAN IP.
   - Lets you select your Smart Meter power sensor and optional AC outlet switch from live Home Assistant dropdowns, review safety & Cloud Bridge options, and click **Save & Restart App**.
3. Briefly reconnect the Jackery's Wi-Fi or toggle its AC outlet for 10 seconds to trigger immediate local pairing.
4. All sensors and controls appear automatically under **Settings → Devices & Services → MQTT → Jackery Navi 2000**.

*(All options can also be edited anytime directly under the App's **Configuration** tab.)*

---

## Key Configuration Options

| Option | Default | Description |
|---|---|---|
| `ha_host_ip` | *(empty = auto)* | Home Assistant LAN IP returned in DNS replies to the Jackery. |
| `dns_interception_enabled` | `true` | Runs the built-in `223.5.5.5:53` loopback DNS responder. |
| `tls_proxy_enabled` | `true` | Zero-Config TLS 1.2 proxy (`8883` → Mosquitto `1883`) with TOFU device lock. |
| `allowed_device_ip` | *(empty = TOFU)* | Optional fixed LAN IP of the Jackery as an extra allowlist on port `8883`. |
| `allow_over_800w_boost` | `false` | Strictly caps AC output at **800 W** by default. Set to `true` to unlock up to **1200 W** (at your own risk — observe local regulations & wiring limits). |
| `smart_meter_entity` | *(empty)* | Grid power sensor in Watts (positive = import, negative = export) for automatic zero-export regulation. |
| `ac_outlet_switch_entity` | *(empty)* | Optional smart plug/relay entity on the Jackery's AC connection for standby disconnect (saves 15–25 W) & Deep Standby. |
| `enable_standby_disconnect` | `true` | Turns off the configured AC outlet after 5 min idle (empty battery or Hold mode) and restores it automatically on solar start (`PV > 120 W`) or `SOC ≥ Min + 6%`. |
| `deep_standby_night_silence` | `true` | Pauses polling overnight / after idle AC disconnect when `PV = 0` (after one 15 s final snapshot); resumes automatically on PV start or sunrise. |
| `cloud_bridge_default` | `false` | `false` = 100% local. Toggle live anytime via `switch.cloud_bridge` in Home Assistant. |
| `block_cloud_ota` | `true` | Blocks OTA/firmware downlink commands in Cloud Bridge and returns `NXDOMAIN` on `223.5.5.5` DNS for non-MQTT vendor domains. |
| `cloud_broker_host` | `prodeu-...` | Regional Jackery Cloud MQTT broker hostname (EU default). |
| `cloud_mqtt_verify_tls` | `false` | Default `false` in case the upstream MQTT broker (`8883`) serves an expired server certificate. REST login (`8000`) always enforces strict TLS verification. |

---

## Control & Diagnostic Entities

- **Operating Modes & Power:**
  - Mode selector (`select`):
    - `Automatik (Nulleinspeisung)` — Automatic zero-export regulation
    - `Netz-Ladung bis Ziel-SOC` — AC grid charging until target SOC (automatically restores a temporarily raised `SOC Max` afterwards)
    - `Akku halten (Nur PV)` — Hold battery (solar charging only, 0 W AC output)
    - `Manuelle Ausgabe (Festwert)` — Fixed manual AC output setpoint
  - Post-charge mode, AC output limit (`600–800 W` / `1200 W`), manual output setpoint, SOC Min/Max, grid-charge target SOC.
- **Hardware Controls:** EPS emergency outlet, remote reboot button, device standby, auto-standby (low-power), 2h deep-standby, anti-backflow, grid feed-in power limit, forced-charge start/end SOC.
- **Cell & Hardware Diagnostics:**
  - `sensor.*cell_overview`: Cell voltage spread (mV) with individual cell voltages (`voltages_mv`), balancing flags (`balancing`), and cell temperatures (`temps_c`) as JSON attributes.
  - `sensor.*hw_diagnostics`: Overall health (`OK` / `Alarm` / `Fehler`) plus decoded EMS/PCS/BMS alarm & error details, feature flags, cycle count, relays/MOSFETs, insulation resistance, and firmware versions.
  - `button.*refresh_diagnostics`: Triggers an immediate full telemetry & 16S cell snapshot.
- **Cloud Bridge:** `switch.*cloud_bridge`, `binary_sensor.*cloud_connected`, `sensor.*cloud_bridge_status`.

---

## Security & Uninstalling

- **TOFU Device Lock:** The TLS proxy stores the serial number and credentials of the first valid Jackery Navi 2000 in `/data/discovered_device.json` (`0600`) and blocks other LAN clients. If you replace your hardware unit, delete `/data/discovered_device.json` and restart the App.
- **Preventing Unwanted Firmware Updates:** `block_cloud_ota` is enabled by default (drops OTA commands in Cloud Bridge and blocks non-MQTT vendor domains on `223.5.5.5` DNS). For full hardware-level isolation, also block outbound `LAN → WAN` internet access for the Jackery's IP/MAC in your router firewall — local control remains 100% unaffected.
- **Stopping or Uninstalling:** While the router static route `223.5.5.5/32 → HA IP` is active and this App is stopped, the device cannot reach the official cloud. To return to standard cloud operation, simply disable or delete the static route in your router.

---

## Troubleshooting

- **Device does not appear immediately:** Existing TCP sessions stay alive until reconnect. Briefly reconnect the Jackery's Wi-Fi or turn its AC outlet off for 10 seconds and back on.
- **Port `8883` already in use (`Address already in use`):** Verify that port `8883` is completely cleared in **Mosquitto broker → Configuration → Network** and restart Mosquitto.
- **No DNS queries in the App log:** Verify that your static route `223.5.5.5/32` points to your Home Assistant host's actual LAN IP (not an internal Docker IP like `172.30.x.x`).
- **Auto-detected IP shows `127.0.0.1`:** Set `ha_host_ip` manually in the App configuration to your Home Assistant host's LAN IP.
