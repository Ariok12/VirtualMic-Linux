"""Zero-dependency mDNS / DNS-SD publisher for VirtualMic Android auto-discovery.

Primary backend: `avahi-publish` (native Linux Avahi daemon).
Fallback backend: minimal pure-Python multicast UDP responder (224.0.0.251:5353)
so discovery still works even when avahi-daemon isn't running.
"""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import threading
import time

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353


def _encode_name(name: str) -> bytes:
    parts = [p for p in name.strip(".").split(".") if p]
    out = bytearray()
    for part in parts:
        raw = part.encode("utf-8")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def _decode_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_offset = offset
    seen: set[int] = set()
    while offset < len(packet):
        if offset in seen:
            break
        seen.add(offset)
        length = packet[offset]
        if length == 0:
            offset += 1
            break
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(packet):
                break
            ptr = ((length & 0x3F) << 8) | packet[offset + 1]
            if not jumped:
                orig_offset = offset + 2
                jumped = True
            offset = ptr
            continue
        offset += 1
        labels.append(packet[offset : offset + length].decode("utf-8", errors="ignore"))
        offset += length
    return ".".join(labels).lower(), (orig_offset if jumped else offset)


class _PurePythonMdnsResponder:
    """Tiny RFC 6762 responder advertising one _virtualmic._udp.local. service."""

    def __init__(self, service_name: str, service_type: str, ip: str, port: int) -> None:
        self.service_name = service_name
        self.service_type = f"{service_type.strip('.')}.local."
        self.instance_fqdn = f"{service_name}.{self.service_type}"
        self.host_fqdn = "virtualmic-linux.local."
        self.ip = ip
        self.port = port
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    def _build_response(self, ttl: int = 120) -> bytes:
        header = struct.pack("!HHHHHH", 0, 0x8400, 0, 4, 0, 0)
        ptr_rr = (
            _encode_name(self.service_type)
            + struct.pack("!HHI", 12, 1, ttl)
            + struct.pack("!H", len(_encode_name(self.instance_fqdn)))
            + _encode_name(self.instance_fqdn)
        )
        srv_rdata = struct.pack("!HHH", 0, 0, self.port) + _encode_name(self.host_fqdn)
        srv_rr = (
            _encode_name(self.instance_fqdn)
            + struct.pack("!HHI", 33, 0x8001, ttl)
            + struct.pack("!H", len(srv_rdata))
            + srv_rdata
        )
        txt_bytes = b"\x05ver=2"
        txt_rr = (
            _encode_name(self.instance_fqdn)
            + struct.pack("!HHI", 16, 0x8001, ttl)
            + struct.pack("!H", len(txt_bytes))
            + txt_bytes
        )
        a_rdata = socket.inet_aton(self.ip)
        a_rr = (
            _encode_name(self.host_fqdn)
            + struct.pack("!HHI", 1, 0x8001, ttl)
            + struct.pack("!H", len(a_rdata))
            + a_rdata
        )
        return header + ptr_rr + srv_rr + txt_rr + a_rr

    def start(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", MDNS_PORT))
            mreq = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.settimeout(0.5)
            self._sock = sock
        except OSError:
            return False

        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="virtualmic-mdns")
        self._thread.start()
        return True

    def _run(self) -> None:
        sock = self._sock
        if sock is None:
            return
        targets = {
            self.service_type.strip(".").lower(),
            self.instance_fqdn.strip(".").lower(),
            self.host_fqdn.strip(".").lower(),
            "_services._dns-sd._udp.local",
        }
        announce_pkt = self._build_response(ttl=120)
        # Initial multicast announcement burst
        for _ in range(2):
            try:
                sock.sendto(announce_pkt, (MDNS_GROUP, MDNS_PORT))
            except OSError:
                break
            if self._stop.wait(0.25):
                break

        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 12:
                continue
            flags, qdcount = struct.unpack("!HH", data[2:6])
            if flags & 0x8000:
                continue  # Ignore responses
            offset = 12
            matched = False
            for _ in range(qdcount):
                qname, offset = _decode_name(data, offset)
                if offset + 4 > len(data):
                    break
                offset += 4
                if qname in targets:
                    matched = True
                    break
            if matched:
                try:
                    sock.sendto(announce_pkt, (MDNS_GROUP, MDNS_PORT))
                except OSError:
                    pass
                try:
                    sock.sendto(announce_pkt, addr)
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.sendto(self._build_response(ttl=0), (MDNS_GROUP, MDNS_PORT))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


class MdnsPublisher:
    """Publishes _virtualmic._udp service via Avahi or pure-Python mDNS fallback."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._fallback: _PurePythonMdnsResponder | None = None
        self.backend_name: str = "Disabled"

    def start(self, service_name: str, service_type: str, ip: str, port: int) -> bool:
        self.stop()
        # Ensure service name contains "VirtualMic" so Android NsdHelper matches it.
        if "VirtualMic" not in service_name:
            service_name = f"VirtualMic {service_name}".strip()

        avahi = shutil.which("avahi-publish")
        if avahi:
            try:
                proc = subprocess.Popen(
                    [avahi, "-s", service_name, service_type, str(port), "ver=2", "platform=linux"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                time.sleep(0.2)
                if proc.poll() is None:
                    self._proc = proc
                    self.backend_name = "Avahi"
                    return True
                try:
                    proc.kill()
                except OSError:
                    pass
            except OSError:
                pass

        # Fallback to stdlib pure-Python mDNS responder
        responder = _PurePythonMdnsResponder(service_name, service_type, ip, port)
        if responder.start():
            self._fallback = responder
            self.backend_name = "Built-in mDNS"
            return True

        self.backend_name = "Unavailable"
        return False

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
        if self._fallback is not None:
            self._fallback.stop()
            self._fallback = None
        self.backend_name = "Stopped"
