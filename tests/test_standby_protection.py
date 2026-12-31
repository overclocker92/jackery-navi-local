"""Unit tests for AC standby-disconnect LFP rebound & post-HA-restart tolerance."""

from app.config import AppConfig
from app.controller import JackeryController, STANDBY_SOC_TOLERANCE_PCT


def test_standby_disconnect_tolerates_lfp_rebound_and_post_restart(tmp_path):
    published = []
    outlet_calls = []

    cfg = AppConfig(
        data_dir=str(tmp_path),
        gateway_sn="TESTSN123456789",
        enable_controller=True,
        enable_standby_disconnect=True,
        ac_outlet_switch_entity="switch.jackery_ac",
    )
    ctrl = JackeryController(
        cfg,
        publish_fn=lambda t, p, r: published.append((t, p, r)),
        set_outlet_fn=lambda on: outlet_calls.append(on),
    )
    ctrl.st.soc_min = 10
    ctrl.st.ac_outlet_on = True
    ctrl.tel.last_seen_ts = 1000.0
    ctrl.tel.pv_w = 0.0
    ctrl.tel.ac_ist_w = 0.0

    # 1. SOC = 11% (+1% LFP rebound after HA restart) -> should disconnect after 300s idle
    ctrl.tel.soc = 11.0
    ctrl._check_standby_protection(1000.0)
    assert outlet_calls == []
    ctrl._check_standby_protection(1301.0)
    assert outlet_calls == [False]
    assert ctrl.st.disconnected_for_idle is True

    # 2. SOC = 13% (> soc_min + STANDBY_SOC_TOLERANCE_PCT) -> must NOT disconnect
    outlet_calls.clear()
    ctrl.st.ac_outlet_on = True
    ctrl.st.standby_idle_since = None
    ctrl.tel.soc = ctrl.st.soc_min + STANDBY_SOC_TOLERANCE_PCT + 1.0
    ctrl._check_standby_protection(2000.0)
    ctrl._check_standby_protection(2400.0)
    assert outlet_calls == []

    # 3. Reconnect at SOC >= soc_min + 6% (16%) after 120s
    ctrl.st.ac_outlet_on = False
    ctrl.tel.soc = 16.0
    ctrl._check_standby_protection(3000.0)
    assert outlet_calls == []
    ctrl._check_standby_protection(3121.0)
    assert outlet_calls == [True]
    assert ctrl.st.disconnected_for_idle is False
