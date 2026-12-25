"""Minimal RFC-1035 UDP/53 DNS responder for Jackery Navi 2000 static-route interception.

The Jackery Navi 2000 firmware queries 223.5.5.5:53 directly over UDP.
With a single static IPv4 host route on the router:
    223.5.5.5/32 -> <Home Assistant LAN IP>
the device's DNS queries arrive directly at this responder:

- Queries matching Jackery MQTT broker domains (*-energymanagement-mqtts.hello-tech.com)
  are answered locally with the Home Assistant LAN IP (A record, TTL 60s).
- Any other query is transparently forwarded to the configured upstream DNS (e.g. 1.1.1.1).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import struct
import subprocess
import time
from typing import Optional, Set, Tuple

logger = logging.getLogger("jackery.dns")

JACKERY_MQTT_SUFFIX = "hello-tech.com"
JACKERY_MQTT_KEYWORD = "mqtt"
VENDOR_BLOCK_SUFFIXES = ("hello-tech.com", "geneverse.com", "jackery.com")


def parse_dns_question(packet: bytes) -> Optional[Tuple[str, int, int, int]]:
    """Parse QNAME, QTYPE, QCLASS and end offset from a raw DNS query packet.

    Returns (qname_lower, qtype, qclass, question_end_offset) or None if malformed.
    """
    if len(packet) < 17:
        return None

    idx = 12
    labels = []
    max_len = len(packet)
    while idx < max_len:
        length = packet[idx]
        if length == 0:
            idx += 1
            break
        if length & 0xC0:
            # Compression pointers are invalid in standard single-question queries
            return None
        if idx + 1 + length > max_len:
            return None
        labels.append(packet[idx + 1 : idx + 1 + length].decode("ascii", errors="ignore"))
        idx += 1 + length
    else:
        return None

    if idx + 4 > max_len:
        return None

    qtype, qclass = struct.unpack("!HH", packet[idx : idx + 4])
    qname = ".".join(labels).lower()
    return qname, qtype, qclass, idx + 4


def is_jackery_mqtt_domain(qname: str) -> bool:
    """Match EU/US/global Jackery MQTTS broker hostnames (never API/HTTPS endpoints)."""
    clean = qname.rstrip(".").lower()
    if not clean.endswith(JACKERY_MQTT_SUFFIX):
        return False
    return JACKERY_MQTT_KEYWORD in clean


def is_other_vendor_domain(qname: str) -> bool:
    """Match non-MQTT vendor domains (API/OTA/update endpoints) for optional local blocking."""
    clean = qname.rstrip(".").lower()
    if not clean or is_jackery_mqtt_domain(clean):
        return False
    return any(clean == s or clean.endswith("." + s) for s in VENDOR_BLOCK_SUFFIXES)


def build_a_record_response(query: bytes, question_end: int, target_ip: str, ttl: int = 60) -> bytes:
    """Build a clean RFC-1035 A-record response for the first question."""
    txid = query[:2]
    # QR=1, Opcode=0, AA=0, TC=0, RD=1, RA=1, RCODE=0
    flags = b"\x81\x80"
    counts = struct.pack("!HHHH", 1, 1, 0, 0)
    question = query[12:question_end]
    answer = (
        b"\xc0\x0c"  # Name pointer to offset 12
        + struct.pack("!HHIH", 1, 1, ttl, 4)  # TYPE=A, CLASS=IN, TTL, RDLENGTH=4
        + socket.inet_aton(target_ip)
    )
    return txid + flags + counts + question + answer


def build_nodata_response(query: bytes, question_end: int) -> bytes:
    """Build a clean NOERROR/NODATA response (e.g. for AAAA queries on intercepted domains)."""
    txid = query[:2]
    flags = b"\x81\x80"
    counts = struct.pack("!HHHH", 1, 0, 0, 0)
    return txid + flags + counts + query[12:question_end]


def build_nxdomain_response(query: bytes, question_end: int) -> bytes:
    """Build a clean RFC-1035 NXDOMAIN (RCODE=3) response to block unwanted vendor API/OTA domains."""
    txid = query[:2]
    # QR=1, Opcode=0, AA=0, TC=0, RD=1, RA=1, RCODE=3 (NXDOMAIN)
    flags = b"\x81\x83"
    counts = struct.pack("!HHHH", 1, 0, 0, 0)
    return txid + flags + counts + query[12:question_end]


def resolve_direct_a_record(hostname: str, dns_server: str = "1.1.1.1", timeout: float = 4.0) -> Optional[str]:
    """Resolve an IPv4 address directly via an external DNS server (bypasses local rewrites)."""
    txid = os.urandom(2)
    header = txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in hostname.strip(".").split(".")) + b"\x00"
    query = header + qname + struct.pack("!HH", 1, 1)

    deadline = time.monotonic() + max(0.5, timeout)
    resp: Optional[bytes] = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(query, (dns_server, 53))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                s.settimeout(remaining)
                candidate, _ = s.recvfrom(1232)
                if len(candidate) >= 12 and candidate[:2] == txid:
                    resp = candidate
                    break
    except OSError:
        return None

    if resp is None:
        return None

    qdcount, ancount = struct.unpack("!HH", resp[4:8])
    if ancount == 0:
        return None

    # Skip question(s) with strict bounds checking
    idx = 12
    resp_len = len(resp)
    for _ in range(qdcount):
        while idx < resp_len and resp[idx] != 0:
            if resp[idx] & 0xC0:
                idx += 2
                break
            idx += 1 + resp[idx]
        else:
            idx += 1
        idx += 4
        if idx > resp_len:
            return None

    # Parse answers looking for first A record (TYPE=1, CLASS=IN, RDLENGTH=4)
    for _ in range(ancount):
        if idx >= resp_len:
            break
        if resp[idx] & 0xC0:
            idx += 2
        else:
            while idx < resp_len and resp[idx] != 0:
                idx += 1 + resp[idx]
            idx += 1
        if idx + 10 > resp_len:
            break
        rtype, rclass, _ttl, rdlen = struct.unpack("!HHIH", resp[idx : idx + 10])
        idx += 10
        if idx + rdlen > resp_len:
            break
        if rtype == 1 and rclass == 1 and rdlen == 4:
            return socket.inet_ntoa(resp[idx : idx + 4])
        idx += rdlen
    return None


class _DNSProtocol(asyncio.DatagramProtocol):
    MAX_CONCURRENT_FORWARDS = 16
    MAX_PACKET_BYTES = 1232

    def __init__(
        self,
        target_ip: str,
        upstream_ip: str,
        loop: asyncio.AbstractEventLoop,
        block_other_vendor_domains: bool = True,
    ):
        self.target_ip = target_ip
        self.upstream_ip = upstream_ip
        self.loop = loop
        self.block_other_vendor_domains = block_other_vendor_domains
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.intercept_count = 0
        self.blocked_count = 0
        self.forward_count = 0
        self.last_intercept_domain = ""
        self.last_client_ip = ""
        self._fwd_sem = asyncio.Semaphore(self.MAX_CONCURRENT_FORWARDS)
        self._pending_tasks: Set[asyncio.Task[None]] = set()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        if len(data) > self.MAX_PACKET_BYTES:
            return
        parsed = parse_dns_question(data)
        if not parsed:
            return
        qname, qtype, _qclass, qend = parsed

        if is_jackery_mqtt_domain(qname):
            self.intercept_count += 1
            self.last_intercept_domain = qname
            self.last_client_ip = addr[0]
            if qtype == 1:  # A
                resp = build_a_record_response(data, qend, self.target_ip, ttl=60)
                logger.info("DNS intercept: %s (%s) -> %s", qname, addr[0], self.target_ip)
            else:
                # Return empty NOERROR for AAAA/other types so client sticks to IPv4 A
                resp = build_nodata_response(data, qend)
                logger.debug("DNS intercept (qtype=%d): %s -> NODATA", qtype, qname)
            if self.transport:
                self.transport.sendto(resp, addr)
            return

        if self.block_other_vendor_domains and is_other_vendor_domain(qname):
            self.blocked_count += 1
            logger.info("DNS blocked non-MQTT vendor domain (OTA guard): %s (%s) -> NXDOMAIN", qname, addr[0])
            if self.transport:
                self.transport.sendto(build_nxdomain_response(data, qend), addr)
            return

        if self._fwd_sem.locked():
            logger.debug("DNS forward rate-limited for %s (%s)", qname, addr[0])
            return
        self.forward_count += 1
        task = self.loop.create_task(self._forward_upstream(data, addr, qname))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def _forward_upstream(self, data: bytes, client_addr: Tuple[str, int], qname: str) -> None:
        txid = data[:2]

        def _query() -> Optional[bytes]:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(3.0)
                    s.sendto(data, (self.upstream_ip, 53))
                    reply = s.recv(1232)
                    if len(reply) >= 12 and reply[:2] == txid:
                        return reply
                    return None
            except OSError:
                return None

        async with self._fwd_sem:
            reply = await self.loop.run_in_executor(None, _query)
            if reply and self.transport and not self.transport.is_closing():
                logger.debug("DNS forward: %s (%s) via %s", qname, client_addr[0], self.upstream_ip)
                self.transport.sendto(reply, client_addr)


class LoopbackDNSResponder:
    """Manages 223.5.5.5/32 on loopback and serves UDP/53 DNS interception."""

    def __init__(
        self,
        bind_ip: str,
        port: int,
        target_ip: str,
        upstream_ip: str = "1.1.1.1",
        block_other_vendor_domains: bool = True,
    ):
        # Validate IPv4 addresses strictly before passing to iproute2 / sockets
        self.bind_ip = str(ipaddress.IPv4Address(bind_ip))
        self.port = port
        self.target_ip = str(ipaddress.IPv4Address(target_ip))
        self.upstream_ip = str(ipaddress.IPv4Address(upstream_ip))
        self.block_other_vendor_domains = block_other_vendor_domains
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._protocol: Optional[_DNSProtocol] = None
        self._added_loopback = False

    def get_status(self) -> dict[str, object]:
        proto = self._protocol
        return {
            "running": self._transport is not None and not self._transport.is_closing(),
            "bind_ip": self.bind_ip,
            "port": self.port,
            "target_ip": self.target_ip,
            "intercept_count": proto.intercept_count if proto else 0,
            "blocked_count": proto.blocked_count if proto else 0,
            "forward_count": proto.forward_count if proto else 0,
            "last_intercept_domain": proto.last_intercept_domain if proto else "",
            "last_client_ip": proto.last_client_ip if proto else "",
        }

    def _ensure_loopback_ip(self) -> None:
        if self.bind_ip in ("0.0.0.0", "127.0.0.1"):
            return
        cmd = ["ip", "addr", "replace", f"{self.bind_ip}/32", "dev", "lo"]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            self._added_loopback = True
            logger.info("Bound %s/32 on loopback interface (lo)", self.bind_ip)
        else:
            logger.warning(
                "Could not add %s/32 to lo (%s). Ensure NET_ADMIN privilege is enabled.",
                self.bind_ip,
                res.stderr.strip(),
            )

    def _cleanup_loopback_ip(self) -> None:
        if not self._added_loopback:
            return
        subprocess.run(["ip", "addr", "del", f"{self.bind_ip}/32", "dev", "lo"], capture_output=True, check=False)
        self._added_loopback = False
        logger.info("Removed %s/32 from loopback interface (lo)", self.bind_ip)

    async def start(self) -> None:
        self._ensure_loopback_ip()
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind_ip, self.port))
        sock.setblocking(False)
        transport, protocol = await loop.create_datagram_endpoint(
            lambda: _DNSProtocol(self.target_ip, self.upstream_ip, loop, self.block_other_vendor_domains),
            sock=sock,
        )
        self._transport = transport
        self._protocol = protocol  # type: ignore[assignment]
        logger.info(
            "DNS responder listening on %s:%d (*mqtt*.hello-tech.com -> %s, upstream %s)",
            self.bind_ip,
            self.port,
            self.target_ip,
            self.upstream_ip,
        )

    async def stop(self) -> None:
        if self._transport:
            self._transport.close()
            self._transport = None
        self._protocol = None
        self._cleanup_loopback_ip()
