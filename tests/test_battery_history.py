"""Unit tests for the rolling 15-day BMS battery history tracker."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "jackery_navi_local"))

from app.battery_history import (  # noqa: E402
    BMS_CHARGE_ENERGY_REG,
    BMS_DISCHARGE_ENERGY_REG,
    BatteryHistoryTracker,
)
from app.discovery import DiscoveryManager  # noqa: E402


class TestBatteryHistoryTracker(unittest.TestCase):
    def test_baseline_and_accumulation_across_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "battery_15d_history.json")
            tracker = BatteryHistoryTracker(storage_path=path, save_interval_s=0.0)

            d1 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
            # First reading only establishes baseline (zero Wh logged)
            self.assertTrue(tracker.update(BMS_CHARGE_ENERGY_REG, 350000, now=d1))
            self.assertTrue(tracker.update(BMS_DISCHARGE_ENERGY_REG, 323000, now=d1))

            state, attrs = tracker.build_payload(now=d1)
            self.assertEqual(state, "0.00")
            self.assertEqual(len(attrs["days"]), 15)
            self.assertEqual(attrs["days"][-1]["date"], "2026-12-30")
            self.assertEqual(attrs["days"][-1]["days_ago"], 0)
            self.assertEqual(attrs["days"][0]["days_ago"], 14)

            # Day 1 charge/discharge
            tracker.update(BMS_CHARGE_ENERGY_REG, 350800, now=d1)
            tracker.update(BMS_DISCHARGE_ENERGY_REG, 323600, now=d1)

            # Day 2 rollover
            d2 = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)
            tracker.update(BMS_CHARGE_ENERGY_REG, 351200, now=d2)
            tracker.update(BMS_DISCHARGE_ENERGY_REG, 323900, now=d2)
            tracker.save(force=True)

            # Reload from disk and verify persistence
            reloaded = BatteryHistoryTracker(storage_path=path, save_interval_s=0.0)
            state2, attrs2 = reloaded.build_payload(now=d2)
            self.assertEqual(state2, "0.90")
            self.assertEqual(attrs2["sum_charge_kwh"], 1.2)
            self.assertEqual(attrs2["sum_discharge_kwh"], 0.9)
            self.assertEqual(attrs2["efficiency_pct"], 75.0)
            self.assertEqual(attrs2["active_days"], 2)
            self.assertEqual(attrs2["today_charge_kwh"], 0.4)
            self.assertEqual(attrs2["today_discharge_kwh"], 0.3)
            self.assertEqual(attrs2["days"][-2]["charge_wh"], 800)
            self.assertEqual(attrs2["days"][-2]["discharge_wh"], 600)

    def test_guards_against_decrease_and_huge_jump(self) -> None:
        tracker = BatteryHistoryTracker(storage_path=None, max_step_wh=5000.0)
        t = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
        tracker.update(BMS_CHARGE_ENERGY_REG, 100000, now=t)
        tracker.update(BMS_CHARGE_ENERGY_REG, 100500, now=t)
        # Decrease resets baseline without lowering daily bucket
        tracker.update(BMS_CHARGE_ENERGY_REG, 99000, now=t)
        # Huge glitch jump is ignored and resets baseline
        tracker.update(BMS_CHARGE_ENERGY_REG, 200000, now=t)
        # Subsequent normal delta still accumulates cleanly
        tracker.update(BMS_CHARGE_ENERGY_REG, 200250, now=t)
        _, attrs = tracker.build_payload(now=t)
        self.assertEqual(attrs["days"][-1]["charge_wh"], 750)

    def test_discovery_publishes_battery_15d_history(self) -> None:
        published = []

        def pub(topic: str, payload: str, retain: bool = False) -> None:
            published.append((topic, payload, retain))

        with tempfile.TemporaryDirectory() as tmp:
            dm = DiscoveryManager(
                publish_fn=pub,
                history_path=os.path.join(tmp, "history.json"),
            )
            gw_sn = "HA2A16100063HH3"
            dm.process_gateway_payload(
                {
                    "cmd": "data_report",
                    "gw_sn": gw_sn,
                    "info": {
                        "dev_list": [
                            {
                                "dev_sn": f"{gw_sn}_BMS1",
                                "meter_list": [
                                    [BMS_CHARGE_ENERGY_REG, "350000"],
                                    [BMS_DISCHARGE_ENERGY_REG, "323000"],
                                ],
                            }
                        ]
                    },
                }
            )
            # Bypass 30s publish throttle for deterministic unit test
            dm._last_history_publish_ts = 0.0
            dm.process_gateway_payload(
                {
                    "cmd": "data_report",
                    "gw_sn": gw_sn,
                    "info": {
                        "dev_list": [
                            {
                                "dev_sn": f"{gw_sn}_BMS1",
                                "meter_list": [
                                    [BMS_CHARGE_ENERGY_REG, "350500"],
                                    [BMS_DISCHARGE_ENERGY_REG, "323400"],
                                ],
                            }
                        ]
                    },
                }
            )

            disc_topics = [t for t, _, _ in published if "battery_15d_history/config" in t]
            self.assertEqual(len(disc_topics), 1)
            disc_payload = json.loads(
                [p for t, p, _ in published if t == disc_topics[0]][0]
            )
            self.assertEqual(disc_payload["unique_id"], f"jackery_local_{gw_sn}_battery_15d_history")
            self.assertEqual(disc_payload["unit_of_measurement"], "kWh")
            self.assertEqual(disc_payload["device_class"], "energy")

            state_vals = [p for t, p, _ in published if t == f"jackery_local/{gw_sn}/diag/battery_15d_history"]
            self.assertEqual(state_vals[-1], "0.40")
            attr_vals = [json.loads(p) for t, p, _ in published if t == f"jackery_local/{gw_sn}/diag/battery_15d_history_attrs"]
            self.assertEqual(attr_vals[-1]["today_charge_kwh"], 0.5)
            self.assertEqual(attr_vals[-1]["today_discharge_kwh"], 0.4)
            self.assertEqual(len(attr_vals[-1]["days"]), 15)


if __name__ == "__main__":
    unittest.main()
