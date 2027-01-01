"""Comprehensive unit tests for Jackery Navi 2000 Local core components."""

from __future__ import annotations

import json
import os
import struct
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "jackery_navi_local"))

from app.cloud_bridge import (
    API_BASE,
    CloudBridge,
    build_cloud_subscription_topics,
    build_default_login_frame,
    derive_api_base,
    is_ota_cloud_command,
    refresh_handshake_payload,
)
from app.config import AppConfig
from app.controller import (
    BIT_AUTO_STANDBY,
    BIT_DEEP_STANDBY_2H,
    CELL_POLL_SLOW_INTERVAL_S,
    CONFIG_WRITE_RETRY_INTERVAL_S,
    DEVICE_ONLINE_TIMEOUT_S,
    ControllerState,
    DeviceTelemetry,
    JackeryController,
    compute_zero_export_setpoint,
    determine_poll_mode,
)
from app.discovery import AVAILABILITY_TOPIC, DiscoveryManager
from app.dns_responder import (
    LoopbackDNSResponder,
    build_a_record_response,
    build_nodata_response,
    build_nxdomain_response,
    is_jackery_mqtt_domain,
    is_other_vendor_domain,
    parse_dns_question,
)
from app.fake_cloud import FakeCloudHandshake, build_diagnostics_poll_payload
from app.ha_client import HomeAssistantClient, extract_subscribe_entities_updates
from app.setup_wizard import (
    OPTION_KEYS,
    SetupWizardServer,
    config_to_options_dict,
    filter_ha_entities,
    is_allowed_ingress_peer,
    validate_and_merge_options,
)
from app.registers import (
    ENABLE_CONFIG_BITS,
    EMS_ALARM_BITS,
    EMS_FAULT_BITS,
    KNOWN_SENSORS,
    LIFETIME_MONOTONIC_IDS,
    PCS_ALARM_A_BITS,
    PCS_ALARM_B_BITS,
    decode_active_bits,
    decode_bitmask,
    decode_csq_signed,
    is_invalid_sentinel,
    scale_register_value,
    should_retain,
)
from app.tls_mqtt_proxy import (
    TlsMqttProxy,
    decode_remaining_length,
    encode_remaining_length,
    parse_mqtt_connect,
    parse_mqtt_subscribe_topics,
    rewrite_mqtt_connect_credentials,
    validate_jackery_connect,
)

DEMO_SN = "JN2000DEMO00001"
DEMO_HA_IP = "192.0.2.10"
DEMO_DEV_IP = "192.0.2.50"


def _make_dns_query(domain: str, qtype: int = 1, txid: bytes = b"\x12\x34") -> bytes:
    header = txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in domain.split(".")) + b"\x00"
    return header + qname + struct.pack("!HH", qtype, 1)


def _make_mqtt_connect(
    client_id: str,
    username: str = "",
    password: str = "",
    will_topic: str = "",
    will_msg: bytes = b"",
    keepalive: int = 60,
) -> bytes:
    flags = 0x02  # Clean Session
    body = bytearray()
    body += struct.pack("!H", 4) + b"MQTT"
    body.append(4)  # MQTT 3.1.1

    if will_topic:
        flags |= 0x04 | 0x08  # Will Flag + QoS 1
    if username:
        flags |= 0x80
        if password:
            flags |= 0x40

    body.append(flags)
    body += struct.pack("!H", keepalive)

    def _s(b: bytes) -> bytes:
        return struct.pack("!H", len(b)) + b

    body += _s(client_id.encode("utf-8"))
    if will_topic:
        body += _s(will_topic.encode("utf-8"))
        body += _s(will_msg)
    if username:
        body += _s(username.encode("utf-8"))
        if password:
            body += _s(password.encode("utf-8"))

    return b"\x10" + encode_remaining_length(len(body)) + bytes(body)


# ---------------------------------------------------------------------------
# DNS Responder tests
# ---------------------------------------------------------------------------
def test_dns_parse_and_a_response():
    import socket

    q = _make_dns_query("prodeu-energymanagement-mqtts.hello-tech.com", qtype=1, txid=b"\xab\xcd")
    assert len(q) == 62
    parsed = parse_dns_question(q)
    assert parsed is not None
    qname, qtype, qclass, qend = parsed
    assert qname == "prodeu-energymanagement-mqtts.hello-tech.com"
    assert qtype == 1
    assert qclass == 1
    assert qend == 62
    assert is_jackery_mqtt_domain(qname) is True
    assert is_jackery_mqtt_domain("produs-energymanagement-mqtts.hello-tech.com") is True
    assert is_jackery_mqtt_domain("prodeu-energymanagement-api.hello-tech.com") is False
    assert is_jackery_mqtt_domain("example.com") is False

    resp = build_a_record_response(q, qend, DEMO_HA_IP, ttl=60)
    assert resp[:2] == b"\xab\xcd"
    assert resp[2:4] == b"\x81\x80"
    assert resp[-4:] == socket.inet_aton(DEMO_HA_IP)

    nodata = build_nodata_response(q, qend)
    assert struct.unpack("!H", nodata[6:8])[0] == 0

    nx = build_nxdomain_response(q, qend)
    assert nx[:2] == b"\xab\xcd"
    assert nx[2:4] == b"\x81\x83"
    assert is_other_vendor_domain("prodeu-energymanagement-api.hello-tech.com") is True
    assert is_other_vendor_domain("ota.jackery.com") is True
    assert is_other_vendor_domain("prodeu-energymanagement-mqtts.hello-tech.com") is False
    assert is_other_vendor_domain("pool.ntp.org") is False


def test_cloud_bridge_ota_command_detector():
    # Normal commands must NOT be blocked
    assert is_ota_cloud_command('{"cmd":"login","info":{"file_url":"https://prodeu-energymanagement-api.hello-tech.com:8000/upload","result":"0"}}')[0] is False
    assert is_ota_cloud_command('{"cmd":"data_get","gw_sn":"JN2000DEMO00001","info":{}}')[0] is False
    assert is_ota_cloud_command('{"cmd":"data_set","info":{"dev_list":[{"dev_sn":"pcs_x","meter_list":[["52702209","300"]]}]}}')[0] is False

    # OTA / firmware update downlinks MUST be blocked
    assert is_ota_cloud_command('{"cmd":"ota_upgrade","info":{"url":"https://cdn.example/fw.bin"}}')[0] is True
    assert is_ota_cloud_command('{"cmd":"firmware_upgrade","info":{"version":"2.0.0"}}')[0] is True
    assert is_ota_cloud_command('{"cmd":"dev_update","info":{"download_url":"https://cdn.example/app.bin","md5":"abc"}}')[0] is True
    assert is_ota_cloud_command('{"cmd":"custom","info":{"ota_url":"https://cdn.example/v2"}}')[0] is True


def test_dns_validation_rejects_invalid_ip():
    r = LoopbackDNSResponder("223.5.5.5", 53, DEMO_HA_IP, "1.1.1.1")
    assert r.bind_ip == "223.5.5.5"

    for bad in ("223.5.5.5; rm -rf /", "not-an-ip", "999.1.1.1", ""):
        try:
            LoopbackDNSResponder(bad, 53, DEMO_HA_IP, "1.1.1.1")
            raise AssertionError(f"Expected ValueError for bind_ip={bad!r}")
        except ValueError:
            pass


# ---------------------------------------------------------------------------
# MQTT 3.1.1 CONNECT parser, credential rewriter & TOFU lock tests
# ---------------------------------------------------------------------------
def test_mqtt_varint_roundtrip():
    for val in (0, 1, 127, 128, 255, 16383, 16384, 65535):
        enc = encode_remaining_length(val)
        dec, next_idx = decode_remaining_length(b"\x10" + enc, 1)
        assert dec == val
        assert next_idx == 1 + len(enc)


