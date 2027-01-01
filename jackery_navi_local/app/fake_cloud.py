"""Local Fake-Cloud Handshake handler for 100% offline Jackery Navi 2000 operation.

Automatically answers login, time_request, device_report and alarm_report frames
from the Jackery whenever the optional Cloud Bridge is OFF or disconnected, and
yields immediately when the real Cloud Bridge is connected.
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from typing import Any, Callable, Dict

from .registers import (
    POLL_BMS_METERS,
    POLL_DIAG_BMS_CELL_METERS,
    POLL_EMS_METERS,
    POLL_FULL_BMS_METERS,
    POLL_FULL_EMS_METERS,
    POLL_FULL_PCS_METERS,
    POLL_HIST_15D_CHARGE_METERS,
    POLL_HIST_15D_DISCHARGE_METERS,
    POLL_PCS_METERS,
)

logger = logging.getLogger("jackery.fake_cloud")


def build_poll_payload(gw_sn: str, full: bool = False) -> str:
    now_ms = int(time.time() * 1000)
    return json.dumps(
        {
            "token": now_ms,
            "cmd": "data_get",
            "gw_sn": gw_sn,
            "timestamp": str(now_ms),
            "info": {
                "dev_list": [
                    {"dev_sn": f"pcs_{gw_sn}", "meter_list": POLL_FULL_PCS_METERS if full else POLL_PCS_METERS},
                    {"dev_sn": f"bms1_{gw_sn}", "meter_list": POLL_FULL_BMS_METERS if full else POLL_BMS_METERS},
                    {"dev_sn": f"stack_{gw_sn}"},
                    {"dev_sn": f"ems_{gw_sn}", "meter_list": POLL_FULL_EMS_METERS if full else POLL_EMS_METERS},
                ]
            },
        },
        separators=(",", ":"),
    )


def build_cell_poll_payload(gw_sn: str) -> str:
    """Build a dedicated lightweight data_get frame for 16S cell voltages, balancing & temps."""
    now_ms = int(time.time() * 1000)
    return json.dumps(
        {
            "token": now_ms,
            "cmd": "data_get",
            "gw_sn": gw_sn,
            "timestamp": str(now_ms),
            "info": {
                "dev_list": [
                    {"dev_sn": f"bms1_{gw_sn}", "meter_list": POLL_DIAG_BMS_CELL_METERS},
                ]
            },
        },
        separators=(",", ":"),
    )


def build_history_poll_payloads(gw_sn: str) -> list[str]:
    """Return two explicit 15-register data_get frames for hardware 15-day battery history."""
    return [
        build_single_get_payload(gw_sn, "bms1", POLL_HIST_15D_CHARGE_METERS),
        build_single_get_payload(gw_sn, "bms1", POLL_HIST_15D_DISCHARGE_METERS),
    ]


def build_diagnostics_poll_payload(gw_sn: str) -> list[str]:
    """Return compact split data_get frames covering full registers + 16S cell diagnostics."""
    return [build_poll_payload(gw_sn, full=True), build_cell_poll_payload(gw_sn)]


def build_single_get_payload(gw_sn: str, dev_prefix: str, meter_ids: list[str]) -> str:
    """Build a minimal targeted data_get frame for verifying or reading specific registers."""
    now_ms = int(time.time() * 1000)
    return json.dumps(
        {
            "token": now_ms,
            "cmd": "data_get",
            "gw_sn": gw_sn,
            "timestamp": str(now_ms),
            "info": {
                "dev_list": [
                    {"dev_sn": f"{dev_prefix}_{gw_sn}", "meter_list": [str(m) for m in meter_ids]},
                ]
            },
        },
        separators=(",", ":"),
    )


def build_data_set_payload(gw_sn: str, dev_prefix: str, meter_pairs: list[list[str]]) -> str:
    now_ms = int(time.time() * 1000)
    return json.dumps(
        {
            "cmd": "data_set",
            "gw_sn": gw_sn,
            "timestamp": str(now_ms),
            "token": str(now_ms),
            "info": {
                "dev_list": [
                    {
                        "dev_sn": f"{dev_prefix}_{gw_sn}",
                        "meter_list": meter_pairs,
                    }
                ]
            },
        },
        separators=(",", ":"),
    )


class FakeCloudHandshake:
    """Replies to gateway lifecycle commands when Cloud Bridge is offline."""

    def __init__(
        self,
        publish_fn: Callable[[str, str], None],
        is_cloud_connected_fn: Callable[[], bool],
    ):
        self.publish = publish_fn
        self.is_cloud_connected = is_cloud_connected_fn

    def handle_gateway_message(self, topic: str, payload: Dict[str, Any]) -> bool:
        """Process an uplink gateway message; returns True if a fake-cloud reply was sent."""
        if self.is_cloud_connected():
            return False

        cmd = payload.get("cmd")
        if cmd not in ("login", "time_request", "device_report", "alarm_report"):
            return False

        gw_sn = str(payload.get("gw_sn", ""))
        if not gw_sn:
            return False

        token = str(payload.get("token", 0))
        now_ms = str(int(time.time() * 1000))
        reply_topic = topic.replace("/gw/", "/cloud/", 1)

        if cmd == "login":
            reply = {
                "cmd": "login",
                "gw_sn": gw_sn,
                "timestamp": now_ms,
                "token": token,
                "info": {
                    "file_url": "https://prodeu-energymanagement-api.hello-tech.com:8000/iot-platform-open-api/upload",
                    "result": "0",
                    "reason": "0",
                },
            }
            self.publish(reply_topic, json.dumps(reply, separators=(",", ":")))
            parts = topic.split("/")
            if len(parts) >= 5 and parts[3] != "device":
                data_topic = f"v1/iot_gw/cloud/{parts[3]}/{gw_sn}"
                self.publish(data_topic, build_poll_payload(gw_sn))
            logger.info("Fake-Cloud answered login for %s", gw_sn)
            return True

        if cmd == "time_request":
            local_now = datetime.datetime.now().astimezone()
            tz_raw = local_now.strftime("UTC%z")
            tz_fmt = f"{tz_raw[:6]}:{tz_raw[6:]}" if len(tz_raw) == 8 else "UTC+00:00"
            reply = {
                "cmd": "time_request",
                "gw_sn": gw_sn,
                "timestamp": now_ms,
                "token": token,
                "info": {
                    "result": "0",
                    "reason": "0",
                    "time": now_ms,
                    "timezone": tz_fmt,
                },
            }
            self.publish(reply_topic, json.dumps(reply, separators=(",", ":")))
            logger.debug("Fake-Cloud answered time_request for %s (%s)", gw_sn, tz_fmt)
            return True

        if cmd == "alarm_report":
            logger.debug("Fake-Cloud ACK alarm_report for %s", gw_sn)

        # device_report / alarm_report ACK
        reply = {
            "cmd": cmd,
            "gw_sn": gw_sn,
            "timestamp": now_ms,
            "token": token,
            "info": {"result": "0", "reason": "0"},
        }
        self.publish(reply_topic, json.dumps(reply, separators=(",", ":")))
        return True
