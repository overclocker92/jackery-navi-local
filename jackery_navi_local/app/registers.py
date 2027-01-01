"""Jackery Navi 2000 MQTT register catalog, scaling, bitmasks & plausibility guards."""

from __future__ import annotations

import math
from typing import Dict, Optional, Set, Tuple

KNOWN_SENSORS: Dict[str, Dict[str, str]] = {
    # --- PV Power & MPPT Strings ---
    "50490369": {"name": "PV Panel 1 Leistung", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:solar-panel"},
    "50490370": {"name": "PV Panel 2 Leistung", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:solar-panel"},
    "16932865": {"name": "PV Gesamtleistung", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:solar-power"},
    "50488321": {"name": "MPPT-Spannung String 1", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:solar-panel"},
    "50488322": {"name": "MPPT-Spannung String 2", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:solar-panel"},
    "50489345": {"name": "DC-Strom String 1", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "50489346": {"name": "DC-Strom String 2", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "50491393": {"name": "PV Gesamtleistung PCS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:solar-power"},

    # --- AC Power, Current, Grid & Control ---
    "16934913": {"name": "AC Ausgangsleistung Ist", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:power-plug"},
    "16933889": {"name": "EPS Steckdose Leistung", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:power-socket-de"},
    "16936961": {"name": "Hauslast Leistung EMS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:home-import-outline"},
    "16937985": {"name": "DC Ausgang Leistung EMS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "16935937": {"name": "Smart-Plug Leistung EMS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:power-plug"},
    "100769793": {"name": "Smart-Plug Leistung (Direkt)", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:power-plug"},
    "16930817": {"name": "Netzleistung EMS (Grid)", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:transmission-tower"},
    "50394113": {"name": "Netzleistung PCS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:transmission-tower"},
    "50397185": {"name": "AC Wirkleistung L1 PCS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:flash"},
    "50393089": {"name": "PCS Scheinleistung", "unit": "VA", "dev_cls": "apparent_power", "st_cls": "measurement", "icon": "mdi:sine-wave"},
    "50395137": {"name": "PCS Blindleistung", "unit": "var", "dev_cls": "reactive_power", "st_cls": "measurement", "icon": "mdi:wave"},
    "50396161": {"name": "PCS Leistungsfaktor", "dev_cls": "power_factor", "st_cls": "measurement", "icon": "mdi:angle-acute"},
    "50388993": {"name": "AC Ausgangsstrom PCS", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-ac"},
    "50382849": {"name": "Netzspannung PCS", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:sine-wave"},
    "50392065": {"name": "Netzfrequenz", "unit": "Hz", "dev_cls": "frequency", "st_cls": "measurement", "icon": "mdi:sine-wave"},
    "55206913": {"name": "PCS Netzzustand", "st_cls": "measurement", "icon": "mdi:power", "entity_category": "diagnostic"},
    "55220225": {"name": "PCS Betriebszustand", "st_cls": "measurement", "icon": "mdi:state-machine", "entity_category": "diagnostic"},
    "55192577": {"name": "PCS Leistungsbegrenzung Status", "st_cls": "measurement", "icon": "mdi:speedometer-slow", "entity_category": "diagnostic"},
    "55222273": {"name": "PCS Betriebsstunden Gesamt", "unit": "h", "dev_cls": "duration", "st_cls": "total_increasing", "icon": "mdi:clock-outline", "entity_category": "diagnostic"},
    "51011585": {"name": "PCS Isolationswiderstand", "unit": "kΩ", "st_cls": "measurement", "icon": "mdi:omega", "entity_category": "diagnostic"},
    "51099649": {"name": "PCS DC-Bus Spannung", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:lightning-bolt", "entity_category": "diagnostic"},

    # --- Battery & BMS ---
    "16931841": {"name": "Akku Leistung EMS (pos=Entladen)", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:battery-arrow-up-down"},
    "234953729": {"name": "Akku Leistung STACK (pos=Entladen)", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:battery-arrow-up-down"},
    "21548033": {"name": "Akku SOC", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery"},
    "21549057": {"name": "Akku Restenergie EMS", "unit": "kWh", "dev_cls": "energy_storage", "st_cls": "measurement", "icon": "mdi:battery-charging-high"},
    "21550081": {"name": "Akku Nennenergie EMS", "unit": "Wh", "dev_cls": "energy_storage", "st_cls": "measurement", "icon": "mdi:battery-high"},
    "21554177": {"name": "System SOH EMS", "unit": "%", "st_cls": "measurement", "icon": "mdi:battery-heart-variant"},
    "33627137": {"name": "Akku Restenergie BMS", "unit": "Wh", "st_cls": "measurement", "icon": "mdi:battery-charging-high"},
    "33626113": {"name": "Akku Restkapazität BMS", "unit": "Ah", "st_cls": "measurement", "icon": "mdi:battery-medium"},
    "33605633": {"name": "Akku Spannung", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-charging"},
    "33606657": {"name": "Akku Strom", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "33659905": {"name": "Akku Leistung BMS (neg=Entladen)", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:battery-arrow-up-down"},
    "37801985": {"name": "Akku SOC Hochauflösend", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-90"},
    "37803009": {"name": "Akku SOH BMS", "unit": "%", "st_cls": "measurement", "icon": "mdi:battery-heart-variant"},
    "37804033": {"name": "Zellspannung Durchschnitt BMS", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "37805057": {"name": "Zellspannung Max BMS", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "37806081": {"name": "Höchste Zelle Index BMS", "st_cls": "measurement", "icon": "mdi:format-list-numbered", "entity_category": "diagnostic"},
    "37807105": {"name": "Zellspannung Min BMS", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "37808129": {"name": "Niedrigste Zelle Index BMS", "st_cls": "measurement", "icon": "mdi:format-list-numbered", "entity_category": "diagnostic"},
    "37824513": {"name": "Akku Ladezyklen BMS", "unit": "Zyklen", "st_cls": "measurement", "icon": "mdi:recycle"},
    "37829633": {"name": "BMS Isolationswiderstand (+)", "unit": "kΩ", "st_cls": "measurement", "icon": "mdi:omega", "entity_category": "diagnostic"},
    "37830657": {"name": "BMS Isolationswiderstand (-)", "unit": "kΩ", "st_cls": "measurement", "icon": "mdi:omega", "entity_category": "diagnostic"},
    "37832705": {"name": "BMS Hauptrelais", "st_cls": "measurement", "icon": "mdi:electric-switch", "entity_category": "diagnostic"},
    "37834753": {"name": "BMS Lade-MOSFET", "st_cls": "measurement", "icon": "mdi:gate", "entity_category": "diagnostic"},
    "37835777": {"name": "BMS Entlade-MOSFET", "st_cls": "measurement", "icon": "mdi:gate", "entity_category": "diagnostic"},
    "37837825": {"name": "BMS Lüfter Status", "st_cls": "measurement", "icon": "mdi:fan", "entity_category": "diagnostic"},
    "37838849": {"name": "BMS Akku-Heizfolie Aktiv", "st_cls": "measurement", "icon": "mdi:radiator", "entity_category": "diagnostic"},
    "37839873": {"name": "BMS Betriebsstatus", "st_cls": "measurement", "icon": "mdi:battery-sync", "entity_category": "diagnostic"},

    # --- BMS Raw Energy & Capacity Counters ---
    "37848065": {"name": "Akku Ladeenergie BMS Roh", "unit": "Wh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-plus"},
    "37849089": {"name": "Akku Entladeenergie BMS Roh", "unit": "Wh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-minus"},
    "37850113": {"name": "Akku Ladekapazität BMS Roh", "unit": "Ah", "st_cls": "total_increasing", "icon": "mdi:battery-plus-outline"},
    "37851137": {"name": "Akku Entladekapazität BMS Roh", "unit": "Ah", "st_cls": "total_increasing", "icon": "mdi:battery-minus-outline"},

    # --- BMS Temperatures ---
    "33614849": {"name": "BMS Zelltemperatur Max", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer-high"},
    "33616897": {"name": "BMS Zelltemperatur Min", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer-low"},
    "33618945": {"name": "BMS Zelltemperatur Durchschnitt", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer"},
    "33619969": {"name": "BMS Umgebungstemperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer-lines"},
    "33620993": {"name": "BMS Heizfolie Temperatur 1", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:radiator"},
    "33620994": {"name": "BMS Heizfolie Temperatur 2", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:radiator"},
    "33622017": {"name": "BMS MOSFET-Temperatur 1", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:chip"},
    "33622018": {"name": "BMS MOSFET-Temperatur 2", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:chip"},
    "33623041": {"name": "BMS Leistungsport-Temperatur 1", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:power-socket-de"},
    "33623042": {"name": "BMS Leistungsport-Temperatur 2", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:power-socket-de"},
    "33624065": {"name": "BMS Vorladewiderstand-Temperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:resistor"},
    "33625089": {"name": "BMS Balancing-Widerstand-Temperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:scale-balance"},

    # --- STACK (Cell Aggregates, SOH & Derating Limits) ---
    "239131649": {"name": "Akku Restenergie STACK", "unit": "Wh", "st_cls": "measurement", "icon": "mdi:battery-charging-high"},
    "239133697": {"name": "Akku Spannung STACK", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-charging"},
    "239130625": {"name": "Akku Restkapazität STACK", "unit": "Ah", "st_cls": "measurement", "icon": "mdi:battery-medium"},
    "239126529": {"name": "Akku SOC STACK", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-90"},
    "239157249": {"name": "STACK Betriebsstatus", "st_cls": "measurement", "icon": "mdi:battery-sync", "entity_category": "diagnostic"},
    "239134721": {"name": "Zellspannung Max STACK", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "239135745": {"name": "Zellspannung Min STACK", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "239136769": {"name": "Zellspannung Durchschnitt STACK", "unit": "mV", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:battery-outline"},
    "234943489": {"name": "Zelltemperatur Max STACK", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer-high"},
    "234944513": {"name": "Zelltemperatur Min STACK", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer-low"},
    "234946561": {"name": "BMS Max Ladestrom Limit", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "239143937": {"name": "BMS Max Ladeleistung Limit", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:battery-charging"},
    "234948609": {"name": "BMS Max Entladestrom Limit", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "239144961": {"name": "BMS Max Entladeleistung Limit", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:battery-arrow-down"},
    "239127553": {"name": "Akku SOH", "unit": "%", "st_cls": "measurement", "icon": "mdi:battery-heart-variant"},
    "239129601": {"name": "Akku Nennenergie", "unit": "Wh", "st_cls": "measurement", "icon": "mdi:battery-high"},
    "239145985": {"name": "Anzahl Akkupacks", "st_cls": "measurement", "icon": "mdi:layers", "entity_category": "diagnostic"},
    "239139841": {"name": "Ladeschlussspannung 16S", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:flash-triangle"},
    "239141889": {"name": "Entladeschlussspannung 16S", "unit": "V", "dev_cls": "voltage", "st_cls": "measurement", "icon": "mdi:flash-triangle-outline"},
    "234938369": {"name": "Akku Strom STACK (pos=Entladen)", "unit": "A", "dev_cls": "current", "st_cls": "measurement", "icon": "mdi:current-dc"},
    "239151105": {"name": "Akku Entladeenergie Lifetime STACK", "unit": "Wh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-minus"},
    "239152129": {"name": "Akku Ladeenergie Lifetime STACK", "unit": "Wh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-plus"},
    "239153153": {"name": "Akku Entladekapazität Lifetime STACK", "unit": "Ah", "st_cls": "total_increasing", "icon": "mdi:battery-minus-outline"},
    "239154177": {"name": "Akku Ladekapazität Lifetime STACK", "unit": "Ah", "st_cls": "total_increasing", "icon": "mdi:battery-plus-outline"},

    # --- PCS Temperatures & Losses ---
    "16939009": {"name": "Wandlungsverlustleistung", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:heat-wave"},
    "50591745": {"name": "PCS Last-Blindleistung", "unit": "var", "dev_cls": "reactive_power", "st_cls": "measurement", "icon": "mdi:wave"},
    "50894849": {"name": "PCS Kühlkörpertemperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer"},
    "50895873": {"name": "PCS Wechselrichtertemperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer"},
    "50898945": {"name": "PCS Boost-Temperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer"},
    "50899969": {"name": "PCS DC/DC-Wandler Temperatur", "unit": "°C", "dev_cls": "temperature", "st_cls": "measurement", "icon": "mdi:thermometer"},

    # --- Energy Counters (Daily & Lifetime) ---
    "16961537": {"name": "Energie PV Eingang Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:solar-panel-large"},
    "16964609": {"name": "Akku Ladeenergie Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-plus"},
    "16965633": {"name": "Akku Entladeenergie Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-minus"},
    "16966657": {"name": "Energie PV String 1 Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:solar-panel"},
    "16967681": {"name": "Energie PV String 2 Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:solar-panel"},
    "16968705": {"name": "Energie AC Ausgang Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:power-plug-outline"},
    "16962561": {"name": "AC Netzbezug Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:transmission-tower-import"},
    "16963585": {"name": "EPS Ausgangsenergie Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:power-socket-de"},
    "16998401": {"name": "EPS Eingangsenergie Lifetime", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:power-plug-outline"},
    "16951297": {"name": "PV Energie Täglich EMS", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:solar-power", "entity_category": "diagnostic"},
    "16952321": {"name": "Akku Ladeenergie Täglich", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-plus"},
    "16953345": {"name": "Akku Entladeenergie Täglich", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:battery-minus"},
    "16954369": {"name": "AC Netzbezug Täglich", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:transmission-tower-import"},
    "16955393": {"name": "Energie AC Ausgang Täglich", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:power-plug-outline"},
    "16957441": {"name": "EPS Energie Täglich", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:power-socket-de"},
    "50793473": {"name": "Energie PV-DC Gesamt PCS", "unit": "kWh", "dev_cls": "energy", "st_cls": "total_increasing", "icon": "mdi:solar-panel-large"},

    # --- Status, Modes, Bitmasks & Limits ---
    "23135233": {"name": "SOC Maximum", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-arrow-up"},
    "23136257": {"name": "SOC Minimum", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-arrow-down"},
    "23143425": {"name": "Zwangsladung Start-SOC", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-alert"},
    "23144449": {"name": "Zwangsladung Ende-SOC", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-charging-50"},
    "56995841": {"name": "PCS SOC Minimum", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-arrow-down"},
    "56996865": {"name": "PCS SOC Maximum", "unit": "%", "dev_cls": "battery", "st_cls": "measurement", "icon": "mdi:battery-arrow-up"},
    "23231489": {"name": "AC Ausgangslimit EMS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:speedometer"},
    "56694785": {"name": "AC Ausgangslimit PCS", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:gauge"},
    "23286785": {"name": "Netzeinspeise-Überschusslimit", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:transmission-tower-export"},
    "57328641": {"name": "PCS Grid-Code Limit", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:shield-check"},
    "57493505": {"name": "PCS Safety-Code", "icon": "mdi:shield-lock", "entity_category": "diagnostic"},
    "52702209": {"name": "PCS Live Load Setpoint", "unit": "W", "dev_cls": "power", "st_cls": "measurement", "icon": "mdi:target"},
    "23120897": {"name": "AC Steckdose Relais (EPS)", "st_cls": "measurement", "icon": "mdi:power-socket-de"},
    "23134209": {"name": "Rückfluss-Sperre (Anti-Backflow)", "st_cls": "measurement", "icon": "mdi:transmission-tower-off", "entity_category": "diagnostic"},
    "23132161": {"name": "Betriebsmodus Gerät (2=Auto, 3=Netz-Laden)", "st_cls": "measurement", "icon": "mdi:cog"},
    "23133185": {"name": "Standby Modus (1=An, 2=Aus)", "st_cls": "measurement", "icon": "mdi:power-sleep"},
    "23150593": {"name": "Dynamik-Tarif Modus", "st_cls": "measurement", "icon": "mdi:currency-eur", "entity_category": "diagnostic"},
    "23375873": {"name": "System Feature-Flags (Bitmaske)", "st_cls": "measurement", "icon": "mdi:flag-variant", "entity_category": "diagnostic"},
    "21556225": {"name": "Akku Betriebsmodus", "st_cls": "measurement", "icon": "mdi:battery-sync"},
    "21552129": {"name": "EMS Arbeitsstatus", "st_cls": "measurement", "icon": "mdi:swap-horizontal"},
    "21541889": {"name": "Anzahl Smart-Plugs", "st_cls": "measurement", "icon": "mdi:power-plug-outline", "entity_category": "diagnostic"},
    "21542913": {"name": "Anzahl Akkupacks EMS", "st_cls": "measurement", "icon": "mdi:layers-outline", "entity_category": "diagnostic"},
    "21547009": {"name": "CT Smart-Meter Status", "st_cls": "measurement", "icon": "mdi:meter-electric", "entity_category": "diagnostic"},
    "21545985": {"name": "Netzverbindung Status EMS", "st_cls": "measurement", "icon": "mdi:power-plug"},
    "21534721": {"name": "Fehlerstatus Bitmaske (Fault)", "st_cls": "measurement", "icon": "mdi:alert-octagon"},
    "21535745": {"name": "Alarmstatus Bitmaske (Alarm)", "st_cls": "measurement", "icon": "mdi:alarm-light"},

    # --- PCS & BMS Detailed Alarm/Fault Status (Decoded Plain Text) ---
    "55193601": {"name": "PCS Alarm-Status A", "icon": "mdi:alarm-light-outline", "entity_category": "diagnostic"},
    "55193602": {"name": "PCS Alarm-Status B", "icon": "mdi:alarm-light-outline", "entity_category": "diagnostic"},
    "55193603": {"name": "PCS Alarm-Status C", "icon": "mdi:alarm-light-outline", "entity_category": "diagnostic"},
    "55193613": {"name": "PCS Alarm-Status D", "icon": "mdi:alarm-light-outline", "entity_category": "diagnostic"},
    "55194625": {"name": "PCS Fehlerstatus", "icon": "mdi:alert-circle-outline", "entity_category": "diagnostic"},
    "37953537": {"name": "BMS Alarm-Status A", "icon": "mdi:battery-alert-variant-outline", "entity_category": "diagnostic"},
    "37953538": {"name": "BMS Alarm-Status B", "icon": "mdi:battery-alert-variant-outline", "entity_category": "diagnostic"},
    "37953539": {"name": "BMS Alarm-Status C", "icon": "mdi:battery-alert-variant-outline", "entity_category": "diagnostic"},
    "37953540": {"name": "BMS Alarm-Status D", "icon": "mdi:battery-alert-variant-outline", "entity_category": "diagnostic"},
    "29929473": {"name": "Wi-Fi RSSI", "unit": "dBm", "dev_cls": "signal_strength", "st_cls": "measurement", "icon": "mdi:wifi", "entity_category": "diagnostic"},

    # --- Firmware & Hardware Versions (Text) ---
    "25166849": {"name": "EMS Hardware-Version", "icon": "mdi:chip", "entity_category": "diagnostic"},
    "25167873": {"name": "EMS Firmware-Version", "icon": "mdi:information-outline", "entity_category": "diagnostic"},
    "25749505": {"name": "Wi-Fi Modul Firmware", "icon": "mdi:wifi-cog", "entity_category": "diagnostic"},
    "25753601": {"name": "Powerboard Bootloader", "icon": "mdi:memory", "entity_category": "diagnostic"},
    "58722305": {"name": "PCS Firmware-Version", "icon": "mdi:information-outline", "entity_category": "diagnostic"},
    "59592705": {"name": "PCS Safety-Firmware", "icon": "mdi:shield-outline", "entity_category": "diagnostic"},
    "41945089": {"name": "BMS Firmware-Version", "icon": "mdi:information-outline", "entity_category": "diagnostic"},
}

# Registers carrying text/version strings (never float-parsed or rounded)
TEXT_REGISTER_IDS: Set[str] = {
    "25166849", "25167873", "25749505", "25753601", "58722305", "59592705", "41945089",
}

# Lifetime cumulative total_increasing counters protected by monotonicity guard.
# Daily counters (16951297/16952321/16953345/16954369/16955393/16957441) are intentionally excluded
# so midnight resets back to 0 kWh work normally.
LIFETIME_MONOTONIC_IDS: Set[str] = {
    "16961537", "16962561", "16963585", "16964609", "16965633",
    "16966657", "16967681", "16968705", "16998401",
    "50793473", "55222273",
    "37848065", "37849089", "37850113", "37851137",
    "239151105", "239152129", "239153153", "239154177",
}

# System feature-flag bitmask (register 23375873)
ENABLE_CONFIG_BITS: Dict[int, str] = {
    0: "Aerosol",
    1: "SOC-Kalibrierung",
    2: "Auto-Standby (Low-Power)",
    3: "SOH-Kalibrierung",
    4: "PCS-Komm-Diagnose",
    5: "2h Deep-Standby",
    6: "Fehler-Abschaltung",
    7: "EPO",
    8: "48V-Funktion",
    9: "Ethernet-Debug",
    10: "Energiefluss-Nachlieferung",
    11: "Smart-Plug-Priorität",
}

# EMS summary fault (21534721) and alarm (21535745) bitmasks
EMS_FAULT_BITS: Dict[int, str] = {
    27: "CT-Fehler",
    28: "Smart-Plug-Fehler",
    29: "DC-Board-Fehler",
    30: "Batterie-Fehler",
    31: "PCS-Fehler",
}
EMS_ALARM_BITS: Dict[int, str] = {
    27: "CT-Alarm",
    28: "Smart-Plug-Alarm",
    29: "DC-Board-Alarm",
    30: "Batterie-Alarm",
    31: "PCS-Alarm",
}

# PCS alarm bitmasks for registers 55193601..55193613 (A/B/C/D)
PCS_ALARM_A_BITS: Dict[int, str] = {
    0: "Interner Lüfter",
    1: "EEPROM CRC-Fehler 1",
    2: "WR Ausgangsstrom begrenzt",
    3: "Netzspannung Fast-Check",
    4: "Netz-Nulldurchgang fehlt",
    5: "Netz Unterspannung 2",
    6: "Netz Unterspannung 1",
    7: "Netzverlust",
    8: "Off-Grid DC-Anteil zu hoch",
    9: "Netzspannung im Off-Grid-Modus",
    10: "Netz DC-Spannungsanteil hoch",
    11: "EEPROM CRC-Fehler",
    12: "Akku SOC hoch",
    13: "Akku SOC niedrig",
    14: "Akku Leistungsbegrenzung",
    15: "PV1 Leistungsbegrenzung",
    16: "PV2 Leistungsbegrenzung",
    17: "PV1 Unterspannung",
    18: "PV2 Unterspannung",
    21: "Netz Unterfrequenz 2",
    22: "Netz Unterfrequenz 1",
}
PCS_ALARM_B_BITS: Dict[int, str] = {
    0: "Netz Überspannung (Spitze)",
    1: "Netz Überspannung (10-Min >110%)",
    2: "Netz Überspannung 2",
    3: "Netz Überspannung 1",
    4: "Netz Überfrequenz 2",
    5: "Netz Überfrequenz 1",
    8: "Frequenzänderungsrate (ROCOF)",
    9: "Low-Voltage Ride-Through (LVRT)",
    10: "High-Voltage Ride-Through (HVRT)",
    11: "PV1 Überspannung",
    12: "PV1 SW-Überstrom",
    13: "PV1 HW-Überstrom",
    14: "PV2 Überspannung",
    15: "PV2 SW-Überstrom",
    16: "PV2 HW-Überstrom",
    17: "PV1 Übertemperatur",
    18: "PV2 Übertemperatur",
    19: "N-PE Spannung zu hoch",
    20: "L-PE Kurzschluss",
    21: "Mikrowechselrichter-Alarm",
}
PCS_ALARM_C_BITS: Dict[int, str] = {
    1: "Platine Übertemperatur",
    2: "Platine Untertemperatur",
    3: "WR Übertemperatur",
    4: "DAB AC-Seite Übertemperatur",
    5: "WR-Relais klebt",
    6: "WR-Relais schließt nicht",
    7: "EPS-Relais klebt",
    8: "EPS-Relais Fehler",
    9: "EEPROM Gerätefehler",
    10: "Isolationsmessung Fehler",
    12: "WR HW-Überstrom",
    13: "WR SW-Überstrom",
    14: "WR Überlast",
    15: "DC-Einspeisestrom zu hoch",
    16: "EPS Überstrom",
    17: "EPS/WR Spannungsabweichung",
    18: "EPS Kurzschluss",
    19: "Parallel-CAN Fehler",
    20: "Off-Grid Phasen-Sync Fehler",
    21: "DC-Bus SW-Überspannung",
    22: "DC-Bus Unterspannung",
    23: "WR Überspannung",
    24: "EPS Spannungsmessung Fehler",
    25: "WR Spannungsmessung Fehler",
    26: "EPS Strommessung Fehler",
    27: "WR Strommessung Fehler",
    28: "Hilfsversorgung Überspannung",
    29: "Hilfsversorgung Unterspannung",
    30: "DC-Netzschütz Signal-Fehler",
    31: "AC-Spannung an inaktivem EPS",
}
PCS_ALARM_D_BITS: Dict[int, str] = {
    0: "PV1 Induktor HW-Stromfehler",
    1: "PV2 Induktor HW-Stromfehler",
    2: "Platine Übertemperatur 2",
    3: "Platine Untertemperatur 1",
    4: "DC-Seite BMS-Komm Fehler",
    5: "PV Isolationsfehler 1",
    6: "Kühlkörper Übertemperatur",
    7: "DAB DC-Seite Übertemperatur",
    8: "DC-Bus SW-Überspannung 1",
    9: "DC-Bus HW-Überspannung",
    10: "DAB Entladen BUS-Unterspannung",
    11: "DC-Bus Vorladung Fehler",
    12: "DAB SW-Überstrom",
    13: "DAB HV-Seite SW-Überstrom",
    14: "DAB DC-Komponente Fehler",
    15: "Hilfsversorgung Überspannung",
    16: "Hilfsversorgung Unterspannung",
    17: "BMS Batterie-Alarm",
    18: "PV1 Induktor Überstrom",
    19: "PV2 Induktor Überstrom",
    20: "Nullpunkt-Drift Fehler",
    21: "DAB HW-Stromfehler",
    22: "PV1 Verpolung",
    23: "PV2 Verpolung",
    24: "BMS Spannung inkonsistent",
    25: "BMS Strom inkonsistent",
    26: "Entlade-Überstrom SOP",
    27: "Akku-Verbindung im Heizmodus",
    28: "Akku getrennt (Produktionsmodus)",
    29: "Off-Grid Überlast",
    30: "Entladespannung niedrig",
    31: "Ladespannung niedrig",
}

# PCS error codes (register 55194625)
PCS_ERROR_CODES: Dict[int, str] = {
    0: "OK",
    3: "Relais-Prüfung fehlgeschlagen",
    4: "DC-Einspeiseanteil zu hoch",
    5: "Selbsttest fehlgeschlagen",
    6: "DC-Bus Überspannung",
    7: "Interne Referenzspannung fehlerhaft",
    8: "AC-Stromsensor defekt",
    12: "Ausgangsstrom HW-Überstrom",
    32: "Frequenzänderungsrate (ROCOF) fehlerhaft",
    33: "AC-Netzfrequenz außerhalb Bereich",
    34: "AC-Netzspannung außerhalb Bereich",
    35: "Netzverlust",
    37: "PV-Überspannung",
    38: "Isolationsmessung fehlgeschlagen",
    40: "Wechselrichter Übertemperatur",
    41: "CPU-Abweichung: AC-Spannung",
    42: "CPU-Abweichung: AC-Frequenz",
    43: "CPU-Abweichung: Erdstrom",
    44: "CPU-Abweichung: DC-Einspeisung",
    45: "CPU-Abweichung: AC-Spannung/Frequenz",
    46: "DC-Bus Spannung hoch",
    47: "Haupt-/Sub-CPU Konsistenzfehler",
    48: "10-Min-Netzspannung Überspannung",
    65: "Erdungs-/Schutzleiterfehler (PE/L-N prüfen)",
    66: "PV1 verpolt",
    67: "PV2 verpolt",
    68: "PV3 verpolt",
    73: "Parallel-CAN Kommunikationsfehler",
    75: "PV4 verpolt",
}

# BMS alarm bitmasks for registers 37953537..37953540 (A/B/C/D)
BMS_ALARM_A_BITS: Dict[int, str] = {
    0: "Zell-Überspannung (Stufe 1)",
    1: "Zell-Unterspannung (Stufe 1)",
    2: "Gesamt-Überspannung (Stufe 1)",
    3: "Gesamt-Unterspannung (Stufe 1)",
    4: "Zell-Spannungsdrift groß (Stufe 1)",
    5: "Entladetemperatur hoch (Stufe 1)",
    6: "Entladetemperatur niedrig (Stufe 1)",
    7: "Ladetemperatur hoch (Stufe 1)",
    8: "Ladetemperatur niedrig (Stufe 1)",
    9: "Zell-Temperaturdrift groß (Stufe 1)",
    10: "Umgebungstemperatur hoch (Stufe 1)",
    11: "Umgebungstemperatur niedrig (Stufe 1)",
    12: "MOSFET-Temperatur hoch (Stufe 1)",
    13: "Lade-Überstrom (Stufe 1)",
    14: "Entlade-Überstrom (Stufe 1)",
    15: "SOH zu niedrig",
    16: "SOC zu niedrig",
    17: "Ladezyklen-Warnung",
    18: "Nutzungsdauer-Warnung",
    19: "Balancing-Temperatur anomal",
    20: "Lade-Überleistung (Stufe 1)",
    21: "Entlade-Überleistung (Stufe 1)",
    22: "Gesamtkapazität-Warnung",
    23: "Schnelllade-Board Überstrom (Stufe 1)",
    24: "MCU Pack-Spannungsmessung anomal",
    25: "MCU Strommessung anomal",
    26: "Sockel-/Basis-Fehler",
    27: "Akku-Temperaturanstieg anomal",
    28: "Power-Port NTC offen/Kurzschluss",
    29: "Heizfolie NTC offen/Kurzschluss",
    30: "Balancing NTC offen/Kurzschluss",
    31: "Heizfolie MOS offen / Sicherung defekt",
}
BMS_ALARM_B_BITS: Dict[int, str] = {
    0: "Zell-Überspannung (Stufe 2)",
    1: "Zell-Unterspannung (Stufe 2)",
    2: "Gesamt-Überspannung (Stufe 2)",
    3: "Gesamt-Unterspannung (Stufe 2)",
    4: "Zell-Spannungsdrift groß (Stufe 2)",
    5: "Entladetemperatur hoch (Stufe 2)",
    6: "Entladetemperatur niedrig (Stufe 2)",
    7: "Ladetemperatur hoch (Stufe 2)",
    8: "Ladetemperatur niedrig (Stufe 2)",
    9: "Zell-Temperaturdrift groß (Stufe 2)",
    10: "Umgebungstemperatur hoch (Stufe 2)",
    11: "Umgebungstemperatur niedrig (Stufe 2)",
    12: "MOSFET-Temperatur hoch (Stufe 2)",
    13: "Lade-Überstrom (Stufe 2)",
    14: "Entlade-Überstrom (Stufe 2)",
    15: "Lade HW-Überstromschutz",
    16: "Entlade HW-Überstromschutz",
    20: "Lade-Überleistung (Stufe 2)",
    21: "Entlade-Überleistung (Stufe 2)",
    23: "Schnelllade-Board Überstrom (Stufe 2)",
    24: "Power-Port Übertemperatur (Stufe 2)",
    27: "Zell-Spannungsdrift kritisch (Stufe 2)",
}
BMS_ALARM_C_BITS: Dict[int, str] = {
    0: "Kurzschluss",
    1: "Vorlade-Timeout",
    2: "Heizfolien-Kreis Fehler",
    3: "Innenspannungsmessung Fehler",
    4: "PCS-Kommunikation Timeout",
    5: "Parallel-Modul Adressierung fehlgeschlagen",
    6: "BMS-Intern-Komm Timeout",
    7: "Verpolungsschutz Eingang",
    8: "Serien-Modul Adressierung fehlgeschlagen",
    9: "IVU-Kommunikation fehlgeschlagen",
    10: "HV-Box Last-Kurzschluss (Sicherung)",
    11: "HV-Box Entlade-Überstrom Trennschalter",
    12: "P+/P- Übertemperatur-Schutz",
    13: "Relais-Treiber Fehler",
    14: "Trennschalter-Treiber Fehler",
    15: "HV-Box Entlade-Überstrom Trennschalter 2",
    16: "HV-Box Last-Kurzschluss 2",
    17: "EEPROM/Flash Kommunikation anomal",
    18: "Display-Kommunikation Fehler",
    19: "Display-Hardware Fehler",
    20: "Schnelllade-Board Hardware-Fehler",
    21: "Schnelllade-Board Kommunikation Fehler",
    22: "AFE-Chip Kommunikation Fehler",
    23: "Parallel-Hauptkreis unterbrochen",
    24: "Vorlade-Kurzschluss",
    25: "12V-Messung Fehler",
    26: "3.3V-Versorgung Fehler",
    27: "Parallel-Modul Kommunikation anomal",
    28: "All-in-One Parallel-Komm anomal",
    29: "Vorlade-MOS Kurzschluss / Widerstand heiß",
    30: "Ladegerät-Überspannung",
    31: "MOSFET Fehler (Kurzschluss/Treiber)",
}
BMS_ALARM_D_BITS: Dict[int, str] = {
    0: "Zell-Überspannung Lockout",
    1: "Zell-Unterspannung Lockout",
    2: "Zell-Übertemperatur Lockout",
    4: "Überstrom Lockout",
    6: "Lade-MOSFET Fehler",
    7: "Entlade-MOSFET Fehler",
    8: "Vorentlade-MOSFET Fehler",
    9: "Zellspannungsmessung Leitung offen",
    10: "Zelltemperatur-Sensor Leitung offen",
    11: "Umgebungstemperatur-Sensor offen",
    12: "MOSFET-Temperatursensor offen",
    13: "Balancing-Temperatursensor offen",
    14: "Akku-SOH dauerhaft defekt",
    15: "MOSFET Fehler",
    16: "Display-Hardware Fehler 2",
    17: "Schnelllade-Board Hardware-Fehler 2",
    18: "Sicherung defekt (HV-Box)",
    19: "Sicherung defekt (Modul)",
    20: "Relais klebt",
    21: "Wassersensor ausgelöst",
    22: "Isolationsfehler-Schutz",
    23: "Trennschalter öffnet nicht",
    24: "Aerosol-Auslösung erkannt",
    27: "Vorentlade-MOSFET überhitzt",
}

# Routine telemetry & operating-state IDs pushed via alarm_report (logged at DEBUG instead of INFO)
ROUTINE_ALARM_REPORT_IDS: Set[str] = {
    "37801985", "37856257", "239126529", "239159297",
    "21556225", "21552129", "21545985", "23133185",
    "239157249", "37839873",
}

# Sequential multi-point 16S cell registers
CELL_VOLT_BASE_ID = 37840897   # Individual cell voltage (mV), +0..+15
CELL_BAL_BASE_ID = 37842945    # Individual cell balancing flag, +0..+15
CELL_TEMP_BASE_ID = 33647617   # Cell temperature probes (°C), +0..+15
CELL_COUNT_MAX = 16

# Hardware 15-day daily battery energy history (Wh; index 0 = today, ..., 14 = 14 days ago)
HIST_15D_DAYS = 15
HIST_15D_CHARGE_BASE_ID = 37852161
HIST_15D_DISCHARGE_BASE_ID = 37853185
STACK_HIST_15D_CHARGE_BASE_ID = 239149057
STACK_HIST_15D_DISCHARGE_BASE_ID = 239150081

# Live instantaneous values are NOT retained so HA restarts never display stale Watt/Amp values.
LIVE_NO_RETAIN_DEV_CLS: Set[str] = {"power", "current", "frequency", "apparent_power", "reactive_power"}
LIVE_NO_RETAIN_IDS: Set[str] = {"50488321", "50488322", "100767745", "50382849"}
RETAIN_OVERRIDE_IDS: Set[str] = {
    "234946561", "239143937",
    "234948609", "239144961",
    "23231489", "56694785",
    "23286785", "57328641",
    "23143425", "23144449",
    "23134209", "23375873",
    "21550081", "37824513",
    "55222273",
}

SCALE_DIV_10_TWO_DECIMALS: Set[str] = {"21548033", "33605633", "23135233", "23136257", "33606657"}
SCALE_DIV_1000: Set[str] = {"33626113", "239130625", "21549057"}
SCALE_DIV_10: Set[str] = {
    "33614849", "33616897", "33618945", "33619969", "33620993", "33620994",
    "33622017", "33622018", "33623041", "33623042", "33624065", "33625089",
    "239133697", "37801985", "37803009", "21554177",
    "239126529", "234938369",
    "234943489", "234944513", "234946561", "234948609",
    "239127553", "239139841", "239141889",
    "239153153", "239154177", "37850113", "37851137",
    "23143425", "23144449", "56995841", "56996865",
}

# Standard polling register lists sent in periodic data_get requests
POLL_PCS_METERS = ["50490369", "50490370", "56694785", "50894849", "50895873", "50382849", "55220225"]
POLL_BMS_METERS = ["37839873", "37801985", "33627137", "33606657", "33659905"]
POLL_EMS_METERS = [
    "16932865", "16933889", "23120897", "16937985", "21541889", "16935937",
    "21547009", "16930817", "16936961", "21548033", "21549057", "21556225",
    "21552129", "21545985", "16934913", "23132161", "23133185", "21535745",
    "21534721", "23286785", "23231489", "16939009", "23135233", "23136257",
    "16952321", "16953345", "16954369", "16955393",
]

# Full snapshot register lists sent once right after gateway login & on manual diagnostics refresh
POLL_FULL_PCS_METERS = [
    *POLL_PCS_METERS,
    "50392065", "50488321", "50488322", "50489345", "50489346", "50591745",
    "50898945", "50899969", "50793473", "50394113", "50393089", "50395137",
    "50396161", "50397185", "50388993", "51011585", "51099649",
    "55192577", "55193601", "55193602", "55193603", "55193613", "55194625", "55206913", "55222273",
    "56995841", "56996865", "57328641", "57493505",
    "52702209", "50491393", "58722305", "59592705",
]
POLL_FULL_BMS_METERS = [
    *POLL_BMS_METERS,
    "33605633", "37803009", "37804033", "37805057", "37806081", "37807105", "37808129",
    "37824513", "37829633", "37830657",
    "37832705", "37834753", "37835777", "37837825", "37838849",
    "37848065", "37849089", "37850113", "37851137", "33626113",
    "33614849", "33616897", "33618945", "33619969", "33620993", "33620994",
    "33622017", "33622018", "33623041", "33623042", "33624065", "33625089",
    "37953537", "37953538", "37953539", "37953540", "41945089",
]
POLL_FULL_EMS_METERS = [
    *POLL_EMS_METERS,
    "16931841", "29929473",
    "16951297", "16957441",
    "16961537", "16962561", "16963585", "16964609", "16965633", "16966657", "16967681", "16968705", "16998401",
    "21542913", "21550081", "21554177",
    "23134209", "23143425", "23144449", "23150593", "23375873",
    "25166849", "25167873", "25749505", "25753601",
]

# Targeted PCS & BMS alarm detail registers (polled automatically when EMS alarm/fault changes)
POLL_ALARM_PCS_METERS = ["55193601", "55193602", "55193603", "55193613", "55194625"]
POLL_ALARM_BMS_METERS = ["37953537", "37953538", "37953539", "37953540"]

# Dedicated lightweight frame for 16S individual cell voltages, balancing, cell temps & BMS avg/ambient
POLL_DIAG_BMS_CELL_METERS = (
    [str(CELL_VOLT_BASE_ID + i) for i in range(CELL_COUNT_MAX)]
    + [str(CELL_BAL_BASE_ID + i) for i in range(CELL_COUNT_MAX)]
    + [str(CELL_TEMP_BASE_ID + i) for i in range(8)]
    + ["37804033", "33619969"]
)

# Explicit 15-register frames for hardware 15-day battery energy history (no wildcard data_get)
POLL_HIST_15D_CHARGE_METERS = [str(HIST_15D_CHARGE_BASE_ID + i) for i in range(HIST_15D_DAYS)]
POLL_HIST_15D_DISCHARGE_METERS = [str(HIST_15D_DISCHARGE_BASE_ID + i) for i in range(HIST_15D_DAYS)]

# Sensors disabled by default on fresh MQTT Discovery (unused hardware / exact cross-module duplicates)
DISABLED_BY_DEFAULT_IDS: Set[str] = {
    "16951297", "16935937", "16937985", "16936961", "50397185", "100769793",
    "37850113", "37851137", "37803009", "21554177", "21550081", "21542913",
    "50793473", "56995841", "56996865",
    "239151105", "239152129", "239130625", "239131649", "239133697",
    "239126529", "234944513", "234953729", "234938369", "16931841",
}


def get_module_prefix(dev_sn: str) -> str:
    sn_lower = dev_sn.lower()
    if "bms" in sn_lower:
        return "BMS"
    if "ems" in sn_lower:
        return "EMS"
    if "pcs" in sn_lower:
        return "PCS"
    if "stack" in sn_lower:
        return "STACK"
    return "SYS"


def should_retain(sensor_id: str) -> bool:
    if sensor_id in RETAIN_OVERRIDE_IDS:
        return True
    if sensor_id in LIVE_NO_RETAIN_IDS:
        return False
    meta = KNOWN_SENSORS.get(sensor_id)
    if meta and meta.get("dev_cls") in LIVE_NO_RETAIN_DEV_CLS:
        return False
    return True


def is_invalid_sentinel(sensor_id: str, num: float) -> bool:
    """Reject non-finite telemetry and known firmware sentinel/overflow values."""
    if not math.isfinite(num):
        return True
    if sensor_id == "50898945" and abs(num + 3276.8) < 0.5:
        return True
    meta = KNOWN_SENSORS.get(sensor_id)
    if meta and meta.get("dev_cls") == "temperature":
        if num < -60.0 or num > 150.0:
            return True
    return False


def decode_bitmask(raw_int: int, bit_map: Dict[int, str]) -> Dict[str, bool]:
    """Decode an unsigned integer bitmask into a human-readable dict of boolean flags."""
    uval = int(raw_int) & 0xFFFFFFFF
    return {label: bool(uval & (1 << bit)) for bit, label in bit_map.items()}


def decode_active_bits(raw_int: int, bit_map: Dict[int, str], prefix: str = "") -> list[str]:
    """Return human-readable descriptions for every set bit in a 32-bit mask (including unknown bits)."""
    uval = int(raw_int) & 0xFFFFFFFF
    if uval == 0:
        return []
    active: list[str] = []
    for bit in range(32):
        if uval & (1 << bit):
            label = bit_map.get(bit)
            tag = f"{prefix}{bit}" if prefix else f"Bit{bit}"
            active.append(f"{tag}: {label}" if label else tag)
    return active


def decode_pcs_error_code(raw_int: int) -> str:
    """Decode PCS error enum register 55194625 into German plain text."""
    code = int(raw_int)
    if code == 0:
        return "OK"
    label = PCS_ERROR_CODES.get(code)
    return f"{label} ({code})" if label else f"Unbekannter PCS-Fehler ({code})"


def decode_alarm_register_text(sensor_id: str, raw_int: int) -> Optional[str]:
    """Decode PCS/BMS alarm bitmasks and PCS error enum into a HA-safe <=250 char plain-text state."""
    if sensor_id == "55194625":
        return decode_pcs_error_code(raw_int)
    bit_tables = {
        "55193601": (PCS_ALARM_A_BITS, "A"),
        "55193602": (PCS_ALARM_B_BITS, "B"),
        "55193603": (PCS_ALARM_C_BITS, "C"),
        "55193613": (PCS_ALARM_D_BITS, "D"),
        "37953537": (BMS_ALARM_A_BITS, "BMS-A"),
        "37953538": (BMS_ALARM_B_BITS, "BMS-B"),
        "37953539": (BMS_ALARM_C_BITS, "BMS-C"),
        "37953540": (BMS_ALARM_D_BITS, "BMS-D"),
    }
    spec = bit_tables.get(sensor_id)
    if not spec:
        return None
    bits = decode_active_bits(raw_int, spec[0], spec[1])
    if not bits:
        return "OK"
    text = ", ".join(bits)
    return text if len(text) <= 250 else text[:247] + "..."


def scale_register_value(sensor_id: str, raw_val: str) -> Tuple[str, Optional[float]]:
    """Scale raw register value into human units; returns (str_val, float_val_or_None)."""
    raw_str = str(raw_val).strip()
    if sensor_id in TEXT_REGISTER_IDS:
        return raw_str, None

    try:
        num = float(raw_str)
    except (ValueError, TypeError):
        return raw_str, None

    if not math.isfinite(num):
        return raw_str, None

    if sensor_id in SCALE_DIV_10_TWO_DECIMALS:
        scaled = round(num / 10.0, 2)
        return str(scaled), scaled
    if sensor_id in SCALE_DIV_1000:
        scaled = round(num / 1000.0, 3)
        return str(scaled), scaled
    if sensor_id in SCALE_DIV_10:
        scaled = round(num / 10.0, 1)
        return str(scaled), scaled

    # PCS grid frequency (50392065) floats at its ~20.08 Hz PLL lower rail when AC is disconnected.
    if sensor_id == "50392065" and num < 40.0:
        return "0.0", 0.0

    # Normalize noisy 6-decimal firmware float strings while keeping pure integer strings untouched.
    if "." in raw_str:
        meta = KNOWN_SENSORS.get(sensor_id) or {}
        unit = meta.get("unit", "")
        dev_cls = meta.get("dev_cls", "")
        if unit == "kWh":
            dec = 3
        elif unit in ("A", "Hz") or dev_cls == "power_factor":
            dec = 2
        elif unit in ("W", "VA", "var", "V", "°C", "Ah", "%", "kΩ"):
            dec = 1
        else:
            dec = 2
        rounded = round(num, dec)
        if rounded == 0.0:
            rounded = 0.0  # avoid "-0.0"
        return str(rounded), rounded

    return raw_str, num


def decode_csq_signed(raw_val: object) -> str:
    """Fix uint32 overflow on negative Wi-Fi RSSI (csq) values."""
    try:
        iv = int(str(raw_val))
        if iv > 2147483647:
            return str(iv - 4294967296)
        return str(iv)
    except (ValueError, TypeError):
        return str(raw_val)