def test_mqtt_connect_rewrite_with_will_and_auth():
    pkt = _make_mqtt_connect(
        client_id=DEMO_SN,
        username=DEMO_SN,
        password="secret_gateway_pw_1234567890abcdef",
        will_topic=f"v1/iot_gw/gw_lwt/5VeFHt5hvJS/{DEMO_SN}",
        will_msg=b'{"cmd":"offline"}',
        keepalive=60,
    )
    assert len(pkt) > 127

    rebuilt, orig = rewrite_mqtt_connect_credentials(pkt, "ha_mqtt_user", "ha_mqtt_pass")
    assert orig.client_id == DEMO_SN
    assert orig.username == DEMO_SN
    assert orig.password == b"secret_gateway_pw_1234567890abcdef"
    assert orig.will_topic == f"v1/iot_gw/gw_lwt/5VeFHt5hvJS/{DEMO_SN}"

    parsed_new = parse_mqtt_connect(rebuilt)
    assert parsed_new.client_id == DEMO_SN
    assert parsed_new.username == "ha_mqtt_user"
    assert parsed_new.password == b"ha_mqtt_pass"
    assert parsed_new.will_topic == f"v1/iot_gw/gw_lwt/5VeFHt5hvJS/{DEMO_SN}"
    assert parsed_new.will_message == b'{"cmd":"offline"}'
    assert parsed_new.keepalive == 60

    anon_pkt, _ = rewrite_mqtt_connect_credentials(pkt, "", "")
    parsed_anon = parse_mqtt_connect(anon_pkt)
    assert parsed_anon.username is None
    assert parsed_anon.password is None
    assert parsed_anon.will_topic == f"v1/iot_gw/gw_lwt/5VeFHt5hvJS/{DEMO_SN}"


def test_tls_proxy_tofu_validation_and_persistence(tmp_path):
    valid_pkt = _make_mqtt_connect(DEMO_SN, DEMO_SN, "secret_pw_123456")
    valid_info = parse_mqtt_connect(valid_pkt)

    ok, _ = validate_jackery_connect(valid_info)
    assert ok is True

    bad_sn = parse_mqtt_connect(_make_mqtt_connect("bad client!@#", "bad", "secret_pw_123456"))
    assert validate_jackery_connect(bad_sn)[0] is False
    short_pw = parse_mqtt_connect(_make_mqtt_connect(DEMO_SN, DEMO_SN, "1234"))
    assert validate_jackery_connect(short_pw)[0] is False

    assert validate_jackery_connect(valid_info, DEMO_SN, "secret_pw_123456")[0] is True
    other_sn = parse_mqtt_connect(_make_mqtt_connect("JN2000DEMO99999", "JN2000DEMO99999", "secret_pw_123456"))
    assert validate_jackery_connect(other_sn, DEMO_SN, "secret_pw_123456")[0] is False
    wrong_pw = parse_mqtt_connect(_make_mqtt_connect(DEMO_SN, DEMO_SN, "wrong_pw_999999"))
    assert validate_jackery_connect(wrong_pw, DEMO_SN, "secret_pw_123456")[0] is False

    proxy1 = TlsMqttProxy(8883, "127.0.0.1", 1883, "", "", str(tmp_path))
    proxy1._persist_discovered_device(DEMO_SN, "secret_pw_123456", peer_ip=DEMO_DEV_IP)
    proxy2 = TlsMqttProxy(8883, "127.0.0.1", 1883, "", "", str(tmp_path))
    assert proxy2._locked_sn == DEMO_SN
    assert proxy2._locked_pw == "secret_pw_123456"


def test_tls_proxy_parse_mqtt_subscribe_topics():
    def _s(text: str) -> bytes:
        b = text.encode("utf-8")
        return struct.pack("!H", len(b)) + b

    body = (
        struct.pack("!H", 42)
        + _s(f"v1/iot_gw/cloud/device/{DEMO_SN}")
        + b"\x01"
        + _s(f"v1/iot_gw/cloud/+/{DEMO_SN}")
        + b"\x00"
    )
    pkt = b"\x82" + encode_remaining_length(len(body)) + body
    topics = parse_mqtt_subscribe_topics(b"\xc0\x00" + pkt)
    assert topics == [
        f"v1/iot_gw/cloud/device/{DEMO_SN}",
        f"v1/iot_gw/cloud/+/{DEMO_SN}",
    ]
    assert parse_mqtt_subscribe_topics(pkt[:5]) == []


# ---------------------------------------------------------------------------
# Register catalog, scaling, retain & decoding tests
# ---------------------------------------------------------------------------
def test_register_scaling_and_retain():
    assert scale_register_value("21548033", "745")[1] == 74.5
    assert scale_register_value("234943489", "365")[1] == 36.5
    assert scale_register_value("33626113", "15250")[1] == 15.25
    assert scale_register_value("239153153", "61175")[1] == 6117.5
    assert scale_register_value("239154177", "64171")[1] == 6417.1
    assert scale_register_value("37850113", "64239") == ("6423.9", 6423.9)
    assert scale_register_value("37851137", "61268") == ("6126.8", 6126.8)
    assert scale_register_value("23120897", "1") == ("1", 1.0)
    assert scale_register_value("23231489", "1200") == ("1200", 1200.0)
    assert scale_register_value("25167873", "1.02.03") == ("1.02.03", None)
    assert scale_register_value("59592705", "V0.0.3") == ("V0.0.3", None)
    assert scale_register_value("50394113", "NaN")[1] is None
    assert scale_register_value("50394113", "1e309")[1] is None
    assert decode_csq_signed(4294967236) == "-60"

    # Noisy 6-decimal floats rounded cleanly; pure integer strings stay untouched
    assert scale_register_value("16939009", "36.113022") == ("36.1", 36.1)
    assert scale_register_value("16939009", "36.114799") == ("36.1", 36.1)
    assert scale_register_value("16961537", "1122.000000") == ("1122.0", 1122.0)
    assert scale_register_value("16952321", "0.102000") == ("0.102", 0.102)
    assert scale_register_value("50396161", "-0.990000") == ("-0.99", -0.99)
    assert scale_register_value("16932865", "-0.000001") == ("0.0", 0.0)

    # Floating ~20.08 Hz PLL noise when AC is off clamps to 0.0; valid ~50 Hz passes through
    assert scale_register_value("50392065", "20.089999") == ("0.0", 0.0)
    assert scale_register_value("50392065", "49.981234") == ("49.98", 49.98)

    assert should_retain("16934913") is False
    assert should_retain("50382849") is False
    assert should_retain("50393089") is False
    assert should_retain("23231489") is True
    assert should_retain("21548033") is True
    assert should_retain("23375873") is True
    assert should_retain("37824513") is True


def test_register_metadata_sentinels_and_bitmasks():
    assert API_BASE == "https://prodeu-energymanagement-api.hello-tech.com:8000/geneverse-iot-gateway"
    assert derive_api_base("prodeu-energymanagement-mqtts.hello-tech.com") == API_BASE
    assert derive_api_base("produs-energymanagement-mqtts.hello-tech.com") == (
        "https://produs-energymanagement-api.hello-tech.com:8000/geneverse-iot-gateway"
    )

    assert KNOWN_SENSORS["16966657"]["name"] == "Energie PV String 1 Lifetime"
    assert KNOWN_SENSORS["16967681"]["name"] == "Energie PV String 2 Lifetime"
    assert KNOWN_SENSORS["33626113"]["unit"] == "Ah"
    assert KNOWN_SENSORS["239153153"]["unit"] == "Ah"
    assert KNOWN_SENSORS["239154177"]["unit"] == "Ah"
    assert KNOWN_SENSORS["50393089"]["unit"] == "VA"
    assert KNOWN_SENSORS["50395137"]["unit"] == "var"
    assert KNOWN_SENSORS["21534721"]["name"].startswith("Fehlerstatus")
    assert KNOWN_SENSORS["21535745"]["name"].startswith("Alarmstatus")
    assert KNOWN_SENSORS["16951297"]["entity_category"] == "diagnostic"

    # Daily counters must NOT be inside LIFETIME_MONOTONIC_IDS so midnight reset works
    for daily_id in ("16951297", "16952321", "16953345", "16954369", "16955393", "16957441"):
        assert daily_id not in LIFETIME_MONOTONIC_IDS
    assert "16964609" in LIFETIME_MONOTONIC_IDS
    assert "16998401" in LIFETIME_MONOTONIC_IDS

    # Sentinel filtering & bitmasks
    assert is_invalid_sentinel("50898945", -3276.8) is True
    assert is_invalid_sentinel("50894849", 25.0) is False
    assert is_invalid_sentinel("50894849", -99.0) is True
    assert is_invalid_sentinel("50394113", float("nan")) is True

    fault_flags = decode_bitmask(1 << 30, EMS_FAULT_BITS)
    assert fault_flags["Batterie-Fehler"] is True
    assert fault_flags["PCS-Fehler"] is False
    alarm_flags = decode_bitmask(1 << 31, EMS_ALARM_BITS)
    assert alarm_flags["PCS-Alarm"] is True
    cfg_flags = decode_bitmask((1 << 2) | (1 << 5), ENABLE_CONFIG_BITS)
    assert cfg_flags["Auto-Standby (Low-Power)"] is True
    assert cfg_flags["2h Deep-Standby"] is True
    assert cfg_flags["EPO"] is False

    decoded_a = decode_active_bits((1 << 13) | (1 << 25), PCS_ALARM_A_BITS, "A")
    assert "A13: Akku SOC niedrig" in decoded_a
    assert "A25" in decoded_a
    assert decode_active_bits(1 << 19, PCS_ALARM_B_BITS, "B") == ["B19: N-PE Spannung zu hoch"]

    frames = build_diagnostics_poll_payload(DEMO_SN)
    assert len(frames) == 2
    assert "37840897" in frames[1] and "37842945" in frames[1]
    assert "37804033" in frames[1] and "33619969" in frames[1]


