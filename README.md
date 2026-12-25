# Jackery Navi 2000 Local — Home Assistant App

[![CI](https://github.com/overclocker92/jackery-navi-local/actions/workflows/ci.yml/badge.svg)](https://github.com/overclocker92/jackery-navi-local/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**100% local control, zero-export regulation, and full telemetry for the Jackery Navi 2000 in Home Assistant** — **no cloud dependency, no custom DNS server (Pi-hole/AdGuard), no SSH, and no manual extraction of device certificates or passwords**.

Works with any standard home router that supports a single static IPv4 route (e.g., AVM Fritz!Box, UniFi, Asus, TP-Link, Synology, OpenWrt, OPNsense).

> [!IMPORTANT]
> **Unofficial Community Project — Use at Your Own Risk:** This project is not affiliated with, endorsed by, or supported by Jackery Inc., Hello-Tech, or Geneverse. Because it directly interacts with your device over local network protocols and writes control parameters, **damage to your Jackery unit, battery, inverter, or connected electrical equipment — as well as potential warranty implications — cannot be ruled out**. The software is provided *"as is"* without any warranty under the [MIT License](LICENSE). You are solely responsible for safe operation, home circuit wiring, breaker ratings, and compliance with local grid and plug-in solar regulations.

---

## How It Works

The Jackery Navi 2000 firmware establishes its MQTT connection using two properties that allow a clean, non-invasive local integration:

1. The device resolves its MQTT broker (`*-energymanagement-mqtts.hello-tech.com`) via UDP port `53` directly to `223.5.5.5`.
2. When opening the subsequent `MQTTS` connection on TCP port `8883`, the device sends its serial number (`GW_SN`) and device password in the initial `MQTT CONNECT` packet.

By adding **one static host route** on your router (`223.5.5.5/32 → <Home Assistant LAN IP>`), those DNS queries reach this Home Assistant App directly:

```mermaid
flowchart LR
    J["Jackery Navi 2000<br/>(Wi-Fi)"] -->|"1. UDP/53 to 223.5.5.5<br/>(*mqtt*.hello-tech.com)"| R["Router<br/>Static Route:<br/>223.5.5.5/32 → HA IP"]
    R -->|"Forwarded in LAN"| DNS["HA App: Mini DNS<br/>(223.5.5.5:53 on lo)<br/>Reply: HA IP"]
    J -->|"2. MQTTS Port 8883<br/>(local LAN)"| PROXY["HA App: TLS Proxy<br/>Auto-Cert & Credential Rewrite"]
    PROXY -->|"MQTT Port 1883"| MOSQ["HA Mosquitto Broker"]
    MOSQ <-->|"Discovery, Controller,<br/>Fake-Cloud, Polling"| ENGINE["HA App: Control Engine"]
    ENGINE -.->|"Optional live switch<br/>(direct DNS via 1.1.1.1)"| CLOUD["Jackery Cloud (8883)"]
```

---

## Key Features

- **Built-in Setup Wizard (Home Assistant Ingress — "Open Web UI"):**
  - Guides you step-by-step directly inside Home Assistant (English & German UI): live preflight checks for Mosquitto, DNS (`223.5.5.5:53`), TLS Proxy (`8883`), and Jackery pairing status.
  - Pre-fills your router static-route instructions with your actual detected Home Assistant LAN IP and one-click copy buttons.
  - Fetches your Home Assistant power sensors and smart switches live for searchable dropdown selection, validates all settings, and saves directly to the Home Assistant App configuration.
- **Zero-Config TLS MQTT Proxy (Port `8883`) with TOFU Device Lock:**
  - Automatically generates an RSA-2048 TLS certificate on first startup.
  - Locks onto your first valid Jackery Navi 2000 via *Trust-On-First-Use* (TOFU), storing serial number and credentials atomically in `/data/discovered_device.json` (`chmod 0600`), and rejects any unauthorized LAN clients (with an optional `allowed_device_ip` restriction).
  - Transparently rewrites credentials and forwards traffic to your local Home Assistant Mosquitto broker (`1883`).
- **Comprehensive MQTT Discovery (140+ Sensors & 16S Cell Diagnostics):**
  - **Solar & AC Power:** PV string power, voltage, current, and lifetime energy; AC output, EPS output & energy, apparent/reactive power (`VA`/`var`), power factor, grid voltage & frequency.
  - **Battery & 16S Diagnostics:** Standard and high-resolution SOC, SOH, charge cycles, pack voltage, current, remaining capacity, **all 16 individual cell voltages, balancing flags, and cell temperatures** (`sensor.*cell_overview`), separate BMS and inverter/PCS temperature sensors, relay/MOSFET/fan/heater states, insulation resistance, and firmware versions.
  - **Fault & Alarm Decoding:** Plain-text decoding of EMS, PCS, and BMS alarm bitmasks and PCS error codes (`sensor.*hw_diagnostics` plus dedicated alarm sensors).
  - **Clean Energy Data:** Float rounding, publish deduplication, NaN/sentinel filtering, and monotonicity protection for lifetime energy counters (while preserving midnight resets for daily counters).
- **Built-in Control Plane & Zero-Export Controller:**
  - **Operating Modes:** Automatic zero-export (`Automatik (Nulleinspeisung)`), grid charging to target SOC (`Netz-Ladung bis Ziel-SOC`, including post-charge mode and automatic restoration of a temporarily raised `SOC Max`), hold battery / PV-only (`Akku halten (Nur PV)`), and fixed manual output (`Manuelle Ausgabe (Festwert)`).
  - **Zero-Export Regulation (Direct PCS Control):** Dead-time protection (`6.0 s`), sign-checked in-flight compensation (`7.0 s`), fast brake on sudden load drops, BMS low-SOC discharge hysteresis, VDE soft-start-aware anti-windup, edge debouncing, configurable target buffer & deadband, and stale-telemetry guard.
  - **AC Output Limit (`600–800 W`, optional up to `1200 W` via `allow_over_800w_boost` opt-in)** with automatic inverter and LFP cell temperature protection.
  - **Extended Hardware Controls with Verified Writes & Retries:** EPS outlet switch, SOC Min/Max, remote reboot, device standby, auto-standby (low-power), 2h deep-standby, anti-backflow switch, grid feed-in limit, and forced-charge start/end SOC.
- **Adaptive Polling & True Deep Standby:**
  - Polls every `2 s` during active PV/AC operation (`60 s` for 16S cell diagnostics) and slows to `5 min` while idle (`15 min` for cell diagnostics).
  - With an optional smart AC outlet/relay: automatically disconnects AC after 5 min idle when empty or in hold mode (saving 15–25 W standby draw), takes one final status snapshot after 15 s, enters full polling silence for Deep Standby overnight / when `PV = 0`, and automatically reconnects once solar production starts or SOC recovers.
- **Live-Toggleable Cloud Bridge (`switch.cloud_bridge`):**
  - **OFF by default** (100% local operation via built-in Fake-Cloud handshake).
  - Can be toggled ON live inside Home Assistant whenever you want to use the official mobile app or install firmware updates — completely loop-free via direct upstream DNS resolution (`1.1.1.1`).

---

## Prerequisites

- **Home Assistant OS** or **Home Assistant Supervised** (needed for Home Assistant Apps / Supervisor).
- The official **Mosquitto broker** App installed and running, with the **MQTT integration** configured in Home Assistant.
- A **static LAN IP** (or DHCP reservation) assigned to your Home Assistant host.
- A router that supports adding a **single static IPv4 route**.
- *(Optional, recommended)* A Home Assistant smart-meter power sensor (in Watts: positive = grid import, negative = grid export) for automatic zero-export regulation.
- *(Optional)* A switchable smart plug/relay on the Jackery's AC grid connection for automatic standby disconnect & Deep Standby.

---

## Step-by-Step Installation Guide

### Step 1: Free TCP Port `8883` in Mosquitto Broker

This App runs its own Zero-Config TLS MQTT proxy on port `8883` and forwards traffic internally to Mosquitto on port `1883`. Mosquitto must therefore release port `8883`:

1. In Home Assistant, open **Settings → Apps → Mosquitto broker → Configuration → Network**.
2. Clear the **Normal MQTT with SSL (`8883/tcp`)** port field (leave it empty).
3. Click **Save** and restart **Mosquitto broker** if prompted.

*(Home Assistant and all standard local MQTT clients continue using port `1883` unaffected.)*

---

### Step 2: Add One Static IPv4 Route on Your Router

Route the Jackery firmware's hardcoded DNS IP `223.5.5.5/32` to your Home Assistant LAN IP.

**Route parameters (all routers):**
- **Destination Network:** `223.5.5.5`
- **Subnet Mask / Prefix:** `255.255.255.255` (`/32`)
- **Gateway / Next Hop:** `<Your Home Assistant LAN IP>` *(e.g., `192.168.178.50`)*

<details>
<summary><strong>AVM Fritz!Box</strong></summary>

1. Open **Home Network → Network → Network Settings → IPv4 Routes → New IPv4 Route**.
2. Enter:
   - **IPv4 network:** `223.5.5.5`
   - **Subnet mask:** `255.255.255.255`
   - **Gateway:** `<Home Assistant LAN IP>` *(e.g., `192.168.178.50`)*
   - **IPv4 route active:** checked
3. Click **Apply**.

</details>

<details>
<summary><strong>Ubiquiti UniFi</strong></summary>

1. Open **Settings → Routing → Static Routes → Create Entry**.
2. Enter:
   - **Name:** `Jackery Local DNS`
   - **Type:** `Next Hop`
   - **Destination Network:** `223.5.5.5/32`
   - **Next Hop:** `<Home Assistant LAN IP>`
   - **Distance:** `1`
3. Click **Add**.

</details>

<details>
<summary><strong>OpenWrt</strong></summary>

1. Open **Network → Routing → Static IPv4 Routes → Add**.
2. Enter:
   - **Interface:** `lan`
   - **Target:** `223.5.5.5/32`
   - **IPv4-Gateway:** `<Home Assistant LAN IP>`
3. Click **Save & Apply**.

</details>

<details>
<summary><strong>OPNsense / pfSense</strong></summary>

1. Add your Home Assistant LAN IP as a LAN gateway under **System → Gateways → Configuration**.
2. Add a static route under **System → Routes → Configuration**:
   - **Network Address:** `223.5.5.5/32`
   - **Gateway:** `<Home Assistant Gateway>`
3. Apply changes.

</details>

<details>
<summary><strong>Asus / TP-Link / Synology / Other Routers</strong></summary>

Open your router's **LAN → Static Routing** (or **Advanced Routing**) page and add a host route for `223.5.5.5` with mask `255.255.255.255` pointing to your Home Assistant LAN IP as the gateway.

</details>

> [!TIP]
> Ensure your Home Assistant host has a **fixed LAN IP** (DHCP reservation) so the static route always points to the right machine.

---

### Step 3: Install and Configure the Home Assistant App

1. In Home Assistant, go to **Settings → Apps → App Store**.
2. Click the three-dot menu (**⋮**) in the top-right corner and select **Repositories**.
3. Add this repository URL and click **Add**:
   ```text
   https://github.com/overclocker92/jackery-navi-local
   ```
4. Close the dialog, refresh the App Store if needed, and install **Jackery Navi 2000 Local**.
5. Go to the **Info** tab, enable **Start on boot** and **Watchdog**, and click **Start**.
6. Click **Open Web UI** to launch the built-in **Setup Wizard** right inside Home Assistant:
   - Step 1 automatically verifies Mosquitto, Port `8883`, DNS (`223.5.5.5:53`), and your Jackery connection.
   - Step 2 displays your exact router static route with your detected Home Assistant LAN IP and detects when the Jackery connects.
   - Steps 3–5 let you pick your Smart Meter power sensor and optional AC outlet switch directly from live Home Assistant dropdowns, review safety/Cloud Bridge settings, and click **Save & Restart App**.
   *(Alternatively, you can configure every option manually under the App's **Configuration** tab.)*

---

### Step 4: Trigger First Connection & Verify Discovery

1. Existing TCP connections from the Jackery to the cloud remain open until the next reconnect. To connect immediately, briefly reconnect the Jackery's Wi-Fi or turn its AC outlet off for 10 seconds and back on.
2. Open the App's **Log** tab — you should see:
   - The DNS responder intercepting `prodeu-energymanagement-mqtts.hello-tech.com` and replying with your Home Assistant LAN IP.
   - The TLS proxy accepting the device connection, saving the TOFU lock, and forwarding to Mosquitto.
   - The initial full telemetry snapshot and MQTT Discovery registration.
3. Open **Settings → Devices & Services → MQTT → Jackery Navi 2000** — all sensors, diagnostics, and control entities are now available.

---

## Configuration Reference

| Option | Default | Description |
|---|---|---|
| `ha_host_ip` | *(empty = auto)* | LAN IP of Home Assistant returned in DNS responses for the Jackery MQTT broker. |
| `dns_interception_enabled` | `true` | Runs the built-in `223.5.5.5:53` loopback DNS responder. Disable only if using custom router DNAT/DNS rules. |
| `dns_bind_ip` | `223.5.5.5` | Hardcoded DNS IP queried by the Jackery firmware. |
| `dns_upstream` | `1.1.1.1` | Upstream DNS resolver used for Cloud Bridge lookups and non-Jackery forwarded queries. |
| `tls_proxy_enabled` | `true` | Runs the Zero-Config TLS 1.2 MQTT proxy on port `8883` → Mosquitto `1883`. |
| `tls_listen_port` | `8883` | TCP listen port for the TLS proxy. |
| `allowed_device_ip` | *(empty = TOFU only)* | Optional fixed LAN IP of the Jackery Navi 2000 as an extra allowlist on top of the TOFU credential lock. |
| `discovery_prefix` | `homeassistant` | MQTT Discovery topic prefix. |
| `device_name` | `Jackery Navi 2000` | Display name of the device in Home Assistant. |
| `publish_unknown_registers` | `false` | Publishes undocumented raw registers as extra diagnostic entities (for analysis only). |
| `enable_fake_cloud` | `true` | Answers login, time, and report frames locally while Cloud Bridge is off. |
| `enable_controller` | `true` | Enables the built-in control plane, operating modes, and zero-export controller. |
| `allow_over_800w_boost` | `false` | Caps AC output limit at **800 W** by default. Set to `true` to unlock up to **1200 W** (at your own risk). |
| `smart_meter_entity` | *(empty)* | Home Assistant entity ID reporting total grid power in Watts (positive = import, negative = export). |
| `grid_target_w` | `10` | Target grid import buffer in Watts to avoid unintended export. |
| `deadband_w` | `15` | Deadband (`±W`) around `grid_target_w` to avoid constant micro-adjustments. |
| `ac_outlet_switch_entity` | *(empty)* | Optional smart switch/relay entity controlling the Jackery's AC grid connection. |
| `enable_standby_disconnect` | `true` | Disconnects the configured AC switch after 5 min idle (empty battery or Hold mode) and reconnects automatically in Auto mode when `PV > 120 W` or `SOC ≥ Min + 6%`. |
| `deep_standby_night_silence` | `true` | Mutes polling overnight / after idle disconnect when AC is off and `PV = 0` (after one 15 s final snapshot); resumes automatically on PV start or sunrise. |
| `pcs_temp_limit_c` | `75.0` | Inverter/PCS thermal limit (°C). Aborts grid charging and resets `> 800 W` boost to `800 W` if exceeded for > 2 min. |
| `cell_temp_charge_limit_c` | `50.0` | LFP cell max temperature limit (°C) for AC grid charging (> 2 min). |
| `cell_temp_boost_limit_c` | `53.0` | LFP cell max temperature limit (°C) for `> 800 W` AC boost (> 2 min). |
| `cloud_bridge_default` | `false` | Initial state of the Cloud Bridge on startup (`false` = 100% local). Always toggleable live via `switch.cloud_bridge`. |
| `block_cloud_ota` | `true` | Blocks OTA/firmware downlink commands in Cloud Bridge and returns `NXDOMAIN` on `223.5.5.5` DNS for non-MQTT vendor API/update domains. |
| `cloud_broker_host` | `prodeu-energymanagement-mqtts.hello-tech.com` | Regional Jackery Cloud MQTT broker hostname for the optional Cloud Bridge (EU default). |
| `cloud_mqtt_verify_tls` | `false` | Strict TLS verification for the upstream Cloud MQTT broker (`8883`). Default `false` in case the upstream broker serves an expired certificate. REST login (`:8000`) always enforces strict TLS verification. |
| `jackery_email` | *(empty)* | Optional Jackery account email for REST-based Cloud Bridge login (leave empty to reuse auto-discovered device credentials). |
| `jackery_password` | *(empty)* | Optional Jackery account password for REST-based Cloud Bridge login. |
| `log_level` | `INFO` | Application log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Security Model, Permissions & Safety

- **TOFU Device Lock:** On the first valid `MQTT CONNECT`, serial number and password are stored atomically in `/data/discovered_device.json` (`chmod 0600`). Subsequent connections are verified using constant-time comparison (`hmac.compare_digest`). To pair a replacement device, delete `/data/discovered_device.json` and restart the App.
- **Required Container Permissions:**
  - `host_network: true` & `NET_ADMIN`: Assigns `223.5.5.5/32` to the local loopback interface `lo` at startup and cleanly removes it on shutdown (`SIGTERM`).
  - `homeassistant_api: true`: Connects to Home Assistant Core via `SUPERVISOR_SOCKET` (with TCP fallback) for the Setup Wizard's live entity picker and subscribes exclusively to the configured smart meter, optional AC switch, and `sun.sun`.
  - `ingress: true` (Port `8099`): Serves the Setup Wizard strictly through Home Assistant Ingress — direct LAN requests to port `8099` are rejected with HTTP `403 Forbidden` (only loopback and Supervisor Ingress `172.30.32.0/23` are permitted).
- **Cloud Bridge TLS & OTA Protection:** Optional REST authentication (`:8000`) always enforces strict certificate and hostname verification (`CERT_REQUIRED`). With `block_cloud_ota: true` (default), Cloud Bridge drops OTA/firmware downlink commands and the local `223.5.5.5` DNS responder returns `NXDOMAIN` for non-MQTT vendor domains (`*-api.hello-tech.com`, etc.).

> [!TIP]
> **Preventing Unwanted Cloud Firmware Updates (Recommended):**
> For maximum protection against silent or forced manufacturer firmware updates that might restrict local access, block outbound internet (`LAN → WAN`) traffic for your Jackery Navi 2000's IP/MAC in your router firewall (e.g., an OpenWrt/OPNsense/UniFi `LAN → WAN REJECT` rule). Local interception (`223.5.5.5/32 → Home Assistant IP` and port `8883`) stays completely inside your LAN and continues working 100% offline. Also avoid accepting Bluetooth (BLE) firmware updates in the official mobile app unless verified safe.

> [!WARNING]
> **Electrical Safety (`> 800 W` Opt-In):** By default, this App strictly limits AC output to **800 W** (`allow_over_800w_boost: false`). Enabling up to `1200 W` (`allow_over_800w_boost: true`) is entirely at your own risk — always verify your local grid regulations and home circuit wiring/breaker ratings first.

> [!NOTE]
> **Compatibility & Operational Notes:**
> - Developed and tested with EU hardware (`prodeu-energymanagement-mqtts.hello-tech.com`). For other regions, adjust `cloud_broker_host` in the App configuration.
> - A stable 2.4 GHz Wi-Fi signal at the device is recommended so multi-register diagnostic snapshots transfer reliably.
> - Direct zero-export regulation assumes the device is operating in self-consumption/automatic mode without conflicting cloud schedules.
> - Designed for one Jackery Navi 2000 gateway per App instance.

---

## Troubleshooting

- **Device does not connect right away after setup:** Active cloud TCP connections stay open until the next reconnect. Toggle the Jackery's Wi-Fi or power-cycle its AC outlet for 10 seconds.
- **`Address already in use` on port `8883`:** Make sure port `8883/tcp` was cleared in **Mosquitto broker → Configuration → Network** and Mosquitto was restarted.
- **No DNS queries appear in the App log:** Verify your router's static route `223.5.5.5/32` points to your Home Assistant host's actual LAN IP (not a Docker bridge IP like `172.30.x.x`), and check that your router does not block LAN-to-LAN static route redirects (ICMP redirects / client isolation).
- **Reverting to official Cloud-only operation:** Simply disable or delete the `223.5.5.5/32` static route in your router and stop the App. As long as the static route is active while the App is stopped, the device cannot resolve the cloud broker.

---

## Development & Running Tests

```bash
pip install paho-mqtt aiohttp pytest pyyaml
PYTHONPATH=jackery_navi_local pytest -v tests/
```

---

## Disclaimer

This is an independent, unofficial open-source community project and is not affiliated with, endorsed by, or associated with Jackery Inc., Hello-Tech, or Geneverse. All product names and trademarks are the property of their respective owners. Use at your own risk.

## License

MIT License — see [LICENSE](LICENSE).
