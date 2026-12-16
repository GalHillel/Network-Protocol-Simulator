"""DNS messages on the wire (RFC 1035, AAAA from RFC 3596).

Record types: A, AAAA, CNAME, NS, TXT and SOA. Any other type is kept as raw bytes.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass, field, replace
from enum import IntEnum

MAX_UDP = 512  # without EDNS
_HEADER = struct.Struct("!HHHHHH")
CLASS_IN = 1
_MAX_JUMPS = 32


class RType(IntEnum):
    A = 1
    NS = 2
    CNAME = 5
    SOA = 6
    TXT = 16
    AAAA = 28


class RCode(IntEnum):
    NOERROR = 0
    FORMERR = 1
    SERVFAIL = 2
    NXDOMAIN = 3
    NOTIMP = 4
    REFUSED = 5


class DNSFormatError(ValueError):
    """The bytes are not a valid DNS message."""


@dataclass(frozen=True, slots=True)
class SOA:
    mname: str
    rname: str
    serial: int
    refresh: int
    retry: int
    expire: int
    minimum: int

    def __str__(self) -> str:
        return f"{self.mname} {self.rname} {self.serial}"


@dataclass(frozen=True, slots=True)
class Question:
    name: str
    type: int
    cls: int = CLASS_IN

    def key(self) -> tuple[str, int]:
        return normal(self.name), self.type


@dataclass(frozen=True, slots=True)
class Record:
    name: str
    type: int
    ttl: int
    data: str | SOA | bytes

    def to_dict(self) -> dict[str, object]:
        data = self.data.hex() if isinstance(self.data, bytes) else str(self.data)
        return {"name": self.name, "type": type_name(self.type), "ttl": self.ttl, "data": data}


@dataclass(frozen=True, slots=True)
class Message:
    id: int
    questions: tuple[Question, ...] = ()
    answers: tuple[Record, ...] = ()
    authority: tuple[Record, ...] = ()
    additional: tuple[Record, ...] = ()
    response: bool = False
    opcode: int = 0
    authoritative: bool = False
    truncated: bool = False
    recursion_desired: bool = True
    recursion_available: bool = False
    rcode: int = RCode.NOERROR

    def reply(
        self,
        rcode: int = RCode.NOERROR,
        *,
        answers: tuple[Record, ...] = (),
        authority: tuple[Record, ...] = (),
        authoritative: bool = False,
    ) -> Message:
        """An answer to this query."""
        return Message(
            self.id,
            self.questions,
            answers,
            authority,
            response=True,
            opcode=self.opcode,
            authoritative=authoritative,
            recursion_desired=self.recursion_desired,
            rcode=rcode,
        )

    def encode(self, limit: int | None = None) -> bytes:
        """The wire form. If it is over ``limit``, only the question with TC set."""
        flags = (
            self.response << 15
            | self.opcode << 11
            | self.authoritative << 10
            | self.truncated << 9
            | self.recursion_desired << 8
            | self.recursion_available << 7
            | self.rcode
        )
        sections = (self.answers, self.authority, self.additional)
        writer = _Writer()
        writer.out += _HEADER.pack(self.id, flags, len(self.questions), *map(len, sections))
        for question in self.questions:
            writer.name(question.name)
            writer.out += struct.pack("!HH", question.type, question.cls)
        for section in sections:
            for record in section:
                writer.record(record)
        if limit is not None and len(writer.out) > limit:
            cut = replace(self, answers=(), authority=(), additional=(), truncated=True)
            return cut.encode()
        return bytes(writer.out)

    @classmethod
    def decode(cls, data: bytes) -> Message:
        try:
            return _decode(data)
        except (struct.error, IndexError, UnicodeDecodeError, ipaddress.AddressValueError):
            raise DNSFormatError("the message is cut short or damaged") from None


def type_name(number: int) -> str:
    try:
        return RType(number).name
    except ValueError:
        return f"TYPE{number}"


def normal(name: str) -> str:
    """Lower case, without the final dot. DNS names ignore case."""
    return name.rstrip(".").lower()


def _labels(name: str) -> list[bytes]:
    name = name.rstrip(".")
    try:
        labels = [label.encode("ascii") for label in name.split(".")] if name else []
    except UnicodeEncodeError:
        raise ValueError(f"{name!r} is not ASCII; use its xn-- form") from None
    if any(not 1 <= len(label) <= 63 for label in labels):
        raise ValueError(f"{name!r} has an empty label or one over 63 bytes")
    if sum(len(label) + 1 for label in labels) + 1 > 255:
        raise ValueError(f"{name!r} is over 255 bytes")
    return labels


@dataclass(slots=True)
class _Writer:
    out: bytearray = field(default_factory=bytearray)
    _places: dict[tuple[bytes, ...], int] = field(default_factory=dict)

    def name(self, name: str) -> None:
        """Write a name, pointing to an earlier copy of its ending if there is one."""
        labels = _labels(name)
        for i in range(len(labels)):
            ending = tuple(label.lower() for label in labels[i:])
            if (place := self._places.get(ending)) is not None:
                self.out += struct.pack("!H", 0xC000 | place)
                return
            if len(self.out) < 0x4000:
                self._places[ending] = len(self.out)
            self.out += bytes([len(labels[i])]) + labels[i]
        self.out.append(0)

    def record(self, record: Record) -> None:
        self.name(record.name)
        self.out += struct.pack("!HHI", record.type, CLASS_IN, record.ttl)
        at = len(self.out)
        self.out += b"\0\0"
        self._data(record)
        struct.pack_into("!H", self.out, at, len(self.out) - at - 2)

    def _data(self, record: Record) -> None:
        data = record.data
        if isinstance(data, bytes):
            self.out += data
        elif isinstance(data, SOA):
            self.name(data.mname)
            self.name(data.rname)
            self.out += struct.pack(
                "!IIIII", data.serial, data.refresh, data.retry, data.expire, data.minimum
            )
        elif record.type == RType.A:
            self.out += ipaddress.IPv4Address(data).packed
        elif record.type == RType.AAAA:
            self.out += ipaddress.IPv6Address(data).packed
        elif record.type in (RType.CNAME, RType.NS):
            self.name(data)
        elif record.type == RType.TXT:
            raw = data.encode("utf-8")
            for i in range(0, max(len(raw), 1), 255):
                piece = raw[i : i + 255]
                self.out += bytes([len(piece)]) + piece
        else:
            raise ValueError(f"cannot write {type_name(record.type)} from text")


def _decode(data: bytes) -> Message:
    ident, flags, *counts = _HEADER.unpack_from(data)
    position = _HEADER.size
    questions: list[Question] = []
    for _ in range(counts[0]):
        name, position = _read_name(data, position)
        kind, cls = struct.unpack_from("!HH", data, position)
        position += 4
        questions.append(Question(name, kind, cls))
    sections: list[tuple[Record, ...]] = []
    for count in counts[1:]:
        records: list[Record] = []
        for _ in range(count):
            record, position = _read_record(data, position)
            records.append(record)
        sections.append(tuple(records))
    return Message(
        ident,
        tuple(questions),
        answers=sections[0],
        authority=sections[1],
        additional=sections[2],
        response=bool(flags >> 15),
        opcode=flags >> 11 & 0xF,
        authoritative=bool(flags & 0x400),
        truncated=bool(flags & 0x200),
        recursion_desired=bool(flags & 0x100),
        recursion_available=bool(flags & 0x80),
        rcode=flags & 0xF,
    )


def _read_name(data: bytes, position: int) -> tuple[str, int]:
    """The name at ``position`` and where the next field begins."""
    labels: list[str] = []
    after = -1
    size = jumps = 0
    while True:
        length = data[position]
        if length & 0xC0 == 0xC0:
            target = (length & 0x3F) << 8 | data[position + 1]
            if after < 0:
                after = position + 2
            jumps += 1
            # Only backwards and only so many times, or a loop would never end.
            if target >= position or jumps > _MAX_JUMPS:
                raise DNSFormatError("a compression pointer does not point back")
            position = target
        elif length & 0xC0:
            raise DNSFormatError("unknown label type")
        elif length == 0:
            return ".".join(labels), after if after >= 0 else position + 1
        else:
            size += length + 1
            if size > 254:
                raise DNSFormatError("a name is over 255 bytes")
            label = data[position + 1 : position + 1 + length]
            if len(label) != length:
                raise DNSFormatError("a name is cut short")
            if b"." in label:  # legal on the wire, but our names are dotted text
                raise DNSFormatError("a label with a dot in it is not supported")
            labels.append(label.decode("ascii"))
            position += 1 + length


def _read_record(data: bytes, position: int) -> tuple[Record, int]:
    name, position = _read_name(data, position)
    kind, _class, ttl, length = struct.unpack_from("!HHIH", data, position)
    position += 10
    end = position + length
    raw = data[position:end]
    if len(raw) != length:
        raise DNSFormatError("a record is cut short")
    if ttl >> 31:  # RFC 2181: the top bit must be zero, and if it is not the TTL is 0
        ttl = 0
    value: str | SOA | bytes = raw
    if kind == RType.A:
        value = str(ipaddress.IPv4Address(raw))
    elif kind == RType.AAAA:
        value = str(ipaddress.IPv6Address(raw))
    elif kind in (RType.CNAME, RType.NS):
        value, stop = _read_name(data, position)
        if stop != end:
            raise DNSFormatError("a record has the wrong length")
    elif kind == RType.TXT:
        parts, at = [], 0
        while at < length:
            parts.append(raw[at + 1 : at + 1 + raw[at]])
            at += 1 + raw[at]
        value = b"".join(parts).decode("utf-8", "replace")
    elif kind == RType.SOA:
        mname, at = _read_name(data, position)
        rname, at = _read_name(data, at)
        value = SOA(mname, rname, *struct.unpack_from("!IIIII", data, at))
        if at + 20 != end:
            raise DNSFormatError("a record has the wrong length")
    return Record(name, kind, ttl, value), end