# ---------------------------------------------------------------------------
# Zero-Export Controller & Adaptive Polling tests
# ---------------------------------------------------------------------------
def test_zero_export_deadband_deadtime_and_emergency_brake():
    assert compute_zero_export_setpoint(20.0, 100.0, 100, 800.0, 10.0) is None
    assert compute_zero_export_setpoint(410.0, 100.0, 100, 800.0, 6.0) == 400
    assert compute_zero_export_setpoint(200.0, 100.0, 250, 800.0, 4.0) is None

    sp = compute_zero_export_setpoint(-600.0, 700.0, 800, 800.0, 3.5)
    assert sp is not None and 190 <= sp <= 205
    assert compute_zero_export_setpoint(1800.0, 800.0, 800, 1200.0, 6.0) == 1200


def test_zero_export_hardware_saturation_anti_windup():
    assert compute_zero_export_setpoint(400.0, 17.0, 380, 800.0, 3.5) is None
    assert compute_zero_export_setpoint(400.0, 17.0, 380, 800.0, 6.0) is None
    assert compute_zero_export_setpoint(400.0, 17.0, 380, 800.0, 10.5) == 77
    assert compute_zero_export_setpoint(400.0, 17.0, 77, 800.0, 15.0) is None
    brake_sp = compute_zero_export_setpoint(-500.0, 600.0, 750, 800.0, 3.5)
    assert brake_sp is not None and brake_sp < 300


def test_zero_export_softstart_anti_windup_and_load_drop():
    assert compute_zero_export_setpoint(680.0, 76.0, 567, 800.0, 12.0, ac_ist_rising=True) is None
    step_down = compute_zero_export_setpoint(200.0, 150.0, 567, 800.0, 12.0, ac_ist_rising=True)
    assert step_down is not None and 280 <= step_down <= 305
    assert compute_zero_export_setpoint(680.0, 0.0, 567, 800.0, 10.5, ac_ist_rising=False) == 60


def test_zero_export_heavy_drop_gain_and_inflight_window():
    sp = compute_zero_export_setpoint(-803.0, 1199.0, 1200, 1200.0, 20.0)
    assert sp == 427
    assert compute_zero_export_setpoint(35.0, 270.0, 300, 800.0, 6.2) is None
    assert compute_zero_export_setpoint(-10.0, 240.0, 200, 800.0, 6.2) is None


def test_adaptive_polling_modes():
    tel = DeviceTelemetry(soc=10.0, pv_w=0.0, ac_ist_w=0.0, bms_current_a=-0.13)
    st = ControllerState(ac_outlet_on=False, sun_below_horizon=True)

    assert determine_poll_mode(tel, st) == "night_silent"
    st.setpoint_w = 200
    assert determine_poll_mode(tel, st) == "night_silent"

    st.setpoint_w = 0
    st.sun_below_horizon = False
    assert determine_poll_mode(tel, st) == "slow"

    tel.pv_w = 35.0
    assert determine_poll_mode(tel, st) == "fast"

    tel.pv_w = 0.0
    st.sun_below_horizon = True
    st.ac_outlet_on = True
    st.setpoint_w = 150
    assert determine_poll_mode(tel, st) == "fast"

    st.ac_outlet_on = False
    st.setpoint_w = 0
    st.mode = "Netz-Ladung bis Ziel-SOC"
    assert determine_poll_mode(tel, st) == "fast"


# ---------------------------------------------------------------------------
# Fake-Cloud Handshake & Cloud Bridge tests
# ---------------------------------------------------------------------------
def test_fake_cloud_yields_when_cloud_connected():
    sent = []
    cloud_on = [False]
    fc = FakeCloudHandshake(lambda t, p: sent.append((t, p)), lambda: cloud_on[0])

    handled = fc.handle_gateway_message(
        f"v1/iot_gw/gw/5VeFHt5hvJS/{DEMO_SN}",
        {"cmd": "login", "gw_sn": DEMO_SN, "token": "999"},
    )
    assert handled is True
    assert len(sent) == 2
    assert sent[0][0] == f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}"

    sent.clear()
    cloud_on[0] = True
    handled2 = fc.handle_gateway_message(
        f"v1/iot_gw/gw/5VeFHt5hvJS/{DEMO_SN}",
        {"cmd": "login", "gw_sn": DEMO_SN, "token": "1000"},
    )
    assert handled2 is False
    assert len(sent) == 0


def test_cloud_bridge_acl_topics_handshake_replay_and_standby_guard(tmp_path):
    subs = build_cloud_subscription_topics(
        DEMO_SN,
        observed=["#", "v1/iot_gw/cloud/#", f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}"],
    )
    assert f"v1/iot_gw/cloud/+/{DEMO_SN}" in subs
    assert f"v1/iot_gw/cloud/device/{DEMO_SN}" in subs
    assert f"v1/iot_gw/cloud/data/{DEMO_SN}" in subs
    assert f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}" in subs
    assert "#" not in subs
    assert "v1/iot_gw/cloud/#" not in subs

    local_msgs = []
    online_flag = [True]
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    cb = CloudBridge(cfg, lambda t, p, r: local_msgs.append((t, p, r)), is_device_online_fn=lambda: online_flag[0])

    cb.remember_uplink(f"v1/iot_gw/gw_lwt/{DEMO_SN}", f'{{"gw_sn":"{DEMO_SN}","info":"online"}}'.encode())
    cb.remember_uplink(
        f"v1/iot_gw/gw/device/{DEMO_SN}",
        f'{{"cmd":"login","gw_sn":"{DEMO_SN}","token":"7","timestamp":"1000","info":{{"gw_type":"0","timezone":"UTC+00:00","gw_name":"ebms_{DEMO_SN}"}}}}'.encode(),
    )
    cb.remember_uplink(
        f"v1/iot_gw/gw/device/{DEMO_SN}",
        f'{{"cmd":"device_report","gw_sn":"{DEMO_SN}","token":"8","timestamp":"1000","info":{{}}}}'.encode(),
    )

    class _FakeRemote:
        def __init__(self):
            self.sent = []

        def publish(self, topic, payload, qos=0):
            self.sent.append((topic, payload, qos))

    fake = _FakeRemote()
    cb._publish_online_handshake(fake, DEMO_SN)
    assert len(fake.sent) == 3
    assert fake.sent[0][0] == f"v1/iot_gw/gw_lwt/{DEMO_SN}"
    assert b'"online"' in fake.sent[0][1]
    login_data = json.loads(fake.sent[1][1].decode("utf-8"))
    assert login_data["cmd"] == "login"
    assert int(login_data["timestamp"]) > 1_700_000_000_000
    assert json.loads(fake.sent[2][1].decode("utf-8"))["cmd"] == "device_report"
    assert cb.msg_uplink == 3

    fake2 = _FakeRemote()
    online_flag[0] = False
    cb._publish_online_handshake(fake2, DEMO_SN)
    assert fake2.sent == []

    t_def, p_def = build_default_login_frame(DEMO_SN)
    assert t_def == f"v1/iot_gw/gw/device/{DEMO_SN}"
    d_def = json.loads(p_def.decode("utf-8"))
    assert d_def["cmd"] == "login" and d_def["info"]["gw_name"] == f"ebms_{DEMO_SN}"
    refreshed = json.loads(refresh_handshake_payload(p_def).decode("utf-8"))
    assert int(refreshed["timestamp"]) >= int(d_def["timestamp"])


