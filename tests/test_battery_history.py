"""Tests for native hardware 15-day battery history registers & explicit polling."""

from __future__ import annotations

import datetime
import json
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "jackery_navi_local")))

from app.config import AppConfig
from app.controller import HISTORY_POLL_INTERVAL_S, JackeryController
from app.discovery import DiscoveryManager
from app.fake_cloud import build_cell_poll_payload, build_history_poll_payloads
from app.registers import (
    HIST_15D_CHARGE_BASE_ID,
    HIST_15D_DAYS,
    HIST_15D_DISCHARGE_BASE_ID,
    POLL_HIST_15D_CHARGE_METERS,
    POLL_HIST_15D_DISCHARGE_METERS,
    STACK_HIST_15D_CHARGE_BASE_ID,
    STACK_HIST_15D_DISCHARGE_BASE_ID,
)

DEMO_SN = "JN2000DEMO00001"


def _extract_history_publish(msgs):
    state = None
    attrs = None
    for topic, payload, _ in msgs:
        if topic.endswith("/diag/battery_15d_history"):
            state = payload
        elif topic.endswith("/diag/battery_15d_history_attrs"):
            attrs = json.loads(payload)
    return state, attrs


def test_history_bms_registers_and_no_individual_sensors():
    msgs = []
    dm = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)), publish_unknown=True)
    dm.publish_control_entities(DEMO_SN)

    cfgs = {t: json.loads(p) for t, p, _ in msgs if t.endswith("/config")}
    assert f"homeassistant/sensor/jackery_local_{DEMO_SN}/battery_15d_history/config" in cfgs

    msgs.clear()
    meters = []
    for i in range(HIST_15D_DAYS):
        meters.append([str(HIST_15D_CHARGE_BASE_ID + i), str((i + 1) * 100)])
        meters.append([str(HIST_15D_DISCHARGE_BASE_ID + i), str((i + 1) * 80)])

    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {"dev_list": [{"dev_sn": f"bms1_{DEMO_SN}", "meter_list": meters}]},
        }
    )

    # Even with publish_unknown=True, none of the 30 individual history registers may emit HA sensors
    individual_cfgs = [
        t
        for t, _, _ in msgs
        if t.endswith("/config")
        and (
            any(f"/{HIST_15D_CHARGE_BASE_ID + i}/" in t for i in range(HIST_15D_DAYS))
            or any(f"/{HIST_15D_DISCHARGE_BASE_ID + i}/" in t for i in range(HIST_15D_DAYS))
        )
    ]
    assert individual_cfgs == []

    state, attrs = _extract_history_publish(msgs)
    expected_total_chg_wh = sum((i + 1) * 100 for i in range(HIST_15D_DAYS))  # 12000 Wh
    expected_total_dis_wh = sum((i + 1) * 80 for i in range(HIST_15D_DAYS))  # 9600 Wh
    assert state == str(round(expected_total_dis_wh / 1000.0, 2))
    assert attrs["sum_charge_kwh"] == round(expected_total_chg_wh / 1000.0, 2)
    assert attrs["sum_discharge_kwh"] == round(expected_total_dis_wh / 1000.0, 2)
    assert attrs["avg_charge_kwh"] == round(expected_total_chg_wh / 1000.0 / HIST_15D_DAYS, 2)
    assert attrs["avg_discharge_kwh"] == round(expected_total_dis_wh / 1000.0 / HIST_15D_DAYS, 2)
    assert attrs["efficiency_pct"] == 80.0
    assert attrs["active_days"] == HIST_15D_DAYS
    assert attrs["today_charge_kwh"] == 0.1
    assert attrs["today_discharge_kwh"] == 0.08
    assert len(attrs["days"]) == HIST_15D_DAYS
    assert attrs["days"][0]["days_ago"] == HIST_15D_DAYS - 1
    assert attrs["days"][-1]["days_ago"] == 0
    assert attrs["days"][-1]["date"] == datetime.datetime.now().astimezone().date().isoformat()
    assert "updated" in attrs

    # Identical payload must be deduplicated
    msgs.clear()
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {"dev_list": [{"dev_sn": f"bms1_{DEMO_SN}", "meter_list": meters}]},
        }
    )
    assert _extract_history_publish(msgs) == (None, None)

    # After reset_cache(), identical payload must republish
    dm.reset_cache()
    msgs.clear()
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {"dev_list": [{"dev_sn": f"bms1_{DEMO_SN}", "meter_list": meters}]},
        }
    )
    state2, _ = _extract_history_publish(msgs)
    assert state2 == state


