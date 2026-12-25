"""Lightweight Home Assistant Core API & WebSocket client (Supervisor Unix socket or TCP token)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Coroutine, Dict, Optional, Set

logger = logging.getLogger("jackery.ha_client")

try:
    import aiohttp  # type: ignore

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


def extract_subscribe_entities_updates(event_payload: Dict[str, Any], watched: Set[str]) -> Dict[str, str]:
    """Extract {entity_id: state} updates from a Home Assistant subscribe_entities event."""
    updates: Dict[str, str] = {}
    if not isinstance(event_payload, dict):
        return updates

    # Initial snapshot: {"a": {"entity.id": {"s": "state", ...}}}
    added = event_payload.get("a")
    if isinstance(added, dict):
        for ent, entry in added.items():
            if ent in watched and isinstance(entry, dict) and "s" in entry:
                updates[ent] = str(entry["s"])

    # Incremental change: {"c": {"entity.id": {"+": {"s": "new_state"}}}}
    changed = event_payload.get("c")
    if isinstance(changed, dict):
        for ent, delta in changed.items():
            if ent not in watched or not isinstance(delta, dict):
                continue
            plus = delta.get("+")
            if isinstance(plus, dict) and "s" in plus:
                updates[ent] = str(plus["s"])

    return updates


class HomeAssistantClient:
    """Reads HA entity states in real time (WebSocket subscribe_entities or REST fallback) and calls services.

    Automatically uses the Supervisor Unix domain socket (``SUPERVISOR_SOCKET``) when available,
    falling back seamlessly to TCP ``http://supervisor/core/...`` with ``SUPERVISOR_TOKEN``.
    """

    def __init__(
        self,
        token: str,
        api_url: str = "http://supervisor/core/api",
        ws_url: str = "ws://supervisor/core/websocket",
        watched_entities: Optional[Set[str]] = None,
        on_state_change: Optional[Callable[[str, str], Coroutine[Any, Any, None]]] = None,
        on_connected: Optional[Callable[[], Coroutine[Any, Any, None]]] = None,
        supervisor_socket: str = "",
    ):
        self.token = token
        self.supervisor_socket = supervisor_socket.strip()
        self.api_url = api_url.rstrip("/")
        self.ws_url = ws_url
        self.watched_entities: Set[str] = {e for e in (watched_entities or set()) if e}
        self.on_state_change = on_state_change
        self.on_connected = on_connected
        self.states: Dict[str, str] = {}
        self._stop = asyncio.Event()

    def _use_unix_socket(self) -> bool:
        return bool(self.supervisor_socket and HAS_AIOHTTP and os.path.exists(self.supervisor_socket))

    def _effective_api_url(self) -> str:
        return "http://localhost/core/api" if self._use_unix_socket() else self.api_url

    def _effective_ws_url(self) -> str:
        return "ws://localhost/core/websocket" if self._use_unix_socket() else self.ws_url

    def _make_session(self, timeout_s: Optional[float] = None) -> "aiohttp.ClientSession":
        connector = aiohttp.UnixConnector(path=self.supervisor_socket) if self._use_unix_socket() else None
        kwargs: Dict[str, Any] = {}
        if connector is not None:
            kwargs["connector"] = connector
        if timeout_s is not None:
            kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout_s)
        return aiohttp.ClientSession(**kwargs)

    @property
    def enabled(self) -> bool:
        return bool(self.token or self._use_unix_socket())

    def _effective_supervisor_url(self) -> str:
        if self._use_unix_socket():
            return "http://localhost"
        base = self.api_url
        if base.endswith("/core/api"):
            return base[: -len("/core/api")]
        return "http://supervisor"

    def _auth_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def list_entities(self) -> list[Dict[str, Any]]:
        """Fetch lightweight entity summaries from Home Assistant Core (/api/states)."""
        if not self.enabled or not HAS_AIOHTTP:
            return []
        url = f"{self._effective_api_url()}/states"
        try:
            async with self._make_session(timeout_s=8.0) as session:
                async with session.get(url, headers=self._auth_headers()) as resp:
                    if not (200 <= resp.status < 300):
                        logger.debug("HA list_entities returned HTTP %d", resp.status)
                        return []
                    raw = await resp.json()
        except Exception as e:
            logger.debug("HA list_entities failed: %s", e)
            return []
        if not isinstance(raw, list):
            return []
        out: list[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            ent_id = str(item.get("entity_id", ""))
            if not ent_id:
                continue
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            out.append(
                {
                    "entity_id": ent_id,
                    "state": str(item.get("state", "")),
                    "friendly_name": str(attrs.get("friendly_name", ent_id)),
                    "unit": str(attrs.get("unit_of_measurement", "")),
                    "device_class": str(attrs.get("device_class", "")),
                }
            )
        return out

    async def save_self_options(self, options: Dict[str, Any]) -> tuple[bool, str]:
        """Persist App options natively via Home Assistant Supervisor (/addons/self/options)."""
        if not self.enabled or not HAS_AIOHTTP:
            return False, "Home Assistant Supervisor API unavailable"
        url = f"{self._effective_supervisor_url()}/addons/self/options"
        try:
            async with self._make_session(timeout_s=10.0) as session:
                async with session.post(url, headers=self._auth_headers(), json={"options": options}) as resp:
                    body = await resp.text()
                    if 200 <= resp.status < 300:
                        return True, "ok"
                    try:
                        parsed = json.loads(body)
                        msg = str(parsed.get("message") or body)
                    except json.JSONDecodeError:
                        msg = body or f"HTTP {resp.status}"
                    return False, msg
        except Exception as e:
            return False, str(e)

    async def restart_self(self) -> tuple[bool, str]:
        """Trigger a clean restart of this App via Home Assistant Supervisor (/addons/self/restart)."""
        if not self.enabled or not HAS_AIOHTTP:
            return False, "Home Assistant Supervisor API unavailable"
        url = f"{self._effective_supervisor_url()}/addons/self/restart"
        try:
            async with self._make_session(timeout_s=10.0) as session:
                async with session.post(url, headers=self._auth_headers()) as resp:
                    if 200 <= resp.status < 300:
                        return True, "ok"
                    body = await resp.text()
                    return False, body or f"HTTP {resp.status}"
        except Exception as e:
            return False, str(e)

    def get_state_sync(self, entity_id: str) -> Optional[str]:
        if not self.token or not entity_id:
            return None
        req = urllib.request.Request(
            f"{self.api_url}/states/{entity_id}",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                state = str(data.get("state", ""))
                self.states[entity_id] = state
                return state
        except Exception as e:
            logger.debug("HA REST get_state(%s) failed: %s", entity_id, e)
            return None

    async def get_state(self, entity_id: str) -> Optional[str]:
        if not entity_id or not self.enabled:
            return None
        if self._use_unix_socket():
            url = f"{self._effective_api_url()}/states/{entity_id}"
            try:
                async with self._make_session(timeout_s=5.0) as session:
                    async with session.get(url, headers={"Content-Type": "application/json"}) as resp:
                        if 200 <= resp.status < 300:
                            data = await resp.json()
                            state = str(data.get("state", ""))
                            self.states[entity_id] = state
                            return state
            except Exception as e:
                logger.debug("HA Unix-socket get_state(%s) failed: %s", entity_id, e)
            return None

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_state_sync, entity_id)

    def call_service_sync(self, domain: str, service: str, payload: Dict[str, Any]) -> bool:
        if not self.token:
            return False
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.api_url}/services/{domain}/{service}",
            data=data,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return 200 <= resp.status < 300
        except Exception as e:
            logger.warning("HA service call %s.%s failed: %s", domain, service, e)
            return False

    async def call_service(self, domain: str, service: str, payload: Dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        if self._use_unix_socket():
            url = f"{self._effective_api_url()}/services/{domain}/{service}"
            try:
                async with self._make_session(timeout_s=8.0) as session:
                    async with session.post(url, json=payload) as resp:
                        if 200 <= resp.status < 300:
                            return True
                        logger.warning("HA service call %s.%s returned HTTP %d", domain, service, resp.status)
                        return False
            except Exception as e:
                logger.warning("HA Unix-socket service call %s.%s failed: %s", domain, service, e)
                return False

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.call_service_sync, domain, service, payload)

    async def _seed_initial_states(self) -> None:
        for ent in sorted(self.watched_entities):
            val = await self.get_state(ent)
            if val is not None and self.on_state_change:
                await self.on_state_change(ent, val)

    async def run(self) -> None:
        if not self.enabled or not self.watched_entities:
            logger.info("HA Core watcher disabled (no SUPERVISOR_SOCKET/SUPERVISOR_TOKEN or no watched entities)")
            return

        await self._seed_initial_states()

        if not HAS_AIOHTTP:
            logger.info("aiohttp not installed — using 2s REST polling for watched HA entities")
            while not self._stop.is_set():
                for ent in sorted(self.watched_entities):
                    prev = self.states.get(ent)
                    val = await self.get_state(ent)
                    if val is not None and val != prev and self.on_state_change:
                        await self.on_state_change(ent, val)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            return

        backoff_s = 5.0
        last_err_text = ""

        while not self._stop.is_set():
            use_socket = self._use_unix_socket()
            ws_url = self._effective_ws_url()
            transport_label = "Unix socket" if use_socket else "TCP"
            try:
                async with self._make_session() as session:
                    async with session.ws_connect(ws_url, heartbeat=30) as ws:
                        msg = await ws.receive_json()
                        if msg.get("type") == "auth_required":
                            await ws.send_json({"type": "auth", "access_token": self.token})
                            auth_res = await ws.receive_json()
                            if auth_res.get("type") != "auth_ok":
                                raise RuntimeError(f"HA WS auth failed: {auth_res}")

                        backoff_s = 5.0
                        last_err_text = ""

                        await ws.send_json(
                            {
                                "id": 1,
                                "type": "subscribe_entities",
                                "entity_ids": sorted(self.watched_entities),
                            }
                        )
                        logger.info(
                            "Subscribing to HA Core WebSocket via %s (subscribe_entities) for %d entities",
                            transport_label,
                            len(self.watched_entities),
                        )

                        async for frame in ws:
                            if self._stop.is_set():
                                break
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                data = json.loads(frame.data)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(data, dict):
                                continue
                            msg_type = data.get("type")

                            if msg_type == "result":
                                if data.get("id") == 1:
                                    if data.get("success") is True:
                                        logger.info(
                                            "Subscribed to HA Core WebSocket (%s) for %d entities",
                                            transport_label,
                                            len(self.watched_entities),
                                        )
                                        if self.on_connected:
                                            await self.on_connected()
                                    else:
                                        logger.warning("subscribe_entities unsupported — falling back to state_changed events")
                                        await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": "state_changed"})
                                        await self._seed_initial_states()
                                        if self.on_connected:
                                            await self.on_connected()
                                continue

                            if msg_type != "event":
                                continue

                            if data.get("id") == 1:
                                updates = extract_subscribe_entities_updates(data.get("event", {}), self.watched_entities)
                                for ent, val in updates.items():
                                    self.states[ent] = val
                                    if self.on_state_change:
                                        await self.on_state_change(ent, val)
                                continue

                            ev_data = data.get("event", {}).get("data", {})
                            ent = ev_data.get("entity_id")
                            if ent not in self.watched_entities:
                                continue
                            new_state = ev_data.get("new_state")
                            if not isinstance(new_state, dict):
                                continue
                            val = str(new_state.get("state", ""))
                            self.states[ent] = val
                            if self.on_state_change:
                                await self.on_state_change(ent, val)
            except asyncio.CancelledError:
                break
            except Exception as e:
                err_text = str(e)
                if err_text != last_err_text:
                    logger.warning(
                        "HA WebSocket (%s) disconnected (%s) — reconnecting in %.0fs",
                        transport_label,
                        err_text,
                        backoff_s,
                    )
                    last_err_text = err_text
                else:
                    logger.debug(
                        "HA WebSocket (%s) still unavailable (%s) — retrying in %.0fs",
                        transport_label,
                        err_text,
                        backoff_s,
                    )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff_s)
                except asyncio.TimeoutError:
                    pass
                backoff_s = min(30.0, backoff_s * 1.5)

    def stop(self) -> None:
        self._stop.set()