def test_cloud_bridge_dynamic_subscribe_dedup(tmp_path):
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    cb = CloudBridge(cfg, lambda t, p, r: None)

    class _FakeSubClient:
        def __init__(self):
            self.subs = []

        def subscribe(self, topic):
            self.subs.append(topic)

    fake = _FakeSubClient()
    cb.enabled = True
    cb.connected = True
    cb.remote_client = fake
    cb._subscribed_cloud_topics.add(f"v1/iot_gw/cloud/+/{DEMO_SN}")

    cb.update_device_mqtt_meta(
        sub_topics=[
            f"v1/iot_gw/cloud/+/{DEMO_SN}",
            f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}",
        ]
    )
    assert fake.subs == [f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}"]
    assert f"v1/iot_gw/cloud/5VeFHt5hvJS/{DEMO_SN}" in cb._subscribed_cloud_topics


# ---------------------------------------------------------------------------
# Home Assistant Client tests
# ---------------------------------------------------------------------------
def test_ha_client_subscribe_entities_extraction():
    watched = {"sun.sun", "sensor.smart_meter", "switch.jackery_ac"}

    init_ev = {
        "a": {
            "sun.sun": {"s": "above_horizon", "a": {"elevation": 25}},
            "sensor.smart_meter": {"s": "342.5"},
            "sensor.unrelated": {"s": "999"},
        }
    }
    assert extract_subscribe_entities_updates(init_ev, watched) == {
        "sun.sun": "above_horizon",
        "sensor.smart_meter": "342.5",
    }

    delta_ev = {
        "c": {
            "sensor.smart_meter": {"+": {"s": "120.0"}},
            "sun.sun": {"+": {"a": {"elevation": 26}}},
            "switch.jackery_ac": {"+": {"s": "off"}},
        }
    }
    assert extract_subscribe_entities_updates(delta_ev, watched) == {
        "sensor.smart_meter": "120.0",
        "switch.jackery_ac": "off",
    }


def test_ha_client_unix_socket_mode(tmp_path):
    sock_file = tmp_path / "supervisor.sock"
    sock_file.write_text("", encoding="utf-8")

    client_sock = HomeAssistantClient(token="", supervisor_socket=str(sock_file))
    assert client_sock._use_unix_socket() is True
    assert client_sock.enabled is True
    assert client_sock._effective_api_url() == "http://localhost/core/api"
    assert client_sock._effective_ws_url() == "ws://localhost/core/websocket"

    client_tcp = HomeAssistantClient(token="tok123", supervisor_socket=str(tmp_path / "missing.sock"))
    assert client_tcp._use_unix_socket() is False
    assert client_tcp.enabled is True
    assert client_tcp._effective_api_url() == "http://supervisor/core/api"
    assert client_tcp._effective_ws_url() == "ws://supervisor/core/websocket"


# ---------------------------------------------------------------------------
# Discovery Manager tests (sensors, guards, cells, alarms & dedup)
# ---------------------------------------------------------------------------
def test_discovery_availability_and_ac_limit_cap():
    msgs = []
    dm_800 = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)), max_ac_limit_w=800)
    dm_800.publish_control_entities(DEMO_SN)

    cfgs = {t: json.loads(p) for t, p, _ in msgs if t.endswith("/config")}
    ac_cfg = cfgs[f"homeassistant/number/jackery_local_{DEMO_SN}/ac_limit_target/config"]
    man_cfg = cfgs[f"homeassistant/number/jackery_local_{DEMO_SN}/manual_output_w/config"]
    assert ac_cfg["max"] == 800
    assert man_cfg["max"] == 800
    assert ac_cfg["availability_topic"] == AVAILABILITY_TOPIC
    assert any(t == AVAILABILITY_TOPIC and p == "online" and r is True for t, p, r in msgs)

    msgs_1200 = []
    dm_1200 = DiscoveryManager(lambda t, p, r: msgs_1200.append((t, p, r)), max_ac_limit_w=1200)
    dm_1200.publish_control_entities(DEMO_SN)
    cfgs_1200 = {t: json.loads(p) for t, p, _ in msgs_1200 if t.endswith("/config")}
    assert cfgs_1200[f"homeassistant/number/jackery_local_{DEMO_SN}/ac_limit_target/config"]["max"] == 1200

    msgs.clear()
    updates = dm_800.process_gateway_payload(
        {
            "cmd": "data_report",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"ems_{DEMO_SN}",
                        "meter_list": [["21548033", "745"], ["99999999", "42"]],
                    }
                ]
            },
        }
    )
    assert updates["21548033"] == 74.5
    assert any(t.endswith(f"/parsed/ems_{DEMO_SN}/21548033") and p == "74.5" for t, p, _ in msgs)
    assert not any("99999999" in t for t, _, _ in msgs)


def test_discovery_monotonic_sentinel_dataset_cells_and_diag():
    msgs = []
    dm = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)), max_ac_limit_w=1200)
    dm.publish_control_entities(DEMO_SN)

    cfgs = {t: json.loads(p) for t, p, _ in msgs if t.endswith("/config")}
    assert f"homeassistant/button/jackery_local_{DEMO_SN}/device_reboot/config" in cfgs
    assert f"homeassistant/button/jackery_local_{DEMO_SN}/refresh_diagnostics/config" in cfgs
    assert f"homeassistant/switch/jackery_local_{DEMO_SN}/device_standby/config" in cfgs
    assert f"homeassistant/switch/jackery_local_{DEMO_SN}/auto_standby/config" in cfgs
    assert f"homeassistant/switch/jackery_local_{DEMO_SN}/deep_standby_2h/config" in cfgs
    assert f"homeassistant/switch/jackery_local_{DEMO_SN}/anti_backflow/config" in cfgs
    assert f"homeassistant/number/jackery_local_{DEMO_SN}/feed_power_limit/config" in cfgs
    assert cfgs[f"homeassistant/number/jackery_local_{DEMO_SN}/feed_power_limit/config"]["max"] == 1200
    assert cfgs[f"homeassistant/number/jackery_local_{DEMO_SN}/force_charge_start_soc/config"]["min"] == 1
    assert f"homeassistant/sensor/jackery_local_{DEMO_SN}/cell_overview/config" in cfgs
    assert f"homeassistant/sensor/jackery_local_{DEMO_SN}/hw_diagnostics/config" in cfgs

    # 1. data_set echo ingestion + sentinel (-3276.8) & NaN rejection
    msgs.clear()
    upd = dm.process_gateway_payload(
        {
            "cmd": "data_set",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"ems_{DEMO_SN}",
                        "meter_list": [
                            ["23133185", "1"],
                            ["16964609", "350.5"],
                            ["16952321", "1.2"],
                            ["25167873", "v1.4.2"],
                            ["21534721", str(1 << 31)],
                            ["23375873", str((1 << 2) | (1 << 5))],
                        ],
                    },
                    {
                        "dev_sn": f"pcs_{DEMO_SN}",
                        "meter_list": [
                            ["50898945", "-3276.8"],
                            ["50394113", "NaN"],
                            ["59592705", "V0.0.3"],
                        ],
                    },
                ]
            },
        }
    )
    assert upd["23133185"] == 1.0
    assert "50898945" not in upd
    assert "50394113" not in upd
    assert any(t.endswith("/25167873") and p == "v1.4.2" for t, p, _ in msgs)
    assert any(t.endswith("/59592705") and p == "V0.0.3" for t, p, _ in msgs)
    diag_state = [p for t, p, _ in msgs if t.endswith("/diag/hw_diagnostics")]
    assert diag_state[-1] == "Fehler"
    diag_attrs = json.loads([p for t, p, _ in msgs if t.endswith("/diag/hw_diagnostics_attrs")][-1])
    assert diag_attrs["ems_fw_version"] == "v1.4.2"
    assert diag_attrs["pcs_safety_fw_version"] == "V0.0.3"
    assert "PCS-Fehler" in diag_attrs["fault_active"]
    assert diag_attrs["enable_config_flags"]["2h Deep-Standby"] is True

    # 2. Monotonicity guard drops decreasing lifetime counter but allows daily midnight reset
    msgs.clear()
    upd2 = dm.process_gateway_payload(
        {
            "cmd": "data_report",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"ems_{DEMO_SN}",
                        "meter_list": [["16964609", "300.0"], ["16952321", "0.0"]],
                    }
                ]
            },
        }
    )
    assert "16964609" not in upd2
    assert upd2["16952321"] == 0.0

    # 3. 16S individual cell aggregator builds delta_mv, voltages_mv & balancing flags
    msgs.clear()
    cell_meters = [[str(37840897 + i), str(3260 + i)] for i in range(16)]
    cell_meters.append([str(37842945 + 15), "1"])
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {"dev_list": [{"dev_sn": f"bms1_{DEMO_SN}", "meter_list": cell_meters}]},
        }
    )
    cell_state = [p for t, p, _ in msgs if t.endswith("/diag/cell_overview")][-1]
    cell_attrs = json.loads([p for t, p, _ in msgs if t.endswith("/diag/cell_overview_attrs")][-1])
    assert cell_state == "15"
    assert cell_attrs["cell_count"] == 16
    assert cell_attrs["min_mv"] == 3260 and cell_attrs["max_mv"] == 3275
    assert cell_attrs["balancing_active"] is True and cell_attrs["balancing"][15] == 1


