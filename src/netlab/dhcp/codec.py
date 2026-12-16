"""DHCP messages on the wire (RFC 2131, options from RFC 2132)."""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass, field
from enum import IntEnum

# op htype hlen hops, xid, secs flags, ciaddr yiaddr siaddr giaddr, chaddr sname file
_FIXED = struct.Struct("!BBBBIHH4s4s4s4s16s64s128s")
_COOKIE = b"\x63\x82\x53\x63"  # at byte 236, straight after the fixed part
MIN_SIZE = 300  # BOOTP messages are never shorter (RFC 1542)


class MessageType(IntEnum):
    DISCOVER = 1
    OFFER = 2
    REQUEST = 3
    DECLINE = 4
    ACK = 5
    NAK = 6
    RELEASE = 7
    INFORM = 8


class Option(IntEnum):
    SUBNET_MASK = 1
    ROUTER = 3
    DNS = 6
    REQUESTED_ADDRESS = 50
    LEASE_TIME = 51
    MESSAGE_TYPE = 53
    SERVER_ID = 54
    MESSAGE = 56
    RENEWAL_TIME = 58
    REBINDING_TIME = 59


class DHCPFormatError(ValueError):
    """The bytes are not a valid DHCP message."""


@dataclass(frozen=True, slots=True)
class DHCPMessage:
    type: MessageType
    xid: int
    mac: bytes
    from_client: bool = True
    ciaddr: str = "0.0.0.0"  # the address the client already uses
    yiaddr: str = "0.0.0.0"  # "your" address: what the server gives
    options: dict[int, bytes] = field(default_factory=dict)

    def encode(self) -> bytes:
        fixed = _FIXED.pack(
            1 if self.from_client else 2,
            1,  # Ethernet
            6,
            0,
            self.xid,
            0,
            0,
            pack_address(self.ciaddr),
            pack_address(self.yiaddr),
            bytes(4),
            bytes(4),
            self.mac,
            b"",
            b"",
        )
        out = bytearray(fixed + _COOKIE)
        for code, value in {Option.MESSAGE_TYPE: bytes([self.type]), **self.options}.items():
            if not 0 < code < 255 or len(value) > 255:
                raise ValueError(f"option {code} cannot be written")
            out += bytes([code, len(value)]) + value
        out.append(255)
        return bytes(out.ljust(MIN_SIZE, b"\0"))

    @classmethod
    def decode(cls, data: bytes) -> DHCPMessage:
        if len(data) < _FIXED.size + len(_COOKIE):
            raise DHCPFormatError("the message is cut short")
        op, htype, hlen, _, xid, _, _, ciaddr, yiaddr, _, _, chaddr, _, _ = _FIXED.unpack_from(data)
        if op not in (1, 2) or htype != 1 or hlen != 6:
            raise DHCPFormatError("only Ethernet addresses are supported")
        if data[_FIXED.size : _FIXED.size + 4] != _COOKIE:
            raise DHCPFormatError("the magic cookie is missing")
        options = _read_options(data[_FIXED.size + 4 :])
        try:
            kind = MessageType(options.pop(Option.MESSAGE_TYPE)[0])
        except (KeyError, IndexError, ValueError):
            raise DHCPFormatError("the message type is missing or unknown") from None
        return cls(
            kind,
            xid,
            chaddr[:6],
            op == 1,
            str(ipaddress.IPv4Address(ciaddr)),
            str(ipaddress.IPv4Address(yiaddr)),
            options,
        )

    def address(self, option: Option) -> str | None:
        value = self.options.get(option)
        return str(ipaddress.IPv4Address(value)) if value and len(value) == 4 else None

    def number(self, option: Option) -> int | None:
        value = self.options.get(option)
        return int.from_bytes(value, "big") if value and len(value) == 4 else None


def _read_options(data: bytes) -> dict[int, bytes]:
    options: dict[int, bytes] = {}
    at = 0
    while at < len(data):
        code = data[at]
        if code == 255:
            return options
        if code == 0:
            at += 1
            continue
        if at + 1 >= len(data) or at + 2 + data[at + 1] > len(data):
            raise DHCPFormatError("an option is cut short")
        end = at + 2 + data[at + 1]
        # An option that appears twice is one long option (RFC 3396).
        options[code] = options.get(code, b"") + data[at + 2 : end]
        at = end
    raise DHCPFormatError("the options have no end")


def pack_address(address: str) -> bytes:
    return ipaddress.IPv4Address(address).packed


def mac_text(mac: bytes) -> str:
    return mac.hex(":")
