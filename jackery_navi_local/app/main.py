"""Main orchestrator for Jackery Navi 2000 Local Home Assistant App."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from typing import Any, Optional, Set

import paho.mqtt.client as mqtt

from . import __version__
from .cloud_bridge import CloudBridge
from .config import AppConfig, load_config
from .controller import JackeryController
from .discovery import AVAILABILITY_TOPIC, DiscoveryManager
from .dns_responder import LoopbackDNSResponder
from .fake_cloud import FakeCloudHandshake
from .ha_client import HomeAssistantClient
from .setup_wizard import SetupWizardServer, config_to_options_dict
from .tls_mqtt_proxy import TlsMqttProxy

logger = logging.getLogger("jackery.main")


def _make_mqtt_client(client_id: str) -> mqtt.Client:
    if hasattr(mqtt, "CallbackAPIVersion"):
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
    return mqtt.Client(client_id=client_id, clean_session=True)


class JackeryLocalApp:
    def __init__(self, config: AppConfig):
        self.cfg = config
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.stop_event = asyncio.Event()
        self._bg_tasks: Set[asyncio.Task[Any]] = set()

        self._load_persisted_device()

        self.mqtt_client = _make_mqtt_client("jackery_navi_local_app")
        if self.cfg.mqtt_user:
            self.mqtt_client.username_pw_set(self.cfg.mqtt_user, self.cfg.mqtt_password)
        # Static app-wide LWT works reliably from millisecond 0 (even before first device pairing)
        self.mqtt_client.will_set(AVAILABILITY_TOPIC, "offline", qos=0, retain=True)
        self.mqtt_client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.mqtt_client.on_connect = self._on_mqtt_connect
        self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
        self.mqtt_client.on_message = self._on_mqtt_message
        self._mqtt_connected = False
        self._dns_error = ""
        self._tls_error = ""
        self._resolved_ha_ip = ""

        self.discovery = DiscoveryManager(
            publish_fn=self._publish_local,
            discovery_prefix=self.cfg.discovery_prefix,
            device_name=self.cfg.device_name,
            publish_unknown=self.cfg.publish_unknown_registers,
            enable_controller=self.cfg.enable_controller,
            max_ac_limit_w=self.cfg.max_ac_limit_w,
            history_path=os.path.join(self.cfg.data_dir, "battery_15d_history.json"),
        )
        self.controller = JackeryController(
            config=self.cfg,
            publish_fn=self._publish_local,
            set_outlet_fn=self._set_ac_outlet_async,
        )
        self.cloud_bridge = CloudBridge(
            config=self.cfg,
            publish_local_fn=self._publish_local,
            is_device_online_fn=self._is_physical_device_online,
        )
        self.fake_cloud = FakeCloudHandshake(
            publish_fn=lambda topic, payload: self._publish_local(topic, payload, False),
            is_cloud_connected_fn=self.cloud_bridge.is_connected,
        )

        watched = {"sun.sun"}
        if self.cfg.smart_meter_entity:
            watched.add(self.cfg.smart_meter_entity)
        if self.cfg.ac_outlet_switch_entity:
            watched.add(self.cfg.ac_outlet_switch_entity)

        self.ha_client = HomeAssistantClient(
            token=self.cfg.supervisor_token,
            api_url=self.cfg.ha_api_url,
            ws_url=self.cfg.ha_ws_url,
            watched_entities=watched,
            on_state_change=self._on_ha_state_change,
            on_connected=self._on_ha_connected,
            supervisor_socket=self.cfg.supervisor_socket,
        )

        self.dns_responder: Optional[LoopbackDNSResponder] = None
        self.tls_proxy: Optional[TlsMqttProxy] = None
        self.setup_wizard = SetupWizardServer(
            get_status_fn=self._get_wizard_status,
            get_config_fn=lambda: self.cfg,
            list_entities_fn=self.ha_client.list_entities,
            save_options_fn=self.ha_client.save_self_options,
            restart_self_fn=self.ha_client.restart_self,
            reset_tofu_lock_fn=self._reset_tofu_lock,
            listen_port=8099,
        )

    def _load_persisted_device(self) -> None:
        path = os.path.join(self.cfg.data_dir, "discovered_device.json")
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not self.cfg.gateway_sn and data.get("gw_sn"):
                self.cfg.gateway_sn = str(data["gw_sn"])
            if not self.cfg.gateway_password and data.get("gateway_pw"):
                self.cfg.gateway_password = str(data["gateway_pw"])
        except (OSError, json.JSONDecodeError):
            pass

    def _reset_tofu_lock(self) -> bool:
        if self.tls_proxy is not None:
            return self.tls_proxy.reset_paired_device()
        path = os.path.join(self.cfg.data_dir, "discovered_device.json")
        if os.path.isfile(path):
            try:
                os.remove(path)
                return True
            except OSError:
                return False
        return True

    def _get_wizard_status(self) -> dict[str, Any]:
        dns_status = (
            self.dns_responder.get_status()
            if self.dns_responder is not None
            else {
                "running": False,
                "bind_ip": self.cfg.dns_bind_ip,
                "port": self.cfg.dns_port,
                "target_ip": self._resolved_ha_ip or self.cfg.resolve_ha_ip(),
                "intercept_count": 0,
                "forward_count": 0,
                "last_intercept_domain": "",
                "last_client_ip": "",
            }
        )
        dns_status["enabled"] = self.cfg.dns_interception_enabled
        dns_status["error"] = self._dns_error

        tls_status = (
            self.tls_proxy.get_status()
            if self.tls_proxy is not None
            else {
                "running": False,
                "listen_port": self.cfg.tls_listen_port,
                "active_sessions": 0,
                "locked_sn": self.cfg.gateway_sn,
                "last_peer_ip": "",
                "allowed_device_ip": self.cfg.allowed_device_ip,
            }
        )
        tls_status["enabled"] = self.cfg.tls_proxy_enabled
        tls_status["error"] = self._tls_error

        return {
            "detected_ha_ip": self._resolved_ha_ip or self.cfg.resolve_ha_ip(),
            "ha_api_enabled": self.ha_client.enabled,
            "mqtt": {
                "connected": self._mqtt_connected,
                "host": self.cfg.mqtt_host,
                "port": self.cfg.mqtt_port,
            },
            "dns": dns_status,
            "tls": tls_status,
            "device": {
                "online": self._is_physical_device_online(),
                "gw_sn": self.controller.gw_sn or self.cfg.gateway_sn,
                "soc": self.controller.tel.soc,
                "pv_w": round(self.controller.tel.pv_w, 1),
                "ac_ist_w": round(self.controller.tel.ac_ist_w, 1),
                "mode": self.controller.st.mode,
            },
            "cloud": {
                "enabled": self.cloud_bridge.enabled,
                "connected": self.cloud_bridge.connected,
                "broker_host": self.cfg.cloud_broker_host,
            },
            "options": config_to_options_dict(self.cfg, mask_password=True),
            "has_jackery_password": bool(self.cfg.jackery_password),
        }

    def _is_physical_device_online(self) -> bool:
        if self.tls_proxy is not None and self.tls_proxy.has_active_session():
            return True
        return self.controller.is_device_online()

    def _publish_local(self, topic: str, payload: str, retain: bool = False) -> None:
        self.mqtt_client.publish(topic, payload, qos=0, retain=retain)

    def _set_ac_outlet_async(self, turn_on: bool) -> None:
        if not self.cfg.ac_outlet_switch_entity or not self.loop:
            return
        service = "turn_on" if turn_on else "turn_off"
        coro = self.ha_client.call_service("switch", service, {"entity_id": self.cfg.ac_outlet_switch_entity})
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            task = self.loop.create_task(coro)
            self._bg_tasks.add(task)
            task.add_done_callback(self._on_bg_task_done)
        else:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            fut.add_done_callback(self._on_bg_future_done)

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning("Background HA service call failed: %s", exc)

    @staticmethod
    def _on_bg_future_done(fut: Any) -> None:
        if not fut.cancelled():
            exc = fut.exception()
            if exc is not None:
                logger.warning("Cross-thread HA service call failed: %s", exc)

    def _on_device_discovered(self, gw_sn: str, gw_pw: str) -> None:
        if gw_sn:
            self.cfg.gateway_sn = gw_sn
        if gw_pw:
            self.cfg.gateway_password = gw_pw
        self.controller.set_device_identity(gw_sn)
        self.discovery.publish_control_entities(gw_sn)
        self.discovery.maybe_publish_battery_15d_history(gw_sn)
        self.controller.publish_control_states()
        self.cloud_bridge.update_device_credentials(gw_sn, gw_pw)

    async def _on_ha_state_change(self, entity_id: str, state: str) -> None:
        self.controller.on_ha_state_change(entity_id, state)

    async def _on_ha_connected(self) -> None:
        # Clear sensor dedup cache so unchanged non-retained live metrics re-publish after HA restarts
        self.discovery.clear_value_cache()
        self.controller.publish_control_states()
        self.cloud_bridge.publish_status()
        self.controller.on_ha_connected()

    def _on_mqtt_connect(self, _client: mqtt.Client, _u: Any, _f: Any, rc: Any, *_a: Any) -> None:
        """Paho network-thread callback -> dispatches onto asyncio event loop for thread-safety."""
        code = rc.value if hasattr(rc, "value") else rc
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._handle_mqtt_connect, code)
        else:
            self._handle_mqtt_connect(code)

    def _on_mqtt_disconnect(self, _client: mqtt.Client, _u: Any, *_a: Any) -> None:
        self._mqtt_connected = False

    def _handle_mqtt_connect(self, code: int) -> None:
        if code != 0:
            self._mqtt_connected = False
            logger.error("Local Mosquitto connect failed (rc=%s)", code)
            return
        self._mqtt_connected = True
        logger.info("Connected to local Mosquitto (%s:%d)", self.cfg.mqtt_host, self.cfg.mqtt_port)
        self.discovery.reset_cache()
        self._publish_local(AVAILABILITY_TOPIC, "online", True)
        self.mqtt_client.subscribe("v1/iot_gw/gw/#")
        self.mqtt_client.subscribe("v1/iot_gw/gw_lwt/#")
        self.mqtt_client.subscribe("jackery_local/+/ctrl/+/set")
        if self.cfg.gateway_sn:
            self._on_device_discovered(self.cfg.gateway_sn, self.cfg.gateway_password)

    def _on_mqtt_message(self, _client: mqtt.Client, _u: Any, msg: mqtt.MQTTMessage) -> None:
        """Paho network-thread callback -> dispatches onto asyncio event loop for thread-safety."""
        topic = msg.topic
        payload_bytes = bytes(msg.payload)
        qos = int(msg.qos)
        retain = bool(msg.retain)
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._handle_mqtt_message, topic, payload_bytes, qos, retain)
        else:
            self._handle_mqtt_message(topic, payload_bytes, qos, retain)

    def _handle_mqtt_message(self, topic: str, payload_bytes: bytes, qos: int, retain: bool = False) -> None:
        text = payload_bytes.decode("utf-8", errors="ignore")

        # 1. HA Control Commands: jackery_local/<gw_sn>/ctrl/<name>/set
        if topic.startswith("jackery_local/") and topic.endswith("/set"):
            parts = topic.split("/")
            if len(parts) == 5 and parts[2] == "ctrl":
                ctrl = parts[3]
                if ctrl == "cloud_bridge":
                    self.cloud_bridge.set_enabled(text.strip().upper() in ("ON", "1", "TRUE"))
                else:
                    self.controller.handle_control_command(ctrl, text)
            return

        # 2. Uplink from Jackery Gateway: v1/iot_gw/gw/... or v1/iot_gw/gw_lwt/...
        if "iot_gw/gw/" in topic or "iot_gw/gw_lwt/" in topic:
            # Ignore stale broker-retained replays on subscribe (prevents false device_online=ON after restart)
            if retain:
                return

            self.cloud_bridge.remember_uplink(topic, payload_bytes)
            self.cloud_bridge.forward_uplink(topic, payload_bytes, qos=qos)

            # Gateway LWT carries BOTH {"info":"online"} (on connect) and {"info":"offline"} (on disconnect)
            if "iot_gw/gw_lwt/" in topic:
                lwt_info = ""
                try:
                    lwt_data = json.loads(text)
                    if isinstance(lwt_data, dict):
                        lwt_info = str(lwt_data.get("info", "")).lower()
                except json.JSONDecodeError:
                    pass
                if lwt_info == "online":
                    self.controller.mark_seen()
                else:
                    self.controller.mark_offline()
                return

            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                return
            if not isinstance(payload, dict):
                return

            gw_sn = str(payload.get("gw_sn", ""))
            parts = topic.split("/")
            prod_key = parts[3] if len(parts) >= 5 else None
            if gw_sn:
                self.controller.set_device_identity(gw_sn, prod_key)
                self.controller.mark_seen()
                self.cloud_bridge.update_device_credentials(gw_sn, self.cfg.gateway_password)

            if self.cfg.enable_fake_cloud:
                self.fake_cloud.handle_gateway_message(topic, payload)
            if payload.get("cmd") == "login":
                self.controller.schedule_initial_poll(delay_s=2.0)
            updates = self.discovery.process_gateway_payload(payload)
            if updates:
                self.controller.on_telemetry(updates)

    def _connect_local_mqtt(self) -> None:
        hosts = [self.cfg.mqtt_host]
        if self.cfg.mqtt_host != "127.0.0.1":
            hosts.append("127.0.0.1")

        for host in hosts:
            try:
                self.mqtt_client.connect(host, self.cfg.mqtt_port, keepalive=60)
                self.cfg.mqtt_host = host
                self.mqtt_client.loop_start()
                return
            except OSError as e:
                logger.warning("Local Mosquitto at %s:%d unavailable (%s)", host, self.cfg.mqtt_port, e)
        raise ConnectionError(f"Could not connect to Mosquitto on {hosts}:{self.cfg.mqtt_port}")

    async def _tick_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.controller.tick()
                if self.controller.gw_sn:
                    self.discovery.maybe_publish_battery_15d_history(self.controller.gw_sn)
            except Exception as e:
                logger.exception("Controller tick error: %s", e)
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        ha_ip = self.cfg.resolve_ha_ip()
        self._resolved_ha_ip = ha_ip

        logger.info("========================================================")
        logger.info("  Jackery Navi 2000 Local v%s", __version__)
        logger.info("  HA Host IP: %s | DNS: %s | TLS Proxy: %s", ha_ip, self.cfg.dns_interception_enabled, self.cfg.tls_proxy_enabled)
        logger.info("========================================================")

        if self.cfg.dns_interception_enabled and ha_ip == "127.0.0.1":
            logger.warning(
                "Auto-detected HA Host IP is 127.0.0.1 — please set 'ha_host_ip' explicitly to your LAN IP!"
            )

        # 0. Start Home Assistant Ingress Setup Wizard first so diagnostics are always reachable
        try:
            await self.setup_wizard.start()
        except OSError as e:
            logger.warning("Setup Wizard Ingress UI failed to bind port 8099 (%s) — continuing headless", e)

        # 1. Connect local Mosquitto (retry on boot)
        while not self.stop_event.is_set():
            try:
                self._connect_local_mqtt()
                break
            except ConnectionError as e:
                logger.warning("%s — retrying in 5s...", e)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

        # 2. Start 223.5.5.5:53 DNS responder (single static route interception)
        if self.cfg.dns_interception_enabled and not self.stop_event.is_set():
            self.dns_responder = LoopbackDNSResponder(
                bind_ip=self.cfg.dns_bind_ip,
                port=self.cfg.dns_port,
                target_ip=ha_ip,
                upstream_ip=self.cfg.dns_upstream,
                block_other_vendor_domains=self.cfg.block_cloud_ota,
            )
            try:
                await self.dns_responder.start()
            except OSError as e:
                self._dns_error = str(e)
                logger.error("DNS responder failed to bind %s:%d (%s)", self.cfg.dns_bind_ip, self.cfg.dns_port, e)

        # 3. Start Zero-Config TLS MQTT Proxy (8883 -> Mosquitto 1883)
        if self.cfg.tls_proxy_enabled and not self.stop_event.is_set():
            self.tls_proxy = TlsMqttProxy(
                listen_port=self.cfg.tls_listen_port,
                upstream_host=self.cfg.mqtt_host,
                upstream_port=self.cfg.mqtt_port,
                upstream_user=self.cfg.mqtt_user,
                upstream_password=self.cfg.mqtt_password,
                data_dir=self.cfg.data_dir,
                on_device_discovered=self._on_device_discovered,
                on_device_mqtt_meta=self.cloud_bridge.update_device_mqtt_meta,
                allowed_device_ip=self.cfg.allowed_device_ip,
                cert_cn=self.cfg.cloud_broker_host,
            )
            try:
                await self.tls_proxy.start()
            except OSError as e:
                self._tls_error = str(e)
                logger.error(
                    "TLS MQTT proxy failed to bind port %d (%s) — check if Mosquitto still uses port 8883!",
                    self.cfg.tls_listen_port,
                    e,
                )

        # 4. Initialize Cloud Bridge if persisted/default enabled
        if self.cloud_bridge.enabled and not self.stop_event.is_set():
            self.cloud_bridge.set_enabled(True)

        # 5. Run HA Core watcher & controller loop concurrently
        ha_task = asyncio.create_task(self.ha_client.run())
        tick_task = asyncio.create_task(self._tick_loop())

        await self.stop_event.wait()

        # Graceful shutdown — always remove 223.5.5.5/32 from lo FIRST so SIGKILL can never orphan it
        logger.info("Shutting down Jackery Navi 2000 Local...")
        if self.dns_responder:
            try:
                await self.dns_responder.stop()
            except Exception as e:
                logger.warning("DNS responder shutdown error: %s", e)
        try:
            await self.setup_wizard.stop()
        except Exception as e:
            logger.warning("Setup Wizard shutdown error: %s", e)
        self.ha_client.stop()
        ha_task.cancel()
        tick_task.cancel()
        for bg in list(self._bg_tasks):
            bg.cancel()
        await asyncio.gather(ha_task, tick_task, *self._bg_tasks, return_exceptions=True)
        self.cloud_bridge.stop()
        if self.tls_proxy:
            try:
                await self.tls_proxy.stop()
            except Exception as e:
                logger.warning("TLS proxy shutdown error: %s", e)
        self._publish_local(AVAILABILITY_TOPIC, "offline", True)
        self.mqtt_client.loop_stop()
        self.mqtt_client.disconnect()


def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="[%(asctime)s] %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    app = JackeryLocalApp(cfg)

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, app.stop_event.set)
            except NotImplementedError:
                pass
        await app.run()

    asyncio.run(_runner())


if __name__ == "__main__":
    main()