def test_discovery_flat_alarm_report_dedup_and_cache_clear():
    msgs = []
    dm = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)), max_ac_limit_w=1200)

    # Flat 4-element alarm_list format pushed by Jackery firmware must be parsed & published
    upd = dm.process_gateway_payload(
        {
            "cmd": "alarm_report",
            "gw_sn": DEMO_SN,
            "info": {
                "alarm_list": [
                    [f"pcs_{DEMO_SN}", "55194625", "65", "1798061487"],
                    [f"ems_{DEMO_SN}", "21535745", str(1 << 31), "1798061487"],
                    [f"ems_{DEMO_SN}", "25749505", "V0.1.0", "1798061487"],
                ]
            },
        }
    )
    assert upd["55194625"] == 65.0
    assert upd["21535745"] == float(1 << 31)
    by_topic = {t: p for t, p, _ in msgs}
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/pcs_{DEMO_SN}/55194625"] == (
        "Erdungs-/Schutzleiterfehler (PE/L-N prüfen) (65)"
    )
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/ems_{DEMO_SN}/25749505"] == "V0.1.0"

    # Deduplication suppresses identical rounded publishes; clear_value_cache() allows re-publish (e.g. HA restart)
    msgs.clear()
    frame = {
        "cmd": "data_report",
        "gw_sn": DEMO_SN,
        "info": {"dev_list": [{"dev_sn": f"ems_{DEMO_SN}", "meter_list": [["16939009", "36.113022"]]}]},
    }
    dm.process_gateway_payload(frame)
    dm.process_gateway_payload(
        {
            "cmd": "data_report",
            "gw_sn": DEMO_SN,
            "info": {"dev_list": [{"dev_sn": f"ems_{DEMO_SN}", "meter_list": [["16939009", "36.114799"]]}]},
        }
    )
    loss_pubs = [p for t, p, _ in msgs if t.endswith(f"/parsed/ems_{DEMO_SN}/16939009")]
    assert loss_pubs == ["36.1"]

    dm.clear_value_cache()
    dm.process_gateway_payload(frame)
    loss_pubs = [p for t, p, _ in msgs if t.endswith(f"/parsed/ems_{DEMO_SN}/16939009")]
    assert loss_pubs == ["36.1", "36.1"]


def test_discovery_klartext_pcs_error_bms_alarms_and_disabled_by_default():
    msgs = []
    dm = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)))
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"ems_{DEMO_SN}",
                        "meter_list": [["16951297", "0"], ["21548033", "500"]],
                    },
                    {
                        "dev_sn": f"pcs_{DEMO_SN}",
                        "meter_list": [["55193601", "1"], ["55193602", "0"], ["55194625", "65"]],
                    },
                    {
                        "dev_sn": f"bms1_{DEMO_SN}",
                        "meter_list": [["37953537", "1"], ["37953538", "0"]],
                    },
                ]
            },
        }
    )
    by_topic = {t: p for t, p, _ in msgs}
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/pcs_{DEMO_SN}/55193601"] == "A0: Interner Lüfter"
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/pcs_{DEMO_SN}/55193602"] == "OK"
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/pcs_{DEMO_SN}/55194625"] == (
        "Erdungs-/Schutzleiterfehler (PE/L-N prüfen) (65)"
    )
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/bms1_{DEMO_SN}/37953537"] == (
        "BMS-A0: Zell-Überspannung (Stufe 1)"
    )
    assert by_topic[f"jackery_local/{DEMO_SN}/parsed/bms1_{DEMO_SN}/37953538"] == "OK"

    diag_attrs = json.loads(by_topic[f"jackery_local/{DEMO_SN}/diag/hw_diagnostics_attrs"])
    assert diag_attrs["pcs_error_raw"] == 65
    assert diag_attrs["pcs_error_text"] == "Erdungs-/Schutzleiterfehler (PE/L-N prüfen) (65)"
    assert "BMS-A0: Zell-Überspannung (Stufe 1)" in diag_attrs["bms_alarm_details"]

    cfgs = {t: json.loads(p) for t, p, _ in msgs if t.endswith("/config")}
    assert cfgs[f"homeassistant/sensor/jackery_local_ems_{DEMO_SN}/16951297/config"]["enabled_by_default"] is False
    assert "enabled_by_default" not in cfgs[f"homeassistant/sensor/jackery_local_ems_{DEMO_SN}/21548033/config"]


# ---------------------------------------------------------------------------
# Stateful Controller tests
# ---------------------------------------------------------------------------
def test_controller_boot_online_and_initial_full_poll(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))

    ctrl.tick()
    assert any(t.endswith("/diag/device_online") and p == "OFF" for t, p, _ in published)
    assert not any("/cloud/" in t for t, _, _ in published)

    published.clear()
    ctrl.mark_seen()
    assert any(t.endswith("/diag/device_online") and p == "ON" for t, p, _ in published)

    ctrl.schedule_initial_poll(delay_s=0.5)
    ctrl._pending_initial_poll_ts = 0.0
    ctrl.tick()
    polls = [json.loads(p) for t, p, _ in published if "/cloud/" in t and '"data_get"' in p]
    assert len(polls) == 1
    ems_meters = polls[0]["info"]["dev_list"][3]["meter_list"]
    assert "16965633" in ems_meters and "16952321" in ems_meters and "23375873" in ems_meters


def test_controller_over_800w_opt_in_clamping(tmp_path):
    published = []
    cfg_safe = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, allow_over_800w_boost=False)
    ctrl_safe = JackeryController(cfg_safe, lambda t, p, r: published.append((t, p, r)))
    ctrl_safe.handle_control_command("ac_limit", "1200")
    ctrl_safe.handle_control_command("manual_output", "1100")
    assert ctrl_safe.st.ac_limit_soll_w == 800
    assert ctrl_safe.st.manual_output_w == 800

    cfg_boost = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, allow_over_800w_boost=True)
    ctrl_boost = JackeryController(cfg_boost, lambda t, p, r: published.append((t, p, r)))
    ctrl_boost.handle_control_command("ac_limit", "1200")
    ctrl_boost.handle_control_command("manual_output", "1100")
    assert ctrl_boost.st.ac_limit_soll_w == 1200
    assert ctrl_boost.st.manual_output_w == 1100

    ctrl_reloaded = JackeryController(cfg_safe, lambda t, p, r: published.append((t, p, r)))
    assert ctrl_reloaded.st.ac_limit_soll_w == 800
    assert ctrl_reloaded.st.manual_output_w == 800


def test_controller_stale_telemetry_blocks_zero_export(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, smart_meter_entity="sensor.grid_w")
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.tel.soc = 50.0
    ctrl.tel.ac_ist_w = 0.0
    ctrl.st.last_setpoint_change_ts = 0.0

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.last_seen_ts = 970.0
        ctrl.on_ha_state_change("sensor.grid_w", "500")
        assert ctrl.st.setpoint_w == 0
        assert not any('"52702209"' in p for _, p, _ in published)

        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_ha_state_change("sensor.grid_w", "500")
        assert ctrl.st.setpoint_w > 0
        assert any('"52702209"' in p for _, p, _ in published)