def test_history_stack_fallback_bms_precedence_and_zero_charge():
    msgs = []
    dm = DiscoveryManager(lambda t, p, r: msgs.append((t, p, r)), publish_unknown=True)

    # Only STACK discharge present for day 0, STACK charge+discharge for day 1, BMS overrides day 1
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"stack_{DEMO_SN}",
                        "meter_list": [
                            [str(STACK_HIST_15D_DISCHARGE_BASE_ID + 0), "500"],
                            [str(STACK_HIST_15D_CHARGE_BASE_ID + 1), "900"],
                            [str(STACK_HIST_15D_DISCHARGE_BASE_ID + 1), "700"],
                        ],
                    }
                ]
            },
        }
    )
    # No individual STACK history sensors emitted
    assert not any(
        t.endswith("/config")
        and (str(STACK_HIST_15D_CHARGE_BASE_ID + 1) in t or str(STACK_HIST_15D_DISCHARGE_BASE_ID + 0) in t)
        for t, _, _ in msgs
    )

    state, attrs = _extract_history_publish(msgs)
    assert state == "1.2"
    assert attrs["today_discharge_kwh"] == 0.5
    assert attrs["days"][-2]["charge_kwh"] == 0.9
    assert attrs["days"][-2]["discharge_kwh"] == 0.7
    assert attrs["active_days"] == 2

    # BMS value overrides STACK fallback for day 1
    msgs.clear()
    dm.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"bms1_{DEMO_SN}",
                        "meter_list": [
                            [str(HIST_15D_CHARGE_BASE_ID + 1), "1000"],
                            [str(HIST_15D_DISCHARGE_BASE_ID + 1), "800"],
                        ],
                    }
                ]
            },
        }
    )
    _, attrs2 = _extract_history_publish(msgs)
    assert attrs2["days"][-2]["charge_kwh"] == 1.0
    assert attrs2["days"][-2]["discharge_kwh"] == 0.8

    # Fresh manager with only discharge (0 charge) reports efficiency_pct=None
    msgs_zero = []
    dm_zero = DiscoveryManager(lambda t, p, r: msgs_zero.append((t, p, r)))
    dm_zero.process_gateway_payload(
        {
            "cmd": "data_get",
            "gw_sn": DEMO_SN,
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"bms1_{DEMO_SN}",
                        "meter_list": [
                            [str(HIST_15D_CHARGE_BASE_ID + 0), "0"],
                            [str(HIST_15D_DISCHARGE_BASE_ID + 0), "-5"],
                        ],
                    }
                ]
            },
        }
    )
    _, attrs_zero = _extract_history_publish(msgs_zero)
    assert attrs_zero["efficiency_pct"] is None
    assert attrs_zero["today_discharge_kwh"] == 0.0
    assert attrs_zero["active_days"] == 0


