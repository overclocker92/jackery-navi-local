# Jackery Navi 2000 Local — Dokumentation

100 % lokale Steuerung, Nulleinspeisung und Telemetrie für den **Jackery Navi 2000** in Home Assistant — ohne Cloud-Abhängigkeit, ohne manuelle Zertifikats- oder Passwort-Extraktion und ohne Spezial-Router.

## Voraussetzungen

1. **Mosquitto broker** App installiert und gestartet (`1883/tcp` aktiv).
2. **Port `8883` in Mosquitto freimachen:** Unter *Mosquitto broker → Konfiguration → Netzwerk* das Feld `8883/tcp` leeren, damit diese App Port `8883` übernehmen kann.
3. **1 statische IPv4-Route im Router** (z. B. Fritz!Box *Heimnetz → Netzwerk → Netzwerkeinstellungen → IPv4-Routen*):
   - **Zielnetz:** `223.5.5.5`
   - **Subnetzmaske:** `255.255.255.255`
   - **Gateway:** `<LAN-IP von Home Assistant>` *(z. B. `192.168.178.50`)*

*(Falls bereits eine eigene Router-DNAT-Umleitung für Port `8883` direkt auf Mosquitto genutzt wird, lassen sich `dns_interception_enabled` und `tls_proxy_enabled` in der Konfiguration deaktivieren.)*

---

## Wichtige Konfigurationsoptionen

| Option | Standard | Beschreibung |
|---|---|---|
| `ha_host_ip` | *(leer = Auto)* | LAN-IP von Home Assistant (wird als DNS-Antwort an den Jackery gesendet). |
| `dns_interception_enabled` | `true` | Startet den eingebauten `223.5.5.5:53` Mini-DNS auf dem Loopback-Interface. |
| `tls_proxy_enabled` | `true` | Zero-Config TLS-1.2-Proxy auf Port `8883` → Mosquitto `1883` mit TOFU-Gerätesperre. |
| `allowed_device_ip` | *(leer = TOFU)* | Optionale feste LAN-IP des Jackery (z. B. `192.168.178.60`) als zusätzliche IP-Sperre am TLS-Proxy. |
| `allow_over_800w_boost` | `false` | Standardmäßig ist das AC-Ausgangslimit auf **800 W** begrenzt. Erst mit `true` werden bis zu `1200 W` freigeschaltet (auf eigene Verantwortung / VDE beachten). |
| `smart_meter_entity` | *(leer)* | HA-Sensor der aktuellen Netzleistung in Watt (positiv = Bezug, negativ = Einspeisung) für die eingebaute Nulleinspeisung. |
| `ac_outlet_switch_entity` | *(leer)* | Optionale schaltbare Steckdose vor dem Jackery für Standby-Schutz (spart 15–25 W) & Deep-Standby-Funkstille. |
| `cloud_bridge_default` | `false` | `false` = 100 % lokal. Jederzeit live über `switch.cloud_bridge` in HA umschaltbar. |
| `cloud_broker_host` | `prodeu-...` | Regionaler MQTT-Broker-Hostname für die optionale Cloud-Bridge (EU-Standard). |
| `cloud_mqtt_verify_tls` | `false` | Standardmäßig `false`, da der Hersteller-MQTT-Broker (`8883`) teils ein abgelaufenes Zertifikat ausliefert. Der REST-Login (`8000`) prüft TLS immer strikt. |

---

## Steuerungs- & Diagnose-Entitäten

- **Betriebsmodi & Leistung:** Steuerungsmodus (`Automatik (Nulleinspeisung)`, `Netz-Ladung bis Ziel-SOC`, `Akku halten (Nur PV)`, `Manuelle Ausgabe (Festwert)`), Nach-Lade-Modus, AC-Ausgangslimit (`600–800/1200 W`), Manuelle Ausgabe, SOC Min/Max, Ziel-SOC für Netz-Ladung.
- **Gerätefunktionen:** EPS Notstromsteckdose, Gerät Neu starten, Gerät Standby, Auto-Standby (Low-Power), 2h Deep-Standby Abschaltung, Rückfluss-Sperre (Anti-Backflow), Netzeinspeise-Überschusslimit, Zwangsladung Start-/Ende-SOC.
- **Zell- & Hardware-Diagnose:**
  - `sensor.*zell_balance_ubersicht`: Zellspannungs-Delta (mV) inkl. Einzelspannungen (`voltages_mv`), Balancing-Flags (`balancing`) und Zelltemperaturen (`temps_c`) als JSON-Attribute.
  - `sensor.*hardware_diagnose_flags`: Gesamtstatus (`OK` / `Alarm` / `Fehler`) + dekodierte EMS-/PCS-/BMS-Alarm- und Fehlerdetails, Feature-Flags, Ladezyklen, Relais/MOSFETs, Isolationswiderstände und Firmware-Versionen.
  - `button.*diagnose_zellen_abfragen`: sofortiger Voll- und 16S-Zell-Abruf.
- **Cloud-Bridge:** `switch.*cloud_bridge`, `binary_sensor.*cloud_verbunden`, `sensor.*cloud_bridge_status`.

---

## Sicherheit & Betriebshinweise

- **TOFU-Gerätesperre:** Der TLS-Proxy speichert Seriennummer und Geräte-Passwort des ersten gültigen Jackery Navi 2000 in `/data/discovered_device.json` (`0600`) und blockiert danach fremde Clients im LAN. Bei einem Hardware-Tausch die Datei `/data/discovered_device.json` löschen und die App neu starten.
- **Stopp / Deinstallation der App:** Solange die statische Router-Route `223.5.5.5/32 → HA-IP` aktiv ist, kann das Gerät bei gestoppter App keine Verbindung zur Hersteller-Cloud aufbauen. Zum vollständigen Rückbau einfach die Route im Router deaktivieren.

---

## Fehlerbehebung

- **Gerät verbindet sich nach Einrichtung nicht sofort:** Bestehende TCP-Verbindungen bleiben bis zum nächsten Reconnect aktiv. Kurz das WLAN des Geräts trennen oder die AC-Steckdose für 10 Sekunden aus- und wieder einschalten.
- **Port `8883` belegt (`Address already in use`):** In der Mosquitto-App unter *Konfiguration → Netzwerk* prüfen, ob Port `8883` wirklich geleert wurde.
- **Keine DNS-Anfragen im Log sichtbar:** Prüfen, ob die statische Route `223.5.5.5/32` auf die exakte LAN-IP von Home Assistant zeigt (nicht auf eine interne Docker-IP wie `172.30.x.x`).
