# Jackery Navi 2000 Local — Home Assistant App

[![CI](https://github.com/overclocker92/jackery-navi-local/actions/workflows/ci.yml/badge.svg)](https://github.com/overclocker92/jackery-navi-local/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**100 % lokale Steuerung, Nulleinspeisung & Telemetrie für den Jackery Navi 2000 in Home Assistant** — **ohne Cloud-Zwang, ohne OpenWrt/AdGuard/Pi-hole, ohne SSH und ohne manuelles Auslesen von Geräte-Passwörtern**.

Funktioniert mit jedem Router, der eine einzelne statische IPv4-Route unterstützt (z. B. AVM Fritz!Box, UniFi, Asus, TP-Link, Synology, Speedport Pro, OpenWrt, OPNsense).

---

## Funktionsprinzip

Der Jackery Navi 2000 nutzt für seine Cloud-MQTT-Verbindung zwei Eigenschaften, die eine minimalinvasive lokale Integration ermöglichen:

1. Die Firmware löst den MQTT-Broker (`*-energymanagement-mqtts.hello-tech.com`) per UDP/53 über `223.5.5.5` auf.
2. Beim Aufbau der anschließenden `MQTTS`-Verbindung auf Port `8883` übermittelt das Gerät seine Seriennummer (`GW_SN`) und sein Geräte-Passwort im initialen `MQTT CONNECT`-Paket.

Mit **genau einer statischen Host-Route** im Router (`223.5.5.5/32 → <HA-IP>`) landen diese Anfragen direkt bei dieser Home Assistant App:

```mermaid
flowchart LR
    J["Jackery Navi 2000<br/>(WLAN)"] -->|"1. UDP/53 an 223.5.5.5<br/>(*mqtt*.hello-tech.com)"| R["Router<br/>Statische Route:<br/>223.5.5.5/32 → HA-IP"]
    R -->|"Weiterleitung ins LAN"| DNS["HA-App: Mini-DNS<br/>(223.5.5.5:53 auf lo)<br/>Antwort: HA-IP"]
    J -->|"2. MQTTS Port 8883<br/>(direkt im LAN)"| PROXY["HA-App: TLS-Proxy<br/>Auto-Cert & Credential-Rewrite"]
    PROXY -->|"MQTT Port 1883"| MOSQ["HA Mosquitto Broker"]
    MOSQ <-->|"Discovery, Regler,<br/>Fake-Cloud, Polling"| ENGINE["HA-App: Control Engine"]
    ENGINE -.->|"Optional per Schalter<br/>(DNS direkt über 1.1.1.1)"| CLOUD["Jackery Cloud (8883)"]
```

---

## Features

- **Zero-Config TLS-MQTT-Proxy (Port `8883`) mit TOFU-Gerätesperre:**
  Generiert beim ersten Start automatisch ein eigenes RSA-2048-Zertifikat, koppelt sich beim ersten gültigen `CONNECT` per *Trust-On-First-Use* (TOFU) atomar an genau eine Seriennummer samt Geräte-Passwort (`/data/discovered_device.json`, `chmod 0600`), blockiert danach fremde LAN-Clients (optional zusätzlich per `allowed_device_ip`) und leitet nahtlos an den lokalen Mosquitto-Broker (`1883`) weiter.
- **Umfangreiche MQTT Discovery (140+ Sensoren & 16S-Zelldiagnose):**
  - PV-Strings (Leistung, Spannung, Strom, Lebensdauer-Energie), AC-Ausgang, EPS-Leistung & -Energie, Schein-/Blindleistung (`VA`/`var`), Leistungsfaktor, Netzspannung & -frequenz.
  - BMS- & STACK-Daten: SOC (Standard & hochauflösend), SOH, Ladezyklen, Spannung, Strom, Restkapazität, **16S-Einzelzellspannungen, Balancing-Status & Zelltemperaturen** (`sensor.*zell_balance_ubersicht`), getrennte BMS- & PCS-Temperaturpunkte, Relais/MOSFETs/Lüfter/Heizfolie, Isolationswiderstände und Firmware-Versionen.
  - Klartext-Dekodierung aller PCS-/BMS-Alarm-Bitmasken und PCS-Fehlercodes (`sensor.*hardware_diagnose_flags` + Einzelsensoren).
  - Float-Normalisierung, Publish-Deduplizierung, Sentinel-/NaN-Filterung und Monotonie-Guard für Lifetime-Energiezähler (bei intaktem Mitternachts-Reset der Tageszähler).
- **Eingebaute Steuerung & Nulleinspeisung:**
  - **Betriebsmodi:** `Automatik (Nulleinspeisung)`, `Netz-Ladung bis Ziel-SOC` (inkl. Ziel-Aktion & automatischer Wiederherstellung eines zuvor reduzierten `SOC Max`), `Akku halten (Nur PV)`, `Manuelle Ausgabe (Festwert)`.
  - **Nulleinspeisungs-Regler (PCS Direkt):** Totzeit-Schutz (`6,0 s`), vorzeichengesicherte In-Flight-Kompensation (`7,0 s`), Notbremse bei starken Lastabwürfen, BMS-Entlade-Hysterese, VDE-Softstart-fähiges Anti-Windup, Flanken-Debounce, ±15 W Totband sowie Stale-Telemetry-Schutz.
  - **AC-Ausgangslimit (`600–800 W`, optional bis `1200 W` per Opt-in `allow_over_800w_boost`)** inkl. Temperaturschutz für Wechselrichter und LFP-Zellen.
  - **Erweiterte Gerätesteuerung mit verifizierten Writes & Retries:** EPS-Steckdose, SOC Min/Max, Remote-Reboot, Gerät Standby, Auto-Standby (Low-Power), 2h Deep-Standby, Rückfluss-Sperre (Anti-Backflow), Netzeinspeise-Überschusslimit und Zwangsladung Start-/Ende-SOC.
- **Adaptives Polling & echter Deep Standby:**
  - `2 s` im aktiven Betrieb (`60 s` für 16S-Zelldiagnose), `5 Min.` im Leerlauf (`15 Min.` für Zelldiagnose).
  - Mit optionaler schaltbarer AC-Steckdose: automatischer Standby-Schutz (trennt nach 5 Min. Leerlauf bei leerem Akku oder im Modus `Akku halten`, spart 15–25 W AC-Standby), finaler Status-Snapshot nach 15 s, vollständige Deep-Standby-Funkstille bei `PV = 0` / nachts und automatisches Zuschalten bei PV-Start oder ausreichendem SOC.
- **Live schaltbare Cloud-Bridge (`switch.cloud_bridge`):**
  Standardmäßig **AUS** (100 % lokal per integriertem Fake-Cloud-Handshake). Bei Bedarf (z. B. Firmware-Updates oder Hersteller-App unterwegs) per Schalter in Home Assistant zuschaltbar — komplett loop-frei durch direkte Upstream-DNS-Auflösung (`1.1.1.1`).

---

## Schnellstart (3 Schritte)

### Schritt 1: Port `8883` im HA Mosquitto Broker freimachen
1. In Home Assistant öffnen: **Einstellungen → Apps → Mosquitto broker → Konfiguration → Netzwerk**
2. Das Feld **„Normal MQTT with SSL (8883/tcp)“** **leeren** und speichern (Home Assistant nutzt intern Port `1883`).

### Schritt 2: 1 statische IPv4-Route im Router anlegen
Beispiel **AVM Fritz!Box**:
1. **Heimnetz → Netzwerk → Netzwerkeinstellungen → IPv4-Routen → Neue IPv4-Route**
2. Eintragen:
   - **IPv4-Netzwerk:** `223.5.5.5`
   - **Subnetzmaske:** `255.255.255.255`
   - **Gateway:** `<LAN-IP deines Home Assistant>` *(z. B. `192.168.178.50`)*
   - **IPv4-Route aktiv:** ✅
3. Übernehmen.

*(Bei UniFi, Asus, Synology, Speedport Pro, OpenWrt oder OPNsense analog eine statische Host-Route `223.5.5.5/32 via <HA-IP>` anlegen.)*

### Schritt 3: Home Assistant App installieren
1. In Home Assistant: **Einstellungen → Apps → App Store → (⋮ oben rechts) → Repositories**
2. Diese Repository-URL hinzufügen:
   ```text
   https://github.com/overclocker92/jackery-navi-local
   ```
3. **Jackery Navi 2000 Local** installieren, optional unter **Konfiguration** deinen Smart-Meter-Sensor (für Nulleinspeisung) und eine schaltbare AC-Steckdose eintragen und die App starten.
4. Spätestens beim nächsten Reconnect (oder kurzen WLAN-/Steckdosen-Neustart des Geräts) erscheinen alle Sensoren & Steuerungs-Entitäten automatisch unter **Einstellungen → Geräte & Dienste → MQTT → Jackery Navi 2000**.

---

## Sicherheitsmodell, Berechtigungen & Hinweise

- **TOFU-Gerätesperre im TLS-Proxy:** Beim ersten gültigen `CONNECT` werden Seriennummer und Geräte-Passwort atomar in `/data/discovered_device.json` (`chmod 0600`) gespeichert und bei allen späteren Verbindungen per `hmac.compare_digest` verifiziert. Optional lässt sich über `allowed_device_ip` zusätzlich eine feste LAN-IP erzwingen.
- **Benötigte Container-Berechtigungen:**
  - `host_network: true` & `NET_ADMIN`: Bindet `223.5.5.5/32` lokal auf das Loopback-Interface `lo` und entfernt die Adresse beim App-Stopp (`SIGTERM`) wieder sauber.
  - `homeassistant_api: true`: Kommuniziert über `SUPERVISOR_SOCKET` (Unix-Socket, TCP-Fallback) mit Home Assistant Core und abonniert per `subscribe_entities` ausschließlich den konfigurierten Smart-Meter, die optionale AC-Steckdose und `sun.sun`.
- **Cloud-Bridge TLS:** Der optionale REST-Login (`:8000`) verifiziert die TLS-Zertifikatskette und den Hostnamen immer strikt (`CERT_REQUIRED`). Für den Cloud-MQTT-Broker (`:8883`) ist `cloud_mqtt_verify_tls` standardmäßig `false`, falls der Hersteller-Broker ein abgelaufenes Server-Zertifikat ausliefert.

> [!WARNING]
> **Elektrische Sicherheit (`> 800 W` Opt-in):** Standardmäßig begrenzt die App das AC-Ausgangslimit strikt auf **800 W** (`allow_over_800w_boost: false`). Das Freischalten von bis zu `1200 W` (`allow_over_800w_boost: true`) erfolgt auf eigene Verantwortung — beachte die lokal geltenden Vorschriften (z. B. VDE-/Netzbetreiber-Grenzen für Steckersolargeräte) sowie die Absicherung deiner Hausleitung.

> [!NOTE]
> **Kompatibilitätshinweise:**
> - Entwickelt und getestet für EU-Geräte (`prodeu-energymanagement-mqtts.hello-tech.com`). Für andere Regionen kann `cloud_broker_host` in der App-Konfiguration angepasst werden.
> - Ein stabiles 2,4-GHz-WLAN-Signal am Gerät wird empfohlen, um lange Antworten bei Diagnose-Snapshots ohne Paketverluste zu übertragen.
> - Die direkte Nulleinspeisungs-Regelung setzt voraus, dass das Gerät im Eigenverbrauchs-/Automatik-Modus arbeitet und kein konkurrierender Zeitplan aktiv ist.
> - Aktuell auf ein einzelnes Jackery-Navi-2000-Gateway pro App-Instanz ausgelegt.

---

## Entwicklung & Tests

```bash
pip install paho-mqtt aiohttp pytest pyyaml
PYTHONPATH=jackery_navi_local pytest -v tests/
```

---

## Haftungsausschluss

Dieses Projekt ist ein unabhängiges, inoffizielles Open-Source-Community-Projekt und steht in keiner Verbindung zu Jackery Inc., Hello-Tech oder Geneverse. Alle genannten Markennamen und Produktbezeichnungen sind Eigentum ihrer jeweiligen Inhaber. Die Nutzung erfolgt auf eigene Gefahr.

## Lizenz

MIT License — siehe [LICENSE](LICENSE).