def test_history_poll_payloads_use_explicit_meter_lists_no_wildcards():
    frames = build_history_poll_payloads(DEMO_SN)
    assert len(frames) == 2

    parsed = [json.loads(f) for f in frames]
    for p in parsed:
        assert p["cmd"] == "data_get"
        dev_list = p["info"]["dev_list"]
        assert len(dev_list) == 1
        assert dev_list[0]["dev_sn"] == f"bms1_{DEMO_SN}"
        meter_list = dev_list[0].get("meter_list")
        assert isinstance(meter_list, list) and len(meter_list) == HIST_15D_DAYS

    assert parsed[0]["info"]["dev_list"][0]["meter_list"] == POLL_HIST_15D_CHARGE_METERS
    assert parsed[1]["info"]["dev_list"][0]["meter_list"] == POLL_HIST_15D_DISCHARGE_METERS
    assert parsed[0]["info"]["dev_list"][0]["meter_list"][0] == str(HIST_15D_CHARGE_BASE_ID)
    assert parsed[0]["info"]["dev_list"][0]["meter_list"][-1] == str(HIST_15D_CHARGE_BASE_ID + HIST_15D_DAYS - 1)
    assert parsed[1]["info"]["dev_list"][0]["meter_list"][0] == str(HIST_15D_DISCHARGE_BASE_ID)
    assert parsed[1]["info"]["dev_list"][0]["meter_list"][-1] == str(HIST_15D_DISCHARGE_BASE_ID + HIST_15D_DAYS - 1)

    # Cell poll also has no wildcard entries
    cell_parsed = json.loads(build_cell_poll_payload(DEMO_SN))
    for dev in cell_parsed["info"]["dev_list"]:
        assert isinstance(dev.get("meter_list"), list) and len(dev["meter_list"]) > 0


def test_controller_history_polling_schedule_and_night_silence(tmp_path):
    published = []
    cfg = AppConfig(data_dir=str(tmp_path), gateway_sn=DEMO_SN)
    ctrl = JackeryController(cfg, lambda t, p, r: published.append((t, p, r)))

    # 1. Delayed initial history poll after login
    with patch("app.controller.time.monotonic", return_value=100.0):
        ctrl.mark_seen()
        ctrl.schedule_initial_poll(delay_s=2.0)
        assert ctrl._pending_history_poll_ts == 112.0

    published.clear()
    with patch("app.controller.time.monotonic", return_value=111.0):
        ctrl.tick()
        assert not any(str(HIST_15D_CHARGE_BASE_ID) in p for _, p, _ in published)

    with patch("app.controller.time.monotonic", return_value=112.5):
        ctrl._pending_initial_poll_ts = None
        ctrl._pending_cell_poll_ts = None
        ctrl.tick()
        assert any(str(HIST_15D_CHARGE_BASE_ID) in p for _, p, _ in published)
        assert any(str(HIST_15D_DISCHARGE_BASE_ID) in p for _, p, _ in published)

    # 2. Periodic refresh in slow mode after HISTORY_POLL_INTERVAL_S
    published.clear()
    with patch("app.controller.time.monotonic", return_value=112.5 + HISTORY_POLL_INTERVAL_S + 1.0):
        ctrl.tel.last_seen_ts = 112.5 + HISTORY_POLL_INTERVAL_S + 1.0
        ctrl.tick()
        assert any(str(HIST_15D_CHARGE_BASE_ID) in p for _, p, _ in published)
        assert any(str(HIST_15D_DISCHARGE_BASE_ID) in p for _, p, _ in published)

    # 3. Suppressed in night_silent mode
    published.clear()
    ctrl.st.ac_outlet_on = False
    ctrl.st.sun_below_horizon = True
    ctrl.st.last_history_poll_ts = 0.0
    ctrl._pending_history_poll_ts = 0.0
    with patch("app.controller.time.monotonic", return_value=5000.0):
        ctrl.tel.last_seen_ts = 5000.0
        ctrl.tick()
        assert not any(str(HIST_15D_CHARGE_BASE_ID) in p for _, p, _ in published)
        assert not any(str(HIST_15D_DISCHARGE_BASE_ID) in p for _, p, _ in published)

    # 4. Manual refresh_diag always fetches history immediately
    published.clear()
    ctrl.handle_control_command("refresh_diag", "PRESS")
    assert any(str(HIST_15D_CHARGE_BASE_ID) in p for _, p, _ in published)
    assert any(str(HIST_15D_DISCHARGE_BASE_ID) in p for _, p, _ in published)
