"""Wire protocol parsing and network discovery helpers for VirtualMic.

100% compatible with the Ariok12/VirtualMic Android app:
  UDP datagram layout:
    byte 0: 0xAA (magic)
    byte 1: 0xBB (magic)
    byte 2: channels (1 = mono, 2 = stereo)
    byte 3: rate_code (0 = 16000 Hz, 1 = 44100 Hz, 2 = 48000 Hz)
    bytes 4..N: raw signed 16-bit little-endian PCM (s16le)
"""

from __future__ import annotations

import ipaddress
import socket
import subprocess
from dataclasses import dataclass

MAGIC_0 = 0xAA
MAGIC_1 = 0xBB
HEADER_SIZE = 4
DEFAULT_PORT = 8765
SERVICE_TYPE = "_virtualmic._udp"

RATE_CODE_MAP = {
    0: 16000,
    1: 44100,
    2: 48000,
}

RATE_TO_CODE = {v: k for k, v in RATE_CODE_MAP.items()}


@dataclass(slots=True)
class ParsedPacket:
    channels: int
    sample_rate: int
    pcm: bytes
    has_header: bool


def parse_packet(
    data: bytes,
    default_channels: int = 2,
    default_rate: int = 48000,
) -> ParsedPacket | None:
    """Parse and validate an incoming UDP audio packet.

    Returns None for empty or irreparably malformed payloads.
    Trims trailing unaligned bytes so stereo s16le frame alignment is preserved.
    """
    if not data:
        return None

    has_header = False
    channels = default_channels
    sample_rate = default_rate
    payload = data

    if len(data) >= HEADER_SIZE and data[0] == MAGIC_0 and data[1] == MAGIC_1:
        has_header = True
        raw_ch = data[2]
        raw_rate = data[3]
        if raw_ch not in (1, 2):
            return None
        channels = raw_ch
        sample_rate = RATE_CODE_MAP.get(raw_rate, 48000)
        payload = data[HEADER_SIZE:]

    frame_bytes = 2 * channels
    aligned_len = (len(payload) // frame_bytes) * frame_bytes
    if aligned_len <= 0:
        return None
    if aligned_len != len(payload):
        payload = payload[:aligned_len]

    return ParsedPacket(
        channels=channels,
        sample_rate=sample_rate,
        pcm=payload,
        has_header=has_header,
    )


def build_packet(pcm: bytes, channels: int = 2, sample_rate: int = 48000) -> bytes:
    """Build a VirtualMic UDP packet (used for self-test and loopback tools)."""
    rate_code = RATE_TO_CODE.get(sample_rate, 2)
    header = bytes((MAGIC_0, MAGIC_1, 2 if channels >= 2 else 1, rate_code))
    return header + pcm


def get_local_ipv4_addresses() -> list[str]:
    """Return usable non-loopback local IPv4 addresses, best candidate first."""
    candidates: list[str] = []

    def add(ip_str: str) -> None:
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            return
        if addr.is_loopback or addr.is_unspecified or addr.is_multicast:
            return
        if ip_str not in candidates:
            candidates.append(ip_str)

    # 1. Preferred route IP (works without sending any packets)
    for target in (("10.255.255.255", 1), ("192.168.1.1", 80), ("8.8.8.8", 80)):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(target)
            add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            if sock is not None:
                sock.close()

    # 2. Enumerate via `ip -4 -o addr show` on Linux
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                idx = parts.index("inet")
                if idx + 1 < len(parts):
                    add(parts[idx + 1].split("/")[0])
    except (OSError, subprocess.SubprocessError):
        pass

    # 3. Hostname fallback
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass

    return candidates or ["127.0.0.1"]


def get_primary_ip() -> str:
    return get_local_ipv4_addresses()[0]
