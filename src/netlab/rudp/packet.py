"""The RUDP wire format, version 2. See docs/rudp.md.

 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+---------------+---------------+---------------+---------------+
|     magic  "RU" (0x5255)      |    version    |     type      |
+---------------+---------------+---------------+---------------+
|                          session id                           |
+-------------------------------+-------------------------------+
|        sequence number        |        payload length         |
+-------------------------------+-------------------------------+
|            CRC-32 of the header (CRC = 0) and payload         |
+---------------------------------------------------------------+
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum

MAGIC = b"RU"
VERSION = 2
HEADER = struct.Struct("!2sBBIHHI")
HEADER_SIZE = HEADER.size  # 16

SEQ_MODULO = 1 << 16
# Selective Repeat needs window <= SEQ_MODULO / 2 to tell old from new. The limit
# here is much lower: it bounds memory and keeps the ACK bitmap at 32 bytes.
MAX_WINDOW = 256
# 1500 (Ethernet) - 20 (IPv4) - 8 (UDP) - 16 (RUDP) = 1456. Rounded down.
MAX_CHUNK = 1400


class Type(IntEnum):
    OPEN = 1  # client: send me this file
    ACCEPT = 2  # server: here is its size and the first sequence number
    DATA = 3
    ACK = 4  # next sequence number I need, and a bitmap of later ones I have
    FIN = 5  # sender: that was all of it, and this is its hash
    FINACK = 6  # receiver: verified, or not
    RESET = 7  # this session is over because of an error


class Reason(IntEnum):
    NOT_FOUND = 1
    REFUSED = 2
    BUSY = 3
    TOO_LARGE = 4
    CANCELLED = 5
    PROTOCOL = 6
    GAVE_UP = 7


class PacketError(ValueError):
    """The datagram is not a valid RUDP packet and must be ignored."""


@dataclass(frozen=True, slots=True)
class Packet:
    type: Type
    session: int
    seq: int
    payload: bytes = b""

    def encode(self) -> bytes:
        fields = (MAGIC, VERSION, self.type, self.session, self.seq, len(self.payload))
        crc = zlib.crc32(self.payload, zlib.crc32(HEADER.pack(*fields, 0)))
        return HEADER.pack(*fields, crc) + self.payload

    @classmethod
    def decode(cls, data: bytes) -> Packet:
        if len(data) < HEADER_SIZE:
            raise PacketError(f"{len(data)} bytes is shorter than the header")
        magic, version, kind, session, seq, length, crc = HEADER.unpack_from(data)
        if magic != MAGIC:
            raise PacketError("not an RUDP packet")
        if version != VERSION:
            raise PacketError(f"version {version} is not supported")
        if length > MAX_CHUNK:
            raise PacketError(f"a payload of {length} bytes is over the limit")
        payload = data[HEADER_SIZE:]
        if len(payload) != length:
            raise PacketError(f"the header says {length} payload bytes, there are {len(payload)}")
        if zlib.crc32(payload, zlib.crc32(data[: HEADER_SIZE - 4] + bytes(4))) != crc:
            raise PacketError("the checksum does not match")
        try:
            return cls(Type(kind), session, seq, payload)
        except ValueError:
            raise PacketError(f"unknown packet type {kind}") from None


def wrap(index: int) -> int:
    """The 16 bits of a packet index that go on the wire."""
    return index % SEQ_MODULO


def unwrap(seq: int, near: int) -> int:
    """The index whose low 16 bits are ``seq`` and that is closest to ``near``.

    Both sides count packets without limit and only the wire wraps, the idea of
    serial number arithmetic in RFC 1982. Correct while the two sides are less than
    32768 packets apart, which the window guarantees.
    """
    half = SEQ_MODULO // 2
    return near + (seq - near + half) % SEQ_MODULO - half


# -- payloads of the control packets -------------------------------------------


def _unpack(layout: struct.Struct, payload: bytes, what: str) -> tuple[int, ...]:
    if len(payload) < layout.size:
        raise PacketError(f"the {what} payload is too short")
    return layout.unpack_from(payload)


@dataclass(frozen=True, slots=True)
class Open:
    window: int
    chunk: int
    name: str

    _LAYOUT = struct.Struct("!HH")

    def encode(self) -> bytes:
        return self._LAYOUT.pack(self.window, self.chunk) + self.name.encode("utf-8")

    @classmethod
    def decode(cls, payload: bytes) -> Open:
        window, chunk = _unpack(cls._LAYOUT, payload, "OPEN")
        try:
            name = payload[cls._LAYOUT.size :].decode("utf-8")
        except UnicodeDecodeError:
            raise PacketError("the file name is not UTF-8") from None
        if not 1 <= window <= MAX_WINDOW or not 1 <= chunk <= MAX_CHUNK:
            raise PacketError("the window or chunk size is out of range")
        return cls(window, chunk, name)


@dataclass(frozen=True, slots=True)
class Accept:
    window: int
    chunk: int
    size: int

    _LAYOUT = struct.Struct("!HHQ")

    def encode(self) -> bytes:
        return self._LAYOUT.pack(self.window, self.chunk, self.size)

    @classmethod
    def decode(cls, payload: bytes) -> Accept:
        return cls(*_unpack(cls._LAYOUT, payload, "ACCEPT"))


@dataclass(frozen=True, slots=True)
class Fin:
    size: int
    digest: bytes  # SHA-256 of the whole file

    _LAYOUT = struct.Struct("!Q32s")

    def encode(self) -> bytes:
        return self._LAYOUT.pack(self.size, self.digest)

    @classmethod
    def decode(cls, payload: bytes) -> Fin:
        size, digest = _unpack(cls._LAYOUT, payload, "FIN")
        return cls(size, digest)  # type: ignore[arg-type]


def encode_bitmap(expected: int, held: set[int] | dict[int, bytes]) -> bytes:
    """Bit i says that packet ``expected + 1 + i`` has arrived."""
    if not held:
        return b""
    bits = sum(1 << (index - expected - 1) for index in held)
    return bits.to_bytes((bits.bit_length() + 7) // 8, "little")


def decode_bitmap(expected: int, bitmap: bytes) -> set[int]:
    if len(bitmap) > MAX_WINDOW // 8:
        raise PacketError("the ACK bitmap is too long")
    bits = int.from_bytes(bitmap, "little")
    return {expected + 1 + i for i in range(bits.bit_length()) if bits >> i & 1}


def encode_reset(reason: Reason, message: str) -> bytes:
    return bytes([reason]) + message.encode("utf-8")[:200]


def decode_reset(payload: bytes) -> tuple[Reason, str]:
    try:
        return Reason(payload[0]), payload[1:].decode("utf-8", "replace")
    except (IndexError, ValueError):
        raise PacketError("the RESET payload is not valid") from None


def peek(data: bytes) -> tuple[str, int] | None:
    """Type and sequence number without checking the packet, for observers."""
    if len(data) < HEADER_SIZE or data[:2] != MAGIC:
        return None
    try:
        return Type(data[3]).name, int.from_bytes(data[8:10], "big")
    except ValueError:
        return None