def test_controller_grid_charge_soc_max_save_and_restore(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.tel.last_seen_ts = time.monotonic()
    ctrl.tel.soc = 40.0

    ctrl.handle_control_command("soc_max", "80")
    ctrl.handle_control_command("charge_target_soc", "95")
    published.clear()
    ctrl.handle_control_command("mode", "Netz-Ladung bis Ziel-SOC")

    assert ctrl.st.soc_max == 95
    assert ctrl._saved_soc_max == 80
    assert any('"23135233", "950"' in p or '"23135233","950"' in p for _, p, _ in published)

    published.clear()
    ctrl.on_telemetry({"21548033": 95.0})
    assert ctrl.st.mode == ctrl.st.after_charge_mode
    assert ctrl.st.soc_max == 80
    assert ctrl._saved_soc_max is None
    assert any('"23135233", "800"' in p or '"23135233","800"' in p for _, p, _ in published)


def test_controller_thermal_guards_and_standby_protection(tmp_path):
    published = []
    outlet_cmds = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        allow_over_800w_boost=True,
        ac_outlet_switch_entity="switch.jackery_ac",
        enable_standby_disconnect=True,
    )
    ctrl = JackeryController(
        cfg,
        lambda t, p, r: published.append((t, p, r)),
        set_outlet_fn=lambda on: outlet_cmds.append(on),
    )
    ctrl.tel.last_seen_ts = time.monotonic()
    ctrl.tel.soc = 50.0
    ctrl.handle_control_command("ac_limit", "1200")
    ctrl.handle_control_command("mode", "Netz-Ladung bis Ziel-SOC")

    ctrl.tel.pcs_temp_inverter_c = 78.0
    t0 = 1000.0
    ctrl._check_thermal_guards(t0)
    ctrl._check_thermal_guards(t0 + 60.0)
    assert ctrl.st.ac_limit_soll_w == 1200
    assert ctrl.st.mode == "Netz-Ladung bis Ziel-SOC"

    ctrl._check_thermal_guards(t0 + 121.0)
    assert ctrl.st.ac_limit_soll_w == 800
    assert ctrl.st.mode == "Akku halten (Nur PV)"

    ctrl.handle_control_command("mode", "Automatik (Nulleinspeisung)")
    ctrl.tel.soc = 10.0
    ctrl.tel.pv_w = 0.0
    ctrl.tel.ac_ist_w = 0.0
    ctrl._check_standby_protection(2000.0)
    ctrl._check_standby_protection(2301.0)
    assert outlet_cmds == [False]

    ctrl.st.ac_outlet_on = False
    ctrl.tel.pv_w = 80.0
    ctrl._check_standby_protection(3000.0)
    ctrl._check_standby_protection(3200.0)
    assert outlet_cmds == [False]

    ctrl.tel.pv_w = 140.0
    ctrl._check_standby_protection(4000.0)
    ctrl._check_standby_protection(4121.0)
    assert outlet_cmds == [False, True]


def test_controller_on_ha_connected_respects_night_silence(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.tel.last_seen_ts = time.monotonic()

    ctrl.st.sun_below_horizon = True
    ctrl.st.ac_outlet_on = False
    ctrl.on_ha_connected()
    assert not any('"data_get"' in p for _, p, _ in published)

    ctrl.st.ac_outlet_on = True
    ctrl.on_ha_connected()
    assert any('"data_get"' in p for _, p, _ in published)


def test_controller_outlet_seed_transient_unavailable_and_mark_offline(tmp_path):
    published = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        ac_outlet_switch_entity="switch.jackery_ac",
    )
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))

    # Initial seed off does not trigger disconnect snapshot
    ctrl.on_ha_state_change("switch.jackery_ac", "off")
    assert ctrl.st.ac_outlet_on is False
    assert ctrl.st.disconnect_snapshot_pending is False
    assert ctrl.st.reconnect_sync_pending is False

    # Turning on triggers reconnect sync
    ctrl.on_ha_state_change("switch.jackery_ac", "on")
    assert ctrl.st.ac_outlet_on is True
    assert ctrl.st.reconnect_sync_pending is True

    # Transient unavailable / unknown must NOT falsely mark AC outlet as OFF or sun as above_horizon
    ctrl.st.reconnect_sync_pending = False
    ctrl.st.sun_below_horizon = True
    ctrl.on_ha_state_change("switch.jackery_ac", "unavailable")
    ctrl.on_ha_state_change("switch.jackery_ac", "unknown")
    ctrl.on_ha_state_change("sun.sun", "unavailable")
    assert ctrl.st.ac_outlet_on is True
    assert ctrl.st.disconnect_snapshot_pending is False
    assert ctrl.st.sun_below_horizon is True

    # Genuine off transition triggers disconnect snapshot
    ctrl.on_ha_state_change("switch.jackery_ac", "off")
    assert ctrl.st.ac_outlet_on is False
    assert ctrl.st.disconnect_snapshot_pending is True

    published.clear()
    ctrl.mark_seen()
    assert any(t.endswith("/diag/device_online") and p == "ON" for t, p, _ in published)
    published.clear()
    ctrl.mark_offline()
    assert ctrl.tel.last_seen_ts == 0.0
    assert any(t.endswith("/diag/device_online") and p == "OFF" for t, p, _ in published)


def test_controller_slow_poll_wakeup_and_no_empty_spam(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, smart_meter_entity="sensor.grid_w")
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.tel.pv_w = 0.0
    ctrl.tel.ac_ist_w = 0.0
    ctrl.st.setpoint_w = 0

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.soc = 10.0
        ctrl.tel.last_seen_ts = 940.0
        ctrl.on_ha_state_change("sensor.grid_w", "300")
        assert ctrl._stale_warned is False
        assert not any('"data_get"' in p for _, p, _ in published)

        ctrl.tel.soc = 50.0
        ctrl.on_ha_state_change("sensor.grid_w", "500")
        assert ctrl._stale_warned is False
        assert any('"data_get"' in p for _, p, _ in published)


def test_controller_hold_mode_standby_disconnect_and_auto_wakeup(tmp_path):
    published = []
    outlet_cmds = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        ac_outlet_switch_entity="switch.jackery_ac",
        enable_standby_disconnect=True,
    )
    ctrl = JackeryController(
        cfg,
        lambda t, p, r: published.append((t, p, r)),
        set_outlet_fn=lambda on: outlet_cmds.append(on),
    )
    ctrl.tel.last_seen_ts = time.monotonic()
    ctrl.tel.soc = 30.0
    ctrl.tel.pv_w = 0.0
    ctrl.tel.ac_ist_w = 0.0
    ctrl.handle_control_command("mode", "Akku halten (Nur PV)")

    ctrl._check_standby_protection(1000.0)
    ctrl._check_standby_protection(1301.0)
    assert outlet_cmds == [False]

    ctrl.st.ac_outlet_on = False
    ctrl.tel.pv_w = 200.0
    ctrl._check_standby_protection(2000.0)
    ctrl._check_standby_protection(2200.0)
    assert outlet_cmds == [False]

    ctrl.handle_control_command("mode", "Automatik (Nulleinspeisung)")
    assert outlet_cmds == [False, True]


def test_controller_ac_ist_rising_trend_detector(tmp_path):
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: None)

    now = 1000.0
    ctrl.tel.ac_ist_w = 17.0
    ctrl._ac_ist_history = [(now - 12.0, 17.0), (now - 8.0, 17.0), (now - 4.0, 16.5), (now, 17.0)]
    assert ctrl._is_ac_ist_rising(now) is False

    ctrl.tel.ac_ist_w = 79.0
    ctrl._ac_ist_history = [(now - 12.0, 55.0), (now - 8.0, 63.0), (now - 4.0, 71.0), (now, 79.0)]
    assert ctrl._is_ac_ist_rising(now) is True

    ctrl.tel.ac_ist_w = 33.0
    ctrl._ac_ist_history = [(now - 3.0, 27.0), (now, 33.0)]
    assert ctrl._is_ac_ist_rising(now) is True


def test_controller_bms_hysteresis_lock_and_unlock(tmp_path):
    published = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        allow_over_800w_boost=True,
        smart_meter_entity="sensor.grid_w",
    )
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.handle_control_command("ac_limit", "1200")
    ctrl.tel.pv_w = 560.0
    ctrl.tel.ac_ist_w = 450.0
    ctrl.st.setpoint_w = 450

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_telemetry({"21548033": 10.0})
        assert ctrl._bms_discharge_locked is True

        ctrl.on_telemetry({"21548033": 11.0})
        ctrl.st.last_setpoint_change_ts = 980.0
        ctrl.on_ha_state_change("sensor.grid_w", "600")
        assert ctrl.st.setpoint_w == 504
        ctrl.tel.ac_ist_w = 504.0

        ctrl.on_telemetry({"21548033": 12.0})
        ctrl.st.last_setpoint_change_ts = 980.0
        ctrl.on_ha_state_change("sensor.grid_w", "600")
        assert ctrl.st.setpoint_w == 504

        ctrl.on_telemetry({"21548033": 13.0})
        assert ctrl._bms_discharge_locked is False
        ctrl.st.last_setpoint_change_ts = 980.0
        ctrl.on_ha_state_change("sensor.grid_w", "600")
        assert ctrl.st.setpoint_w > 800

        ctrl.on_telemetry({"21548033": 10.0})
        assert ctrl._bms_discharge_locked is True
        ctrl.on_telemetry({"21548033": 11.0, "16934913": 700.0})
        assert ctrl._bms_discharge_locked is False


