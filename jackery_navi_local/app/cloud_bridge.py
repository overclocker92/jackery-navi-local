"""Toggleable, loop-free Jackery Cloud MQTT Bridge.

Resolves the real Jackery Cloud MQTT broker IP directly via an external DNS
server (e.g. 1.1.1.1) so traffic never loops back into the local 223.5.5.5:53
DNS responder.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

import paho.mqtt.client as mqtt

from .config import AppConfig
from .dns_responder import resolve_direct_a_record

logger = logging.getLogger("jackery.cloud_bridge")

API_BASE = "https://prodeu-energymanagement-api.hello-tech.com:8000/geneverse-iot-gateway"
LOGIN_PATH = "/geneverse-iot-home/v1/home/auth/login"
MQTT_CONFIG_V2 = "/geneverse-iot-home/v2/idc/config/mqttServer"
MQTT_CONFIG_V1 = "/geneverse-iot-home/v1/idc/config/mqttServer"


def derive_api_base(broker_host: str) -> str:
    """Derive the regional REST API base URL from the configured MQTT broker hostname."""
    host = broker_host.strip().lower()
    if host and "-mqtts." in host:
        api_host = host.replace("-mqtts.", "-api.", 1)
        return f"https://{api_host}:8000/geneverse-iot-gateway"
    return API_BASE


_OTA_CMD_KEYWORDS = ("ota", "upgrade", "firmware", "fw_update", "fw_upgrade", "rom_update", "flash")
_OTA_PAYLOAD_URL_MARKERS = ("ota_url", "upgrade_url", "firmware_url", "download_url", ".bin", ".img")


def is_ota_cloud_command(payload: str) -> tuple[bool, str]:
    """Detect Cloud -> Device MQTT downlink frames that attempt an OTA / firmware update."""
    lower_raw = payload.lower()
    cmd = ""
    try:
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            cmd = str(parsed.get("cmd", "")).strip().lower()
    except json.JSONDecodeError:
        parsed = None

    # Normal login ACK carries a log-upload file_url; never block standard login handshakes
    if cmd == "login":
        return False, ""

    for kw in _OTA_CMD_KEYWORDS:
        if kw in cmd:
            return True, f"cmd={cmd}"

    if "update" in cmd and any(m in lower_raw for m in ("http://", "https://", ".bin", "md5", "version", "download")):
        return True, f"cmd={cmd} with firmware payload"

    for marker in _OTA_PAYLOAD_URL_MARKERS:
        if marker in lower_raw:
            return True, f"payload contains '{marker}'"

    return False, ""


def _make_mqtt_client(client_id: str) -> mqtt.Client:
    if hasattr(mqtt, "CallbackAPIVersion"):
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
    return mqtt.Client(client_id=client_id, clean_session=True)


def _local_utc_offset() -> str:
    tz_raw = datetime.datetime.now().astimezone().strftime("UTC%z")
    return f"{tz_raw[:6]}:{tz_raw[6:]}" if len(tz_raw) == 8 else "UTC+00:00"


def build_cloud_subscription_topics(gw_sn: str, observed: Optional[list[str]] = None) -> list[str]:
    """Build EMQX-ACL-compatible device-scoped downlink topics (never global cloud/#)."""
    topics = [
        f"v1/iot_gw/cloud/+/{gw_sn}",
        f"v1/iot_gw/cloud/device/{gw_sn}",
        f"v1/iot_gw/cloud/data/{gw_sn}",
    ]
    for t in observed or []:
        cleaned = t.strip()
        if cleaned and "iot_gw/cloud/" in cleaned and gw_sn in cleaned and cleaned not in topics:
            topics.append(cleaned)
    return topics


def build_default_lwt_payload(gw_sn: str, status: str) -> bytes:
    return json.dumps({"gw_sn": gw_sn, "info": status}, separators=(",", ":")).encode("utf-8")


def build_default_login_frame(gw_sn: str) -> tuple[str, bytes]:
    now_ms = str(int(time.time() * 1000))
    payload = {
        "cmd": "login",
        "gw_sn": gw_sn,
        "token": "1",
        "timestamp": now_ms,
        "info": {
            "gw_type": "0",
            "timezone": _local_utc_offset(),
            "gw_name": f"ebms_{gw_sn}",
        },
    }
    return f"v1/iot_gw/gw/device/{gw_sn}", json.dumps(payload, separators=(",", ":")).encode("utf-8")


def refresh_handshake_payload(payload_bytes: bytes) -> bytes:
    """Update timestamp (and timezone if present) on a cached gateway handshake frame."""
    try:
        data = json.loads(payload_bytes.decode("utf-8", errors="ignore"))
        if isinstance(data, dict):
            data["timestamp"] = str(int(time.time() * 1000))
            info = data.get("info")
            if isinstance(info, dict) and "timezone" in info:
                info["timezone"] = _local_utc_offset()
            return json.dumps(data, separators=(",", ":")).encode("utf-8")
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    return payload_bytes


def _http_json(method: str, url: str, body: Optional[dict] = None, headers: Optional[dict] = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    hdrs.setdefault("Content-Type", "application/json;charset=UTF-8")
    hdrs.setdefault("userend", "HOME")
    hdrs.setdefault("x-app-version", "home_android_v2.10.22")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    # Full TLS certificate + hostname verification for credential-bearing REST requests
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"error": raw[:200]}
        return e.code, parsed


def fetch_rest_mqtt_credentials(
    email: str,
    password: str,
    api_base: str = API_BASE,
) -> Optional[Dict[str, str]]:
    """Optional REST login against Jackery Cloud to obtain device-level MQTT credentials."""
    if not email or not password:
        return None
    base = api_base.rstrip("/")
    try:
        status, resp = _http_json(
            "POST",
            f"{base}{LOGIN_PATH}",
            body={
                "encrypted": False,
                "userEnd": "HOME",
                "userType": "2",
                "account": email,
                "password": password,
                "phoneUid": "ha-jackery-local-app",
                "loginType": 1,
                "rememberMe": False,
                "clientType": "APP",
            },
        )
        if status != 200:
            logger.warning("Jackery REST login returned HTTP %d", status)
            return None
        token = resp.get("accessToken") or resp.get("data", {}).get("accessToken") or resp.get("result", {}).get("accessToken")
        if not token:
            return None

        auth = {"Authorization": f"Bearer {token}"}
        for path in (MQTT_CONFIG_V2, MQTT_CONFIG_V1):
            st, cfg_resp = _http_json("GET", f"{base}{path}", headers=auth)
            if st == 200:
                d = cfg_resp.get("data") or cfg_resp.get("result") or cfg_resp
                if isinstance(d, dict) and d.get("mqttServer"):
                    return {
                        "host": str(d["mqttServer"]),
                        "port": str(d.get("mqttPort", 8883)),
                        "username": str(d.get("mqttUserName", "")),
                        "password": str(d.get("mqttPassword", "")),
                    }
    except Exception as e:
        logger.warning("REST credential fetch failed: %s", e)
    return None


class CloudBridge:
    """Optional bidirectional MQTT bridge to Jackery Cloud with live HA toggle."""

    def __init__(
        self,
        config: AppConfig,
        publish_local_fn: Callable[[str, str, bool], None],
        is_device_online_fn: Optional[Callable[[], bool]] = None,
    ):
        self.cfg = config
        self.publish_local = publish_local_fn
        self.is_device_online_fn = is_device_online_fn
        self.lock = threading.RLock()
        self.stop_event = threading.Event()

        self.gw_sn: str = config.gateway_sn
        self.gw_pw: str = config.gateway_password
        self._state_file = os.path.join(config.data_dir, ".cloud_bridge_enabled")

        self.enabled: bool = self._load_persisted_enabled()
        self.connected: bool = False
        self.connecting: bool = False
        self.remote_client: Optional[mqtt.Client] = None
        self.action_seq: int = 0
        self.last_error: str = ""
        self.mode_label: str = "fallback"
        self.msg_uplink: int = 0
        self.msg_downlink: int = 0
        self.msg_ota_blocked: int = 0
        self.last_activity: str = ""
        self._last_status_publish_ts: float = 0.0
        self._downlink_data_get_logged: int = 0
        self._last_downlink_sig: tuple[str, bytes] = ("", b"")
        self._last_downlink_ts: float = 0.0

        # Cached genuine firmware metadata & handshake frames for clean Cloud online replay
        self._will_topic: Optional[str] = None
        self._will_message: Optional[bytes] = None
        self._observed_sub_topics: list[str] = []
        self._subscribed_cloud_topics: set[str] = set()
        self._last_lwt_online: Optional[tuple[str, bytes]] = None
        self._last_login_frame: Optional[tuple[str, bytes]] = None
        self._last_device_report_frame: Optional[tuple[str, bytes]] = None

    def _load_persisted_enabled(self) -> bool:
        try:
            if os.path.isfile(self._state_file):
                with open(self._state_file, encoding="utf-8") as f:
                    return f.read().strip().upper() in ("ON", "1", "TRUE")
        except OSError:
            pass
        return self.cfg.cloud_bridge_default

    def _save_persisted_enabled(self, enabled: bool) -> None:
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            with open(self._state_file, "w", encoding="utf-8") as f:
                f.write("ON\n" if enabled else "OFF\n")
        except OSError:
            pass

    def update_device_credentials(self, gw_sn: str, gw_pw: str) -> None:
        with self.lock:
            changed = (gw_sn and gw_sn != self.gw_sn) or (gw_pw and gw_pw != self.gw_pw)
            if gw_sn:
                self.gw_sn = gw_sn
            if gw_pw:
                self.gw_pw = gw_pw
        if changed:
            self.publish_status()
            if self.enabled and not self.connected and not self.connecting:
                self.set_enabled(True)

    def update_device_mqtt_meta(
        self,
        will_topic: Optional[str] = None,
        will_message: Optional[bytes] = None,
        sub_topics: Optional[list[str]] = None,
    ) -> None:
        """Record genuine Jackery firmware Will & SUBSCRIBE topics captured by TLS proxy."""
        new_cloud_subs: list[str] = []
        with self.lock:
            if will_topic:
                self._will_topic = will_topic
            if will_message is not None:
                self._will_message = will_message
            for t in sub_topics or []:
                cleaned = t.strip()
                if cleaned and cleaned not in self._observed_sub_topics:
                    self._observed_sub_topics.append(cleaned)
                    if (
                        "iot_gw/cloud/" in cleaned
                        and (not self.gw_sn or self.gw_sn in cleaned)
                        and cleaned not in self._subscribed_cloud_topics
                    ):
                        new_cloud_subs.append(cleaned)
            rc = self.remote_client if (self.enabled and self.connected) else None
        if rc is not None and new_cloud_subs:
            for topic in new_cloud_subs:
                try:
                    rc.subscribe(topic)
                    with self.lock:
                        self._subscribed_cloud_topics.add(topic)
                    logger.info("Cloud Bridge dynamically subscribed to firmware topic: %s", topic)
                except Exception:
                    pass

    def remember_uplink(self, topic: str, payload_bytes: bytes) -> None:
        """Cache genuine gateway online/login/device_report frames even while Cloud Bridge is OFF."""
        try:
            data = json.loads(payload_bytes.decode("utf-8", errors="ignore"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return

        with self.lock:
            if "iot_gw/gw_lwt/" in topic:
                if str(data.get("info", "")).lower() == "online":
                    self._last_lwt_online = (topic, payload_bytes)
                return
            if "iot_gw/gw/" in topic:
                cmd = str(data.get("cmd", ""))
                if cmd == "login":
                    self._last_login_frame = (topic, payload_bytes)
                elif cmd == "device_report":
                    self._last_device_report_frame = (topic, payload_bytes)

    def _maybe_publish_status(self, min_interval_s: float = 5.0, force: bool = False) -> None:
        now = time.monotonic()
        with self.lock:
            if not force and (now - self._last_status_publish_ts) < min_interval_s:
                return
            self._last_status_publish_ts = now
        self.publish_status()

    def _publish_online_handshake(self, client: mqtt.Client, gw_sn: str) -> None:
        """Announce the locally-connected Jackery as online to Jackery Cloud on connect."""
        if self.is_device_online_fn is not None:
            try:
                if not self.is_device_online_fn():
                    logger.info("Jackery currently offline (Deep Standby) — deferring Cloud online handshake until wake")
                    return
            except Exception:
                pass

        with self.lock:
            lwt_online = self._last_lwt_online
            login_frame = self._last_login_frame
            dev_report = self._last_device_report_frame

        frames: list[tuple[str, bytes, str]] = []
        if lwt_online:
            frames.append((lwt_online[0], lwt_online[1], "gw_lwt=online"))
        else:
            frames.append((f"v1/iot_gw/gw_lwt/{gw_sn}", build_default_lwt_payload(gw_sn, "online"), "gw_lwt=online"))

        if login_frame:
            frames.append((login_frame[0], refresh_handshake_payload(login_frame[1]), "login(cached)"))
        else:
            lt, lp = build_default_login_frame(gw_sn)
            frames.append((lt, lp, "login(synth)"))

        if dev_report:
            frames.append((dev_report[0], refresh_handshake_payload(dev_report[1]), "device_report"))

        sent_labels: list[str] = []
        for topic, payload_bytes, label in frames:
            try:
                client.publish(topic, payload_bytes, qos=0)
                sent_labels.append(label)
            except Exception as e:
                logger.warning("Cloud online handshake publish failed (%s): %s", label, e)

        if sent_labels:
            with self.lock:
                self.msg_uplink += len(sent_labels)
                self.last_activity = datetime.datetime.now().strftime("%H:%M:%S")
            logger.info("Sent Cloud online handshake for %s (%s)", gw_sn, " + ".join(sent_labels))

    def is_connected(self) -> bool:
        with self.lock:
            return self.enabled and self.connected and self.remote_client is not None

    def publish_status(self) -> None:
        with self.lock:
            gw_sn = self.gw_sn
            enabled = self.enabled
            connected = self.connected
            connecting = self.connecting
            err = self.last_error
            mode = self.mode_label
            up = self.msg_uplink
            down = self.msg_downlink
            ota_blocked = self.msg_ota_blocked
            last_act = self.last_activity
        if not gw_sn:
            return

        if not enabled:
            status_txt = "Getrennt (100% Lokal)"
        elif connected:
            status_txt = f"Verbunden ({'REST' if mode == 'rest' else 'Gateway'})"
        elif connecting:
            status_txt = "Verbinde..."
        elif err:
            status_txt = f"Fehler ({err[:40]})"
        else:
            status_txt = "Getrennt (Reconnect...)"

        with self.lock:
            self._last_status_publish_ts = time.monotonic()
        base = f"jackery_local/{gw_sn}"
        self.publish_local(f"{base}/ctrl/cloud_bridge/state", "ON" if enabled else "OFF", True)
        self.publish_local(f"{base}/diag/cloud_connected", "ON" if connected else "OFF", True)
        self.publish_local(f"{base}/diag/cloud_status", status_txt, True)
        self.publish_local(
            f"{base}/diag/cloud_attributes",
            json.dumps(
                {
                    "mode": mode,
                    "msg_uplink": up,
                    "msg_downlink": down,
                    "msg_ota_blocked": ota_blocked,
                    "block_cloud_ota": self.cfg.block_cloud_ota,
                    "last_activity": last_act,
                    "last_error": err,
                },
                separators=(",", ":"),
            ),
            False,
        )

    def _teardown_remote(self, publish_offline: bool = False) -> None:
        with self.lock:
            rc = self.remote_client
            was_connected = self.connected
            gw_sn = self.gw_sn
            will_t = self._will_topic or (f"v1/iot_gw/gw_lwt/{gw_sn}" if gw_sn else "")
            will_m = self._will_message or (build_default_lwt_payload(gw_sn, "offline") if gw_sn else b"")
            self.remote_client = None
            self.connected = False
            self.connecting = False
            self._subscribed_cloud_topics.clear()
        if rc is not None:
            if publish_offline and was_connected and will_t and will_m:
                try:
                    rc.publish(will_t, will_m, qos=0)
                    time.sleep(0.05)
                except Exception:
                    pass
            try:
                rc.disconnect()
                rc.loop_stop()
            except Exception:
                pass

    def set_enabled(self, enabled: bool) -> None:
        with self.lock:
            self.enabled = enabled
            self.action_seq += 1
            seq = self.action_seq
            if not enabled:
                self.last_error = ""
        self._save_persisted_enabled(enabled)

        if not enabled:
            self._teardown_remote(publish_offline=True)
            self.publish_status()
            logger.info("Cloud Bridge OFF — 100%% local mode active")
            return

        with self.lock:
            if self.connected and self.remote_client is not None:
                self.publish_status()
                return
            self.connecting = True
            self.last_error = ""
        self.publish_status()
        threading.Thread(target=self._connect_worker, args=(seq,), daemon=True).start()

    def _connect_worker(self, seq: int) -> None:
        self._teardown_remote()
        with self.lock:
            if not self.enabled or seq != self.action_seq:
                return
            gw_sn = self.gw_sn
            gw_pw = self.gw_pw

        if not gw_sn:
            with self.lock:
                self.connecting = False
                self.last_error = "Warte auf Jackery-Gerät"
            self.publish_status()
            return

        broker_host = self.cfg.cloud_broker_host
        broker_port = self.cfg.cloud_broker_port
        username = gw_sn
        password = gw_pw
        mode_label = "fallback"

        rest_creds = fetch_rest_mqtt_credentials(
            self.cfg.jackery_email,
            self.cfg.jackery_password,
            api_base=derive_api_base(broker_host),
        )
        if rest_creds and rest_creds.get("username") and rest_creds.get("password"):
            broker_host = rest_creds.get("host", broker_host)
            broker_port = int(rest_creds.get("port", broker_port))
            username = rest_creds["username"]
            password = rest_creds["password"]
            mode_label = "rest"

        # Resolve real cloud IP directly via external DNS (e.g. 1.1.1.1) so we NEVER hit our local 223.5.5.5 responder
        connect_ip = resolve_direct_a_record(broker_host, dns_server=self.cfg.dns_upstream) or broker_host
        logger.info("Cloud Bridge connecting to %s (%s:%d, mode=%s)...", broker_host, connect_ip, broker_port, mode_label)

        with self.lock:
            will_t = self._will_topic or f"v1/iot_gw/gw_lwt/{gw_sn}"
            will_m = self._will_message or build_default_lwt_payload(gw_sn, "offline")

        rc = _make_mqtt_client(client_id=gw_sn)
        rc.username_pw_set(username, password)
        rc.will_set(will_t, will_m, qos=0, retain=False)
        if self.cfg.cloud_mqtt_verify_tls:
            rc.tls_set(cert_reqs=ssl.CERT_REQUIRED)
            if connect_ip != broker_host:
                rc.tls_insecure_set(True)
        else:
            logger.info("Cloud MQTT TLS certificate verification disabled (cloud_mqtt_verify_tls=false)")
            rc.tls_set(cert_reqs=ssl.CERT_NONE)
            rc.tls_insecure_set(True)
        rc.reconnect_delay_set(min_delay=3, max_delay=30)

        def _on_connect(client: mqtt.Client, _u: Any, _f: Any, rc_code: Any, *_a: Any) -> None:
            code = rc_code.value if hasattr(rc_code, "value") else rc_code
            with self.lock:
                if not self.enabled or self.remote_client is not client:
                    return
                self.connecting = False
                if code == 0:
                    self.connected = True
                    self.mode_label = mode_label
                    self.last_error = ""
                    self._downlink_data_get_logged = 0
                    current_observed = list(self._observed_sub_topics)
                else:
                    self.connected = False
                    self.last_error = f"MQTT rc={code}"
                    current_observed = []
            if code == 0:
                sub_list = build_cloud_subscription_topics(gw_sn, current_observed)
                for topic in sub_list:
                    client.subscribe(topic)
                with self.lock:
                    self._subscribed_cloud_topics = set(sub_list)
                logger.info(
                    "Cloud Bridge connected (%s:%d) — subscribed %s",
                    connect_ip,
                    broker_port,
                    sub_list,
                )
                self._publish_online_handshake(client, gw_sn)
            self.publish_status()

        def _on_subscribe(_client: mqtt.Client, _u: Any, mid: int, *args: Any) -> None:
            grants = args[0] if args else []
            summary = [str(g) for g in grants] if isinstance(grants, (list, tuple)) else [str(grants)]
            logger.info("Cloud Bridge SUBACK mid=%s granted=%s", mid, summary)

        def _on_disconnect(client: mqtt.Client, _u: Any, *args: Any) -> None:
            rc_obj = args[1] if len(args) >= 2 else (args[0] if args else 0)
            code = rc_obj.value if hasattr(rc_obj, "value") else rc_obj
            with self.lock:
                if self.remote_client is not client:
                    return
                self.connected = False
                if self.enabled and code != 0:
                    self.last_error = f"Disconnect rc={code}"
            self.publish_status()

        def _on_message(_client: mqtt.Client, _u: Any, msg: mqtt.MQTTMessage) -> None:
            if "iot_gw/cloud/" not in msg.topic:
                return
            payload = msg.payload.decode("utf-8", errors="ignore")
            if not payload.strip():
                return
            now = time.monotonic()
            sig = (msg.topic, bytes(msg.payload))
            with self.lock:
                if sig == self._last_downlink_sig and (now - self._last_downlink_ts) < 0.5:
                    return
                self._last_downlink_sig = sig
                self._last_downlink_ts = now
            cmd = ""
            try:
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    cmd = str(parsed.get("cmd", ""))
            except json.JSONDecodeError:
                pass
            if self.cfg.block_cloud_ota:
                blocked, reason = is_ota_cloud_command(payload)
                if blocked:
                    with self.lock:
                        self.msg_ota_blocked += 1
                    logger.warning(
                        "Blocked Cloud -> Jackery OTA/firmware downlink (%s): topic=%s cmd=%s",
                        reason,
                        msg.topic,
                        cmd or "?",
                    )
                    self._maybe_publish_status(force=True)
                    return
            with self.lock:
                self.msg_downlink += 1
                down_count = self.msg_downlink
                self.last_activity = datetime.datetime.now().strftime("%H:%M:%S")
                log_this = cmd != "data_get" or self._downlink_data_get_logged < 3
                if cmd == "data_get" and log_this:
                    self._downlink_data_get_logged += 1
            if log_this:
                logger.info("Cloud -> Jackery downlink: %s (cmd=%s)", msg.topic, cmd or "?")
            else:
                logger.debug("Cloud -> Jackery downlink: %s (cmd=%s)", msg.topic, cmd)
            self.publish_local(msg.topic, payload, False)
            self._maybe_publish_status(force=(down_count == 1))

        rc.on_connect = _on_connect
        rc.on_subscribe = _on_subscribe
        rc.on_disconnect = _on_disconnect
        rc.on_message = _on_message

        with self.lock:
            if not self.enabled or seq != self.action_seq:
                self.connecting = False
                self.publish_status()
                return
            self.remote_client = rc

        try:
            rc.connect(connect_ip, broker_port, keepalive=60)
            rc.loop_start()
        except Exception as e:
            logger.warning("Cloud Bridge connect failed: %s", e)
            with self.lock:
                if self.remote_client is rc:
                    self.remote_client = None
                    self.connected = False
                    self.connecting = False
                    self.last_error = str(e)[:80]
            self.publish_status()

    def forward_uplink(self, topic: str, payload_bytes: bytes, qos: int = 0) -> None:
        """Forward Jackery -> Cloud uplink messages (directionally isolated, loop-free)."""
        if "iot_gw/gw/" not in topic and "iot_gw/gw_lwt/" not in topic:
            return
        with self.lock:
            rc = self.remote_client
            active = self.enabled and self.connected and rc is not None
            gw_sn = self.gw_sn
        if not active or rc is None or (gw_sn and gw_sn not in topic):
            return
        rc.publish(topic, payload_bytes, qos=qos)
        with self.lock:
            self.msg_uplink += 1
            up_count = self.msg_uplink
            self.last_activity = datetime.datetime.now().strftime("%H:%M:%S")
        self._maybe_publish_status(force=(up_count == 1))

    def stop(self) -> None:
        self.stop_event.set()
        self._teardown_remote(publish_offline=True)
