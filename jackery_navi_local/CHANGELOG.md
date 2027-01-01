# Changelog

## 1.0.3

- **Native hardware 15-day battery history (`battery_15d_history`):** Replaced the temporary `v1.0.2` local BMS counter tracker (`battery_history.py`) with the genuine Jackery Navi 2000 15-day hardware history registers (`37852161..37852175` charge / `37853185..37853199` discharge, plus STACK fallback `239149057..239149071` / `239150081..239150095`), aggregated into `Akku 15-Tage-Statistik` without emitting 60 individual sensors.
- **Explicit paced history polling (no wildcards):** Added `build_history_poll_payloads()` emitting two compact 15-register `data_get` frames (`bms1`), polled delayed after login (`+10s`), on HA Core reconnect, on manual `refresh_diag`, and every 30 minutes outside `night_silent`.

## 1.0.2

- **Restored `battery_15d_history` (`Akku 15-Tage-Statistik`) sensor:** Re-added the rolling 15-day daily charge/discharge energy statistics sensor (`jackery_local_<gw_sn>_battery_15d_history`), computed locally from the monotonic BMS hardware Wh registers (`37848065` charge / `37849089` discharge) with decrease & glitch-jump guards, midnight rollover publishing, and atomic persistence in `/data/battery_15d_history.json`.

## 1.0.1

- **Standby-Schutz / AC Outlet Disconnect:** Tolerate up to `+2%` SOC above `soc_min` (`STANDBY_SOC_TOLERANCE_PCT = 2.0`) when PV < 5 W and AC output ≤ 10 W for 5 minutes. Prevents a deadband trap after LFP resting-voltage rebound (e.g. `10% → 11%`) or Home Assistant restarts where the inverter stayed idle at `0 W` while the AC outlet remained powered on. Reconnect threshold remains `soc_min + 6%` (4% hysteresis band).

## 1.0.0

- Initial public release of **Jackery Navi 2000 Local** Home Assistant App:
  - Built-in **Home Assistant Ingress Setup Wizard** ("Open Web UI", EN/DE) with live Mosquitto/DNS/TLS/device preflight checks, dynamic router static-route guide, live HA entity picker, TOFU lock reset, and direct Supervisor configuration save & restart
  - Built-in `223.5.5.5:53` loopback DNS responder for single-static-route local interception on standard routers
  - Zero-Config TLS 1.2 MQTT 3.1.1 credential-rewriting proxy (`8883` → Mosquitto `1883`) with automatic device discovery and TOFU device lock
  - Complete Home Assistant MQTT Discovery catalog (140+ EMS, PCS, BMS & STACK sensors, scaling, float deduplication, monotonicity & sentinel guards, plain-text PCS/BMS alarm & error decoding)
  - 16S individual cell voltage, balancing & temperature diagnostics (`cell_overview`, `hw_diagnostics`, manual refresh button)
  - Local Fake-Cloud handshake + live-toggleable, loop-free Cloud Bridge (`switch.cloud_bridge`) with built-in OTA firmware update blocker (`block_cloud_ota`) and non-MQTT vendor DNS blocking
  - Built-in Control Plane & Zero-Export Controller (PCS direct setpoint, operating modes, target-SOC grid charge, 600–800 W AC limit with opt-in 1200 W boost, verified config writes with retries, thermal guards, EPS/Standby/Anti-Backflow/Feed-Limit/Force-Charge controls)
  - Adaptive polling (`fast` / `slow` / `night_silent`) and optional AC outlet standby disconnect for Deep Standby
  - Native Home Assistant Supervisor Unix-socket (`SUPERVISOR_SOCKET`) REST & WebSocket transport with TCP fallback
  - Automated multi-arch (`amd64` / `aarch64`) prebuilt container images published to `ghcr.io`