def test_controller_reconnect_guard_and_startup_window(tmp_path):
    published = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        allow_over_800w_boost=True,
        smart_meter_entity="sensor.grid_w",
        ac_outlet_switch_entity="switch.jackery_ac",
    )
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.handle_control_command("ac_limit", "1200")
    ctrl.tel.soc = 20.0

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.on_ha_state_change("switch.jackery_ac", "off")
        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_ha_state_change("switch.jackery_ac", "on")
        assert ctrl.st.reconnect_sync_pending is True
        ctrl.on_ha_state_change("sensor.grid_w", "2200")
        assert ctrl.st.setpoint_w == 0

    with patch("app.controller.time.monotonic", return_value=1010.0):
        ctrl.st.reconnect_sync_pending = False
        ctrl.tel.last_seen_ts = 1010.0
        ctrl.on_ha_state_change("sensor.grid_w", "2200")
        assert ctrl.st.setpoint_w == 1200

    with patch("app.controller.time.monotonic", return_value=1025.0):
        ctrl.tel.last_seen_ts = 1025.0
        ctrl.tel.ac_ist_w = 18.0
        ctrl.on_ha_state_change("sensor.grid_w", "2200")
        assert ctrl.st.setpoint_w == 1200


def test_controller_small_positive_edge_debounce(tmp_path):
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, smart_meter_entity="sensor.grid_w")
    ctrl = JackeryController(cfg, lambda t, p, r: None)
    ctrl.tel.soc = 50.0
    ctrl.tel.ac_ist_w = 140.0
    ctrl.st.setpoint_w = 140
    ctrl.st.last_setpoint_change_ts = 980.0

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_ha_state_change("sensor.grid_w", "36")
        assert ctrl.st.setpoint_w == 140

    with patch("app.controller.time.monotonic", return_value=1001.0):
        ctrl.tel.last_seen_ts = 1001.0
        ctrl.on_ha_state_change("sensor.grid_w", "122")
        assert ctrl.st.setpoint_w == 224

    ctrl.tel.ac_ist_w = 224.0
    ctrl.st.last_setpoint_change_ts = 1001.0
    with patch("app.controller.time.monotonic", return_value=1010.0):
        ctrl.tel.last_seen_ts = 1010.0
        ctrl.on_ha_state_change("sensor.grid_w", "36")
        assert ctrl.st.setpoint_w == 224
    with patch("app.controller.time.monotonic", return_value=1011.0):
        ctrl.tel.last_seen_ts = 1011.0
        ctrl.on_ha_state_change("sensor.grid_w", "36")
        assert ctrl.st.setpoint_w == 244

    ctrl.tel.ac_ist_w = 244.0
    with patch("app.controller.time.monotonic", return_value=1020.0):
        ctrl.tel.last_seen_ts = 1020.0
        ctrl.on_ha_state_change("sensor.grid_w", "-30")
        assert ctrl.st.setpoint_w == 210


def test_controller_afternoon_idle_silence_and_online_timeout(tmp_path):
    published = []
    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn=DEMO_SN,
        ac_outlet_switch_entity="switch.jackery_ac",
    )
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))
    ctrl.st.sun_below_horizon = False
    ctrl.tel.pv_w = 0.0

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.on_ha_state_change("switch.jackery_ac", "on")
        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_ha_state_change("switch.jackery_ac", "off")
        assert ctrl.st.disconnected_for_idle is True
        assert ctrl.st.disconnect_snapshot_pending is True
        assert determine_poll_mode(ctrl.tel, ctrl.st) == "slow"

    with patch("app.controller.time.monotonic", return_value=1016.0):
        ctrl.tick()
        assert ctrl.st.disconnect_snapshot_pending is False
        assert determine_poll_mode(ctrl.tel, ctrl.st) == "night_silent"

    ctrl.on_telemetry({"16932865": 40.0})
    assert ctrl.st.disconnected_for_idle is False
    assert determine_poll_mode(ctrl.tel, ctrl.st) == "fast"

    ctrl.tel.last_seen_ts = 2000.0
    with patch("app.controller.time.monotonic", return_value=2000.0 + 700.0):
        assert ctrl.is_device_online() is True
        ctrl.tick()
        assert ctrl._last_published_online is True
    with patch("app.controller.time.monotonic", return_value=2000.0 + DEVICE_ONLINE_TIMEOUT_S + 1.0):
        assert ctrl.is_device_online() is False
        ctrl.tick()
        assert ctrl._last_published_online is False


def test_controller_device_controls_rmw_verified_writes_and_bounds(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN, allow_over_800w_boost=True)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.last_seen_ts = 1000.0

        # 1. Safe read-modify-write refuses to clobber unknown feature-flag mask & requests read
        ctrl.handle_control_command("auto_standby", "ON")
        assert not any('"data_set"' in p and '"23375873"' in p for _, p, _ in published)
        assert any('"data_get"' in p and '"23375873"' in p for _, p, _ in published)

        # 2. Once mask is read, toggling bit2 & bit5 preserves existing bits
        published.clear()
        ctrl.on_telemetry({"23375873": float((1 << 0) | (1 << 10))})
        ctrl.handle_control_command("auto_standby", "ON")
        ctrl.handle_control_command("deep_standby_2h", "ON")
        expected_mask = (1 << 0) | (1 << 10) | BIT_AUTO_STANDBY | BIT_DEEP_STANDBY_2H
        assert ctrl._pending_writes["23375873"][1] == str(expected_mask)

        # Echo confirms and clears pending write
        ctrl.on_telemetry({"23375873": float(expected_mask)})
        assert "23375873" not in ctrl._pending_writes

        # 3. Reboot, Standby, Anti-Backflow, Feed Limit, Force-Charge SOC & cross-validation
        published.clear()
        ctrl.handle_control_command("reboot", "PRESS")
        assert any('"22027265","1"' in p for _, p, _ in published)

        ctrl.handle_control_command("standby", "ON")
        assert ctrl._pending_writes["23133185"][1] == "1"
        ctrl.handle_control_command("anti_backflow", "ON")
        assert ctrl._pending_writes["23134209"][1] == "1"
        ctrl.handle_control_command("feed_power_limit", "754")
        assert ctrl._pending_writes["23286785"][1] == "750"
        ctrl.handle_control_command("force_charge_start_soc", "2")
        assert ctrl.st.force_charge_start_soc == 2
        assert ctrl._pending_writes["23143425"][1] == "20"
        ctrl.handle_control_command("force_charge_end_soc", "60")
        assert ctrl._pending_writes["23144449"][1] == "600"

        # SOC min/max cross-validation prevents inverted limits
        ctrl.handle_control_command("soc_max", "30")
        ctrl.handle_control_command("soc_min", "50")
        assert ctrl.st.soc_min == 25
        ctrl.handle_control_command("soc_max", "20")
        assert ctrl.st.soc_max == 30

        # EPS bidirectional sync reconciles even when hardware stayed unchanged
        ctrl.handle_control_command("eps", "ON")
        assert ctrl.st.eps_on is True
        ctrl.on_telemetry({"23120897": 0.0})
        assert ctrl.st.eps_on is False

        # 4. Refresh diagnostics sends full poll, 16S cell poll & 2 explicit 15-day history frames
        published.clear()
        ctrl.handle_control_command("refresh_diag", "PRESS")
        gets = [p for _, p, _ in published if '"data_get"' in p]
        assert len(gets) == 4
        assert any("37840897" in p for p in gets)
        assert any("37852161" in p for p in gets)
        assert any("37853185" in p for p in gets)

    # 5. Verified write retries after 5s and reconciles after 3 failed attempts
    published.clear()
    with patch("app.controller.time.monotonic", return_value=1000.0 + CONFIG_WRITE_RETRY_INTERVAL_S + 0.1):
        ctrl.tel.last_seen_ts = 1005.0
        ctrl.tick()
        assert ctrl._pending_writes["23133185"][3] == 2
        assert any('"data_set"' in p and '"23133185"' in p for _, p, _ in published)

    with patch("app.controller.time.monotonic", return_value=1000.0 + 2 * CONFIG_WRITE_RETRY_INTERVAL_S + 0.2):
        ctrl.tel.last_seen_ts = 1010.0
        ctrl.tick()
        assert ctrl._pending_writes["23133185"][3] == 3

    with patch("app.controller.time.monotonic", return_value=1000.0 + 3 * CONFIG_WRITE_RETRY_INTERVAL_S + 0.3):
        ctrl.tel.last_seen_ts = 1015.0
        ctrl.tick()
        assert "23133185" not in ctrl._pending_writes


