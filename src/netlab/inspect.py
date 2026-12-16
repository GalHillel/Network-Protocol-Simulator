"""Explains a recorded packet field by field, for the packet view."""

from __future__ import annotations

from typing import Any

from .dhcp.codec import DHCPFormatError, DHCPMessage, MessageType, Option
from .dns.codec import DNSFormatError, Message, RCode, type_name
from .rudp.packet import (
    HEADER_SIZE,
    Accept,
    Fin,
    Open,
    Packet,
    PacketError,
    Type,
    decode_bitmap,
    decode_reset,
)
from .trace import Event

_MAX_BYTES = 2048

Field = dict[str, Any]


def _field(name: str, start: int, length: int, value: object, note: str = "") -> Field:
    return {"name": name, "start": start, "length": length, "value": str(value), "note": note}


def explain(event: Event) -> dict[str, Any]:
    """The bytes of the packet and what each part of them means."""
    raw = event.raw or b""
    fields: list[Field] = []
    error = ""
    try:
        if event.proto == "rudp":
            fields = _rudp(raw)
        elif event.proto == "dns":
            fields = _dns(raw)
        elif event.proto == "dhcp":
            fields = _dhcp(raw)
    except (PacketError, DNSFormatError, DHCPFormatError) as problem:
        error = str(problem)
    return {
        "event": event.to_dict(),
        "hex": raw[:_MAX_BYTES].hex(),
        "size": len(raw),
        "fields": fields,
        "error": error,
    }


_TYPE_NOTES = {
    Type.OPEN: "The client asks for a file",
    Type.ACCEPT: "The server agrees and gives the first sequence number",
    Type.DATA: "One piece of the file",
    Type.ACK: "A receipt: the next piece the client needs",
    Type.FIN: "The sender has sent everything, and this is the file's hash",
    Type.FINACK: "The client checked the hash",
    Type.RESET: "One side ended the session because of an error",
}


def _rudp(raw: bytes) -> list[Field]:
    packet = Packet.decode(raw)
    crc = int.from_bytes(raw[12:16], "big")
    fields = [
        _field("Magic", 0, 2, raw[:2].decode("ascii"), "Marks an RUDP packet"),
        _field("Version", 2, 1, raw[2]),
        _field("Type", 3, 1, f"{packet.type.name} ({raw[3]})", _TYPE_NOTES[packet.type]),
        _field("Session", 4, 4, f"0x{packet.session:08x}", "Keeps transfers apart"),
        _field("Sequence number", 8, 2, packet.seq, "16 bits, so it returns to 0 after 65,535"),
        _field("Payload length", 10, 2, len(packet.payload)),
        _field("CRC-32", 12, 4, f"0x{crc:08x}", "Correct"),
    ]
    payload, start = packet.payload, HEADER_SIZE
    if packet.type is Type.OPEN:
        request = Open.decode(payload)
        fields += [
            _field("Window", start, 2, request.window, "Packets the client can keep"),
            _field("Chunk size", start + 2, 2, request.chunk),
            _field("File name", start + 4, len(payload) - 4, request.name),
        ]
    elif packet.type is Type.ACCEPT:
        accept = Accept.decode(payload)
        fields += [
            _field("Window", start, 2, accept.window),
            _field("Chunk size", start + 2, 2, accept.chunk),
            _field("File size", start + 4, 8, f"{accept.size:,} bytes"),
        ]
    elif packet.type is Type.ACK and payload:
        have = sorted(index - packet.seq for index in decode_bitmap(packet.seq, payload))
        value = ", ".join(f"+{offset}" for offset in have)
        fields.append(_field("Bitmap", start, len(payload), value, "Later packets that arrived"))
    elif packet.type is Type.FIN:
        fin = Fin.decode(payload)
        fields += [
            _field("File size", start, 8, f"{fin.size:,} bytes"),
            _field("SHA-256", start + 8, 32, fin.digest.hex()),
        ]
    elif packet.type is Type.FINACK:
        verdict = "Verified" if payload == b"\0" else "The hash is different"
        fields.append(_field("Result", start, 1, verdict))
    elif packet.type is Type.RESET:
        reason, message = decode_reset(payload)
        fields += [
            _field("Reason", start, 1, reason.name),
            _field("Message", start + 1, len(payload) - 1, message),
        ]
    elif packet.type is Type.DATA:
        fields.append(_field("File data", start, len(payload), f"{len(payload)} bytes"))
    return fields


