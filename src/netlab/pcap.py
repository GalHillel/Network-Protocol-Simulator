"""Writes the packets of a trace as pcapng, for Wireshark.

The payloads are the exact datagrams that crossed the link. The IP and UDP headers
are written here, because an application never sees the real ones: the addresses
are 10.0.0.1 for the client and 10.0.0.2 for the server. The file says so itself.
"""

from __future__ import annotations

import struct
from collections.abc import Iterable

from .impairment import UP
from .trace import Event

_RAW_IP = 101
_CLIENT, _SERVER = bytes([10, 0, 0, 1]), bytes([10, 0, 0, 2])
_PORTS = {"rudp": (50_000, 7878), "dns": (50_000, 53), "dhcp": (68, 67)}
NOTE = (
    "Exported by the Network Protocol Simulator from its own trace. The UDP payloads are the "
    "datagrams that reached the simulated link. The IP and UDP headers are reconstructed, not "
    "captured. A packet with a comment was lost or changed by the link."
)


def write_pcapng(events: Iterable[Event], started_at: float) -> bytes:
    out = bytearray(
        _block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1) + _options({1: NOTE}))
    )
    out += _block(1, struct.pack("<HHI", _RAW_IP, 0, 0) + _options({2: "simulated-link"}))
    for number, event in enumerate(events):
        if event.source != "link" or event.raw is None:
            continue
        data = event.data
        packet = _datagram(event.raw, event.proto, data["dir"] == UP, number & 0xFFFF)
        time_us = round((started_at + event.t) * 1_000_000)
        comment = ""
        if event.kind == "drop":
            comment = f"Lost on the link: {data['cause']}"
        elif data["copies"] > 1:
            comment = "The link delivered this twice"
        elif data["held_back"]:
            comment = "The link held this back, so later packets could overtake it"
        body = struct.pack(
            "<IIIII", 0, time_us >> 32, time_us & 0xFFFFFFFF, len(packet), len(packet)
        )
        body += _pad(packet) + (_options({1: comment}) if comment else b"")
        out += _block(6, body)
    return bytes(out)


def _datagram(payload: bytes, proto: str, up: bool, ident: int) -> bytes:
    client, server = _PORTS[proto]
    source, target = (_CLIENT, _SERVER) if up else (_SERVER, _CLIENT)
    ports = (client, server) if up else (server, client)
    length = 8 + len(payload)
    pseudo = source + target + struct.pack("!BBH", 0, 17, length)
    udp = struct.pack("!HHHH", *ports, length, 0)
    checksum = _checksum(pseudo + udp + payload) or 0xFFFF
    udp = struct.pack("!HHHH", *ports, length, checksum)
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + length, ident, 0x4000, 64, 17, 0, source, target
    )
    ip = ip[:10] + struct.pack("!H", _checksum(ip)) + ip[12:]
    return ip + udp + payload


def _checksum(data: bytes) -> int:
    """The Internet checksum (RFC 1071)."""
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def _pad(data: bytes) -> bytes:
    return data + bytes(-len(data) % 4)


def _options(items: dict[int, str]) -> bytes:
    out = b""
    for code, text in items.items():
        raw = text.encode("utf-8")
        out += struct.pack("<HH", code, len(raw)) + _pad(raw)
    return out + bytes(4)


def _block(kind: int, body: bytes) -> bytes:
    size = len(body) + 12
    return struct.pack("<II", kind, size) + body + struct.pack("<I", size)