def test_controller_slow_cell_poll_and_alarm_detail_autopoll(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))

    with patch("app.controller.time.monotonic", return_value=1000.0):
        ctrl.tel.last_seen_ts = 1000.0
        ctrl.on_telemetry({"21535745": float(1 << 31)})
        assert any("55193601" in p and "55193613" in p for _, p, _ in published)
        assert any("37953537" in p for _, p, _ in published)

        published.clear()
        ctrl.on_telemetry({"21535745": float(1 << 31)})
        assert not any("55193601" in p for _, p, _ in published)

    published.clear()
    ctrl.st.ac_outlet_on = True
    ctrl.tel.pv_w = 0.0
    ctrl.tel.ac_ist_w = 0.0
    ctrl.st.last_poll_ts = 2000.0
    ctrl.st.last_cell_poll_ts = 2000.0 - CELL_POLL_SLOW_INTERVAL_S - 1.0
    with patch("app.controller.time.monotonic", return_value=2000.0):
        ctrl.tel.last_seen_ts = 2000.0
        ctrl.tick()
        assert any("37840897" in p for _, p, _ in published)


# ---------------------------------------------------------------------------
# Ingress Setup Wizard tests
# ---------------------------------------------------------------------------
def test_setup_wizard_ingress_peer_allowlist():
    for ok_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "172.30.32.2", "172.30.33.4", "::ffff:172.30.32.2"):
        assert is_allowed_ingress_peer(ok_ip) is True
    for bad_ip in ("192.0.2.50", "192.168.178.10", "10.0.0.5", "172.30.34.1", "", None, "invalid"):
        assert is_allowed_ingress_peer(bad_ip) is False


def test_setup_wizard_entity_filtering():
    raw = [
        {"entity_id": "sensor.living_room_temp", "friendly_name": "Living Temp", "state": "21.5", "unit": "°C", "device_class": "temperature"},
        {"entity_id": "sensor.kettle_power", "friendly_name": "Kettle Power", "state": "0", "unit": "W", "device_class": "power"},
        {"entity_id": "sensor.grid_smart_meter_w", "friendly_name": "Grid Smart Meter", "state": "312", "unit": "W", "device_class": "power"},
        {"entity_id": "sensor.jackery_navi_2000_pv_power", "friendly_name": "Jackery Navi 2000 PV", "state": "400", "unit": "W", "device_class": "power"},
        {"entity_id": "switch.ac_plug", "friendly_name": "Balcony AC Plug", "state": "on", "unit": "", "device_class": ""},
        {"entity_id": "switch.jackery_navi_2000_cloud_bridge", "friendly_name": "Jackery Cloud Bridge", "state": "off", "unit": "", "device_class": ""},
        {"entity_id": "input_boolean.manual_ac_gate", "friendly_name": "Manual AC Gate", "state": "on", "unit": "", "device_class": ""},
    ]
    res = filter_ha_entities(raw)
    meter_ids = [x["entity_id"] for x in res["power_sensors"]]
    switch_ids = [x["entity_id"] for x in res["switches"]]
    assert meter_ids == ["sensor.grid_smart_meter_w", "sensor.kettle_power"]
    assert switch_ids == ["switch.ac_plug", "input_boolean.manual_ac_gate"]


def test_setup_wizard_option_validation_and_password_preservation():
    cfg = AppConfig(ha_host_ip=DEMO_HA_IP, jackery_password="keep_me_secret_pw")
    masked = config_to_options_dict(cfg, mask_password=True)
    assert masked["jackery_password"] == ""
    assert tuple(masked.keys()) == OPTION_KEYS

    merged = validate_and_merge_options(
        cfg,
        {
            "smart_meter_entity": "sensor.grid_w",
            "grid_target_w": "15",
            "deadband_w": 20,
            "allow_over_800w_boost": True,
            "jackery_password": "",
            "log_level": "debug",
        },
    )
    assert merged["smart_meter_entity"] == "sensor.grid_w"
    assert merged["grid_target_w"] == 15
    assert merged["allow_over_800w_boost"] is True
    assert merged["jackery_password"] == "keep_me_secret_pw"
    assert merged["log_level"] == "DEBUG"

    cleared = validate_and_merge_options(cfg, {"clear_jackery_password": True})
    assert cleared["jackery_password"] == ""

    for bad_payload in (
        {"ha_host_ip": "999.999.1.1"},
        {"allowed_device_ip": "not-an-ip"},
        {"grid_target_w": 500},
        {"deadband_w": 2},
        {"pcs_temp_limit_c": 120.0},
        {"log_level": "TRACE"},
    ):
        try:
            validate_and_merge_options(cfg, bad_payload)
            raise AssertionError(f"Expected ValueError for {bad_payload!r}")
        except ValueError:
            pass


def test_setup_wizard_http_endpoints_and_ingress_guard():
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer

    saved_calls = []
    restarted = []
    reset_calls = []
    cfg = AppConfig(ha_host_ip=DEMO_HA_IP, jackery_password="super_secret_password")

    async def _list_entities():
        return [
            {"entity_id": "sensor.grid_power", "friendly_name": "Grid Power", "state": "250", "unit": "W", "device_class": "power"},
            {"entity_id": "switch.balcony_plug", "friendly_name": "Balcony Plug", "state": "on", "unit": "", "device_class": ""},
        ]

    async def _save_options(opts):
        saved_calls.append(opts)
        return True, "ok"

    async def _restart_self():
        restarted.append(True)
        return True, "ok"

    wizard = SetupWizardServer(
        get_status_fn=lambda: {
            "detected_ha_ip": DEMO_HA_IP,
            "ha_api_enabled": True,
            "mqtt": {"connected": True, "host": "core-mosquitto", "port": 1883},
            "dns": {"enabled": True, "running": True, "bind_ip": "223.5.5.5", "intercept_count": 1, "last_client_ip": DEMO_DEV_IP, "error": ""},
            "tls": {"enabled": True, "running": True, "listen_port": 8883, "active_sessions": 1, "locked_sn": DEMO_SN, "last_peer_ip": DEMO_DEV_IP, "error": ""},
            "device": {"online": True, "gw_sn": DEMO_SN, "soc": 65.0, "pv_w": 420.0, "ac_ist_w": 210.0, "mode": "Automatik (Nulleinspeisung)"},
            "cloud": {"enabled": False, "connected": False, "broker_host": cfg.cloud_broker_host},
            "options": config_to_options_dict(cfg, mask_password=True),
            "has_jackery_password": True,
        },
        get_config_fn=lambda: cfg,
        list_entities_fn=_list_entities,
        save_options_fn=_save_options,
        restart_self_fn=_restart_self,
        reset_tofu_lock_fn=lambda: (reset_calls.append(True) or True),
    )

    async def _run():
        app = wizard.build_app()
        async with TestClient(TestServer(app)) as client:
            r_idx = await client.get("/")
            assert r_idx.status == 200
            html = await r_idx.text()
            assert "Jackery Navi 2000 Local" in html

            r_st = await client.get("/api/status")
            assert r_st.status == 200
            st = await r_st.json()
            assert st["options"]["jackery_password"] == ""
            assert st["device"]["gw_sn"] == DEMO_SN

            r_ent = await client.get("/api/entities")
            assert r_ent.status == 200
            ents = await r_ent.json()
            assert ents["power_sensors"][0]["entity_id"] == "sensor.grid_power"
            assert ents["switches"][0]["entity_id"] == "switch.balcony_plug"

            r_bad = await client.post("/api/options", json={"options": {"deadband_w": 999}})
            assert r_bad.status == 400

            r_ok = await client.post(
                "/api/options",
                json={"options": {"smart_meter_entity": "sensor.grid_power", "grid_target_w": 12}, "restart": False},
            )
            assert r_ok.status == 200
            assert len(saved_calls) == 1
            assert saved_calls[0]["smart_meter_entity"] == "sensor.grid_power"
            assert saved_calls[0]["jackery_password"] == "super_secret_password"

            r_rst = await client.post("/api/reset-lock")
            assert r_rst.status == 200
            assert reset_calls == [True]

            with patch("app.setup_wizard.is_allowed_ingress_peer", return_value=False):
                r_forbid = await client.get("/api/status")
                assert r_forbid.status == 403

    asyncio.run(_run())