def _dns(raw: bytes) -> list[Field]:
    message = Message.decode(raw)
    rcode = (
        RCode(message.rcode).name if message.rcode in RCode._value2member_map_ else message.rcode
    )
    flags = [
        name
        for name, on in (
            ("response", message.response),
            ("authoritative", message.authoritative),
            ("truncated", message.truncated),
            ("recursion wanted", message.recursion_desired),
            ("recursion available", message.recursion_available),
        )
        if on
    ]
    fields = [
        _field("ID", 0, 2, f"0x{message.id:04x}", "Connects the answer to its question"),
        _field("Flags", 2, 2, ", ".join(flags) or "none", f"Result: {rcode}"),
        _field("Questions", 4, 2, len(message.questions)),
        _field("Answers", 6, 2, len(message.answers)),
        _field("Authority records", 8, 2, len(message.authority)),
        _field("Additional records", 10, 2, len(message.additional)),
    ]
    rest = len(raw) - 12
    for question in message.questions:
        fields.append(_field("Question", 12, rest, f"{question.name} {type_name(question.type)}"))
    for name, records in (("Answer", message.answers), ("Authority", message.authority)):
        for record in records:
            item = record.to_dict()
            value = f"{item['name']} {item['type']} {item['data']}"
            fields.append(_field(name, 12, rest, value, f"Keep for {record.ttl} s"))
    return fields


_OPTION_NAMES = {
    Option.SUBNET_MASK: "Subnet mask",
    Option.ROUTER: "Router",
    Option.DNS: "DNS server",
    Option.REQUESTED_ADDRESS: "Requested address",
    Option.LEASE_TIME: "Lease time",
    Option.SERVER_ID: "Server",
    Option.MESSAGE: "Message",
    Option.RENEWAL_TIME: "Renew after",
    Option.REBINDING_TIME: "Rebind after",
}
_TIMES = (Option.LEASE_TIME, Option.RENEWAL_TIME, Option.REBINDING_TIME)
_DHCP_NOTES = {
    MessageType.DISCOVER: "Is there a server?",
    MessageType.OFFER: "You could have this address",
    MessageType.REQUEST: "I want that address",
    MessageType.ACK: "It is yours until the lease ends",
    MessageType.NAK: "You cannot use that address",
    MessageType.RELEASE: "I do not need it any more",
    MessageType.DECLINE: "Someone already uses this address",
}


def _dhcp(raw: bytes) -> list[Field]:
    message = DHCPMessage.decode(raw)
    direction = "request" if message.from_client else "reply"
    fields = [
        _field("Operation", 0, 1, f"{raw[0]} ({direction})"),
        _field("Transaction", 4, 4, f"0x{message.xid:08x}", "The same in all four messages"),
        _field("Client address", 12, 4, message.ciaddr, "What the client uses now"),
        _field("Your address", 16, 4, message.yiaddr, "What the server gives"),
        _field("Hardware address", 28, 6, message.mac.hex(":")),
        _field("Magic cookie", 236, 4, raw[236:240].hex(), "The options begin after it"),
    ]
    at = 240
    while at < len(raw) and raw[at] != 255:
        if raw[at] == 0:
            at += 1
            continue
        code, length = raw[at], raw[at + 1]
        value = raw[at + 2 : at + 2 + length]
        if code == Option.MESSAGE_TYPE:
            note = _DHCP_NOTES.get(message.type, "")
            fields.append(_field("Message type", at, length + 2, message.type.name, note))
        else:
            name = _OPTION_NAMES.get(code, f"Option {code}")  # type: ignore[call-overload]
            if code in _TIMES:
                text = f"{int.from_bytes(value, 'big')} s"
            elif code == Option.MESSAGE:
                text = value.decode("utf-8", "replace")
            elif length == 4:
                text = ".".join(map(str, value))
            else:
                text = value.hex()
            fields.append(_field(name, at, length + 2, text))
        at += 2 + length
    return fields
