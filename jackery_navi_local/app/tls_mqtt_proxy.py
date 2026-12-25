"""Zero-Config TLS 1.2 MQTT 3.1.1 credential-rewriting proxy (Port 8883 -> Mosquitto 1883).

Eliminates manual Mosquitto TLS certificate & Jackery password setup:
1. Auto-generates a persistent self-signed RSA-2048 certificate on first boot.
2. Accepts the Jackery Navi 2000 TLS 1.2 connection on port 8883.
3. Inspects ONLY the initial MQTT 3.1.1 CONNECT packet to extract the device's
   serial number (GW_SN) and gateway MQTT password (GATEWAY_PW), enforcing a
   Trust-On-First-Use (TOFU) device lock.
4. Rewrites the CONNECT credentials to Home Assistant's Mosquitto broker credentials
   and transparently pipes raw bytes bidirectionally to Mosquitto (port 1883).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import socket
import ssl
import struct
import subprocess
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

logger = logging.getLogger("jackery.tls_proxy")

JACKERY_SN_RE = re.compile(r"^[A-Za-z0-9_-]{8,32}$")


@dataclass
class MqttConnectInfo:
    protocol_name: str
    protocol_level: int
    connect_flags: int
    keepalive: int
    client_id: str
    will_topic: Optional[str] = None
    will_message: Optional[bytes] = None
    username: Optional[str] = None
    password: Optional[bytes] = None


def encode_remaining_length(length: int) -> bytes:
    """Encode MQTT variable-length integer (1..4 bytes)."""
    if length < 0 or length > 268435455:
        raise ValueError(f"Invalid MQTT remaining length: {length}")
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length > 0:
            encoded |= 0x80
        out.append(encoded)
        if length == 0:
            break
    return bytes(out)


def decode_remaining_length(buf: bytes, offset: int = 1) -> Tuple[int, int]:
    """Decode MQTT variable-length integer starting at offset.

    Returns (remaining_length, next_offset). Raises ValueError if incomplete/invalid.
    """
    multiplier = 1
    value = 0
    idx = offset
    for _ in range(4):
        if idx >= len(buf):
            raise ValueError("Incomplete MQTT remaining length")
        encoded = buf[idx]
        idx += 1
        value += (encoded & 0x7F) * multiplier
        if (encoded & 0x80) == 0:
            return value, idx
        multiplier *= 128
    raise ValueError("Malformed MQTT remaining length (>4 bytes)")


def _read_len_prefixed(buf: bytes, idx: int) -> Tuple[bytes, int]:
    if idx + 2 > len(buf):
        raise ValueError("Truncated MQTT length prefix")
    length = struct.unpack("!H", buf[idx : idx + 2])[0]
    idx += 2
    if idx + length > len(buf):
        raise ValueError("Truncated MQTT string/bytes field")
    return buf[idx : idx + length], idx + length


def _encode_len_prefixed(data: bytes) -> bytes:
    return struct.pack("!H", len(data)) + data


def parse_mqtt_connect(packet: bytes) -> MqttConnectInfo:
    """Parse a complete MQTT 3.1 / 3.1.1 CONNECT packet."""
    if len(packet) < 2 or (packet[0] & 0xF0) != 0x10:
        raise ValueError(f"Not an MQTT CONNECT packet (first byte: {packet[0]:#x})")

    rem_len, idx = decode_remaining_length(packet, 1)
    if len(packet) < idx + rem_len:
        raise ValueError("Incomplete MQTT CONNECT packet")
    end = idx + rem_len

    proto_bytes, idx = _read_len_prefixed(packet, idx)
    protocol_name = proto_bytes.decode("utf-8", errors="replace")
    if idx + 4 > end:
        raise ValueError("Truncated MQTT variable header")
    protocol_level = packet[idx]
    connect_flags = packet[idx + 1]
    keepalive = struct.unpack("!H", packet[idx + 2 : idx + 4])[0]
    idx += 4

    client_id_bytes, idx = _read_len_prefixed(packet, idx)
    client_id = client_id_bytes.decode("utf-8", errors="replace")

    will_flag = bool(connect_flags & 0x04)
    username_flag = bool(connect_flags & 0x80)
    password_flag = bool(connect_flags & 0x40)

    will_topic: Optional[str] = None
    will_message: Optional[bytes] = None
    if will_flag:
        wt_bytes, idx = _read_len_prefixed(packet, idx)
        will_topic = wt_bytes.decode("utf-8", errors="replace")
        will_message, idx = _read_len_prefixed(packet, idx)

    username: Optional[str] = None
    if username_flag:
        u_bytes, idx = _read_len_prefixed(packet, idx)
        username = u_bytes.decode("utf-8", errors="replace")

    password: Optional[bytes] = None
    if password_flag:
        password, idx = _read_len_prefixed(packet, idx)

    return MqttConnectInfo(
        protocol_name=protocol_name,
        protocol_level=protocol_level,
        connect_flags=connect_flags,
        keepalive=keepalive,
        client_id=client_id,
        will_topic=will_topic,
        will_message=will_message,
        username=username,
        password=password,
    )


def rewrite_mqtt_connect_credentials(
    packet: bytes,
    new_username: str = "",
    new_password: str = "",
) -> Tuple[bytes, MqttConnectInfo]:
    """Rewrite username/password in an MQTT 3.1.1 CONNECT packet while keeping ClientID & Will intact."""
    info = parse_mqtt_connect(packet)

    # Clear username (bit 7) and password (bit 6), preserve Will & Clean Session bits
    flags = info.connect_flags & 0x3F
    if new_username:
        flags |= 0x80
        if new_password:
            flags |= 0x40

    body = bytearray()
    body += _encode_len_prefixed(info.protocol_name.encode("utf-8"))
    body.append(info.protocol_level)
    body.append(flags)
    body += struct.pack("!H", info.keepalive)
    body += _encode_len_prefixed(info.client_id.encode("utf-8"))

    if info.connect_flags & 0x04:
        body += _encode_len_prefixed((info.will_topic or "").encode("utf-8"))
        body += _encode_len_prefixed(info.will_message or b"")

    if new_username:
        body += _encode_len_prefixed(new_username.encode("utf-8"))
        if new_password:
            body += _encode_len_prefixed(new_password.encode("utf-8"))

    rebuilt = bytes([packet[0]]) + encode_remaining_length(len(body)) + bytes(body)
    return rebuilt, info


def parse_mqtt_subscribe_topics(buf: bytes) -> list[str]:
    """Non-invasively extract topic filters from MQTT 3.1.1 SUBSCRIBE (0x82) packets in buf."""
    topics: list[str] = []
    idx = 0
    n = len(buf)
    while idx + 2 <= n:
        pkt_type = buf[idx] & 0xF0
        try:
            rem_len, payload_start = decode_remaining_length(buf, idx + 1)
        except ValueError:
            break
        end = payload_start + rem_len
        if end > n:
            break
        if pkt_type == 0x80 and rem_len >= 5:
            pos = payload_start + 2  # skip 2-byte packet identifier
            while pos < end:
                try:
                    t_bytes, pos = _read_len_prefixed(buf, pos)
                except ValueError:
                    break
                if pos >= end:
                    break
                pos += 1  # skip 1-byte requested QoS
                topic = t_bytes.decode("utf-8", errors="ignore").strip()
                if topic and topic not in topics:
                    topics.append(topic)
        idx = end
    return topics


def ensure_self_signed_cert(cert_dir: str, cn: str = "prodeu-energymanagement-mqtts.hello-tech.com") -> Tuple[str, str]:
    """Ensure an RSA-2048 self-signed certificate exists (generated once via openssl)."""
    os.makedirs(cert_dir, exist_ok=True)
    cert_path = os.path.join(cert_dir, "server.crt")
    key_path = os.path.join(cert_dir, "server.key")

    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        return cert_path, key_path

    safe_cn = re.sub(r"[^A-Za-z0-9._-]", "", cn) or "prodeu-energymanagement-mqtts.hello-tech.com"
    logger.info("Generating self-signed RSA-2048 TLS certificate for CN=%s...", safe_cn)
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        key_path,
        "-out",
        cert_path,
        "-days",
        "3650",
        "-subj",
        f"/CN={safe_cn}",
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    logger.info("TLS certificate created at %s", cert_path)
    return cert_path, key_path


async def _read_single_mqtt_packet(reader: asyncio.StreamReader, timeout: float = 15.0) -> bytes:
    first = await asyncio.wait_for(reader.readexactly(1), timeout=timeout)
    buf = bytearray(first)
    multiplier = 1
    rem_len = 0
    for _ in range(4):
        b = await asyncio.wait_for(reader.readexactly(1), timeout=timeout)
        buf += b
        val = b[0]
        rem_len += (val & 0x7F) * multiplier
        if (val & 0x80) == 0:
            break
        multiplier *= 128
    else:
        raise ValueError("Malformed MQTT remaining length")

    if rem_len > 65536:
        raise ValueError(f"CONNECT packet too large: {rem_len}")
    payload = await asyncio.wait_for(reader.readexactly(rem_len), timeout=timeout)
    buf += payload
    return bytes(buf)


def validate_jackery_connect(
    info: MqttConnectInfo,
    locked_sn: str = "",
    locked_pw: str = "",
) -> Tuple[bool, str]:
    """Verify that an incoming MQTT CONNECT is a legitimate Jackery device (TOFU-locked).

    Prevents arbitrary LAN clients from using port 8883 as an unauthenticated gateway
    into Home Assistant's Mosquitto broker.
    """
    gw_sn = (info.client_id or info.username or "").strip()
    gw_pw = info.password.decode("utf-8", errors="ignore") if info.password else ""

    if not gw_sn or not JACKERY_SN_RE.match(gw_sn):
        return False, f"invalid client_id/serial '{gw_sn[:32]}'"
    if len(gw_pw) < 8:
        return False, "missing or too-short device MQTT password"

    if locked_sn:
        if not hmac.compare_digest(gw_sn, locked_sn):
            return False, f"serial '{gw_sn}' does not match paired device '{locked_sn}'"
        if locked_pw and not hmac.compare_digest(gw_pw, locked_pw):
            return False, f"device password mismatch for paired device '{locked_sn}'"

    return True, "ok"


def _enable_socket_keepalive(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


class TlsMqttProxy:
    """Async TLS 1.2 MQTT proxy on port 8883 -> local Mosquitto port 1883."""

    def __init__(
        self,
        listen_port: int,
        upstream_host: str,
        upstream_port: int,
        upstream_user: str,
        upstream_password: str,
        data_dir: str,
        on_device_discovered: Optional[Callable[[str, str], None]] = None,
        on_device_mqtt_meta: Optional[Callable[[Optional[str], Optional[bytes], list[str]], None]] = None,
        allowed_device_ip: str = "",
        max_connections: int = 4,
        cert_cn: str = "prodeu-energymanagement-mqtts.hello-tech.com",
    ):
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.upstream_user = upstream_user
        self.upstream_password = upstream_password
        self.data_dir = data_dir
        self.on_device_discovered = on_device_discovered
        self.on_device_mqtt_meta = on_device_mqtt_meta
        self.allowed_device_ip = allowed_device_ip.strip()
        self.max_connections = max(1, max_connections)
        self.cert_cn = cert_cn.strip() or "prodeu-energymanagement-mqtts.hello-tech.com"
        self._server: Optional[asyncio.base_events.Server] = None
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._active_sessions: int = 0
        self._locked_sn: str = ""
        self._locked_pw: str = ""
        self._last_peer_ip: str = ""
        self._load_paired_device()

    def has_active_session(self) -> bool:
        """Return True while the physical Jackery holds an active TLS connection."""
        return self._active_sessions > 0

    def get_status(self) -> dict[str, object]:
        return {
            "running": self._server is not None,
            "listen_port": self.listen_port,
            "active_sessions": self._active_sessions,
            "locked_sn": self._locked_sn,
            "last_peer_ip": self._last_peer_ip,
            "allowed_device_ip": self.allowed_device_ip,
        }

    def reset_paired_device(self) -> bool:
        """Clear the TOFU device lock so a replacement Jackery unit can pair."""
        self._locked_sn = ""
        self._locked_pw = ""
        path = os.path.join(self.data_dir, "discovered_device.json")
        if os.path.isfile(path):
            try:
                os.remove(path)
                logger.info("Cleared TOFU device lock (%s)", path)
                return True
            except OSError as e:
                logger.warning("Failed to remove %s: %s", path, e)
                return False
        return True

    def _load_paired_device(self) -> None:
        path = os.path.join(self.data_dir, "discovered_device.json")
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self._locked_sn = str(data.get("gw_sn", "")).strip()
            self._locked_pw = str(data.get("gateway_pw", ""))
            self._last_peer_ip = str(data.get("peer_ip", "")).strip()
            if self._locked_sn:
                logger.info("TLS proxy TOFU lock active for paired device %s", self._locked_sn)
        except (OSError, json.JSONDecodeError):
            pass

    def _persist_discovered_device(self, gw_sn: str, gw_pw: str, peer_ip: str = "") -> None:
        if not gw_sn:
            return
        path = os.path.join(self.data_dir, "discovered_device.json")
        tmp = f"{path}.tmp"
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"gw_sn": gw_sn, "gateway_pw": gw_pw, "peer_ip": peer_ip}, f, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Could not persist discovered device credentials: %s", e)

    async def _pipe(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        inspect_subscribes: bool = False,
    ) -> None:
        chunks_inspected = 0
        try:
            while True:
                chunk = await reader.read(8192)
                if not chunk:
                    break
                if inspect_subscribes and chunks_inspected < 4:
                    chunks_inspected += 1
                    sub_topics = parse_mqtt_subscribe_topics(chunk)
                    if sub_topics:
                        logger.info("Jackery firmware MQTT SUBSCRIBE topics: %s", sub_topics)
                        if self.on_device_mqtt_meta:
                            try:
                                self.on_device_mqtt_meta(None, None, sub_topics)
                            except Exception:
                                pass
                writer.write(chunk)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_client(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        peer = client_writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if peer else ""
        peer_str = f"{peer_ip}:{peer[1]}" if peer else "unknown"
        upstream_writer: Optional[asyncio.StreamWriter] = None

        if self.allowed_device_ip and peer_ip != self.allowed_device_ip:
            logger.warning("Rejected TLS MQTT client from unauthorized IP %s (allowed: %s)", peer_ip, self.allowed_device_ip)
            try:
                client_writer.close()
            except Exception:
                pass
            return

        if self._active_sessions >= self.max_connections:
            logger.warning("Rejected TLS MQTT client from %s (max concurrent sessions %d reached)", peer_str, self.max_connections)
            try:
                client_writer.close()
            except Exception:
                pass
            return

        self._active_sessions += 1
        self._active_writers.add(client_writer)
        _enable_socket_keepalive(client_writer)

        try:
            connect_pkt = await _read_single_mqtt_packet(client_reader, timeout=15.0)
            info = parse_mqtt_connect(connect_pkt)
            allowed, reason = validate_jackery_connect(info, self._locked_sn, self._locked_pw)
            if not allowed:
                logger.warning("Rejected unauthorized TLS MQTT client from %s: %s", peer_str, reason)
                return

            rewritten, info = rewrite_mqtt_connect_credentials(
                connect_pkt,
                new_username=self.upstream_user,
                new_password=self.upstream_password,
            )
            gw_sn = info.client_id or info.username or ""
            gw_pw = info.password.decode("utf-8", errors="ignore") if info.password else ""
            logger.info(
                "Jackery TLS client connected from %s (client_id=%s, keepalive=%ds)",
                peer_str,
                gw_sn,
                info.keepalive,
            )

            if info.will_topic:
                will_preview = (info.will_message or b"").decode("utf-8", errors="ignore")[:120]
                logger.info("Jackery CONNECT Last Will: %s -> %s", info.will_topic, will_preview)
                if self.on_device_mqtt_meta:
                    try:
                        self.on_device_mqtt_meta(info.will_topic, info.will_message, [])
                    except Exception:
                        pass

            if gw_sn:
                if peer_ip:
                    self._last_peer_ip = peer_ip
                if not self._locked_sn:
                    self._locked_sn = gw_sn
                    self._locked_pw = gw_pw
                    logger.info("Paired & TOFU-locked Jackery device %s from %s", gw_sn, peer_ip)
                self._persist_discovered_device(gw_sn, gw_pw, peer_ip=peer_ip)
                if self.on_device_discovered:
                    self.on_device_discovered(gw_sn, gw_pw)

            # Connect to HA Mosquitto (fallback to 127.0.0.1 if core-mosquitto DNS unavailable)
            hosts = [self.upstream_host]
            if self.upstream_host != "127.0.0.1":
                hosts.append("127.0.0.1")

            last_err: Optional[Exception] = None
            upstream_reader: Optional[asyncio.StreamReader] = None
            for host in hosts:
                try:
                    upstream_reader, upstream_writer = await asyncio.wait_for(
                        asyncio.open_connection(host, self.upstream_port),
                        timeout=5.0,
                    )
                    break
                except OSError as e:
                    last_err = e
            if upstream_reader is None or upstream_writer is None:
                raise ConnectionError(f"Could not connect to local Mosquitto: {last_err}")

            self._active_writers.add(upstream_writer)
            _enable_socket_keepalive(upstream_writer)
            upstream_writer.write(rewritten)
            await upstream_writer.drain()

            t1 = asyncio.create_task(self._pipe(client_reader, upstream_writer, inspect_subscribes=True))
            t2 = asyncio.create_task(self._pipe(upstream_reader, client_writer, inspect_subscribes=False))
            _done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as e:
            logger.warning("TLS proxy session ended for %s: %s", peer_str, e)
        finally:
            self._active_sessions = max(0, self._active_sessions - 1)
            self._active_writers.discard(client_writer)
            try:
                client_writer.close()
            except Exception:
                pass
            if upstream_writer:
                self._active_writers.discard(upstream_writer)
                try:
                    upstream_writer.close()
                except Exception:
                    pass
            logger.info("Jackery TLS client disconnected (%s)", peer_str)

    async def start(self) -> None:
        cert_dir = os.path.join(self.data_dir, "certs")
        cert_path, key_path = ensure_self_signed_cert(cert_dir, cn=self.cert_cn)

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

        self._server = await asyncio.start_server(
            self._handle_client,
            host="0.0.0.0",
            port=self.listen_port,
            ssl=ctx,
        )
        logger.info(
            "TLS MQTT proxy listening on 0.0.0.0:%d -> %s:%d",
            self.listen_port,
            self.upstream_host,
            self.upstream_port,
        )

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            for w in list(self._active_writers):
                try:
                    w.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.5)
            except asyncio.TimeoutError:
                logger.debug("TLS proxy wait_closed timed out after 1.5s — continuing shutdown")
            self._server = None
