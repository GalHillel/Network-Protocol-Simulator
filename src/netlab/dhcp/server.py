"""The server side of DORA: Discover, Offer, Request, Acknowledge."""

from __future__ import annotations

import ipaddress
import socket
import struct
from typing import Any

from ..net import Address, receive, send, udp_socket
from ..service import Service
from ..trace import NULL_TRACE, Trace
from .codec import DHCPFormatError, DHCPMessage, MessageType, Option, mac_text, pack_address
from .pool import LeasePool

_BATCH = 64
_NONE = "0.0.0.0"


class DHCPServer(Service):
    """Leases the addresses of one pool.

    Real clients have no address yet and use broadcast on ports 67 and 68. Here both
    sides are on loopback, so replies go straight to the socket that asked. The
    addresses in the leases are only data: no interface is ever configured.
    """

    name = "dhcp"

    def __init__(
        self,
        pool: LeasePool | None = None,
        address: Address = ("127.0.0.1", 0),
        *,
        server_id: str = "10.77.0.1",
        mask: str = "255.255.255.0",
        trace: Trace = NULL_TRACE,
    ) -> None:
        super().__init__(address, trace=trace)
        self.pool = pool or LeasePool()
        self.server_id = str(ipaddress.IPv4Address(server_id))
        self._mask = mask

    def _open(self) -> None:
        self._sock = udp_socket(self._requested)
        self.address = self._sock.getsockname()
        self._watch(self._sock, self._on_readable)

    def _on_readable(self, sock: socket.socket) -> None:
        for _ in range(_BATCH):
            item = receive(sock)
            if item is None:
                return
            data, address = item
            try:
                message = DHCPMessage.decode(data)
            except DHCPFormatError as error:
                self.trace.emit("server", "dhcp", "rejected", raw=data, why=str(error))
                continue
            if message.from_client:
                reply = self._answer(message)
                if reply is not None:
                    self._send(reply, address)

    def _answer(self, message: DHCPMessage) -> DHCPMessage | None:
        mac = message.mac
        if message.type is MessageType.DISCOVER:
            address = self.pool.offer(mac, message.address(Option.REQUESTED_ADDRESS))
            if address is None:
                # RFC 2131: stay silent, another server may have an address.
                self.trace.emit("server", "dhcp", "exhausted", mac=mac_text(mac))
                return None
            return self._grant(message, MessageType.OFFER, address)
        if message.type is MessageType.REQUEST:
            return self._on_request(message)
        if message.type is MessageType.RELEASE:
            done = self.pool.release(mac, message.ciaddr)
            self._note("released", mac, message.ciaddr, done)
        elif message.type is MessageType.DECLINE:
            declined = message.address(Option.REQUESTED_ADDRESS) or _NONE
            self._note("declined", mac, declined, self.pool.decline(mac, declined))
        return None

    def _note(self, kind: str, mac: bytes, address: str, done: bool) -> None:
        self.trace.emit("server", "dhcp", kind, mac=mac_text(mac), address=address, done=done)

    def _on_request(self, message: DHCPMessage) -> DHCPMessage | None:
        """SELECTING names a server, INIT-REBOOT an address, RENEWING uses ciaddr."""
        chosen = message.address(Option.SERVER_ID)
        if chosen is not None and chosen != self.server_id:
            self.pool.withdraw(message.mac)
            return None
        address = message.address(Option.REQUESTED_ADDRESS)
        if address is None and message.ciaddr != _NONE:
            address = message.ciaddr
        if address is not None and self.pool.confirm(message.mac, address):
            return self._grant(message, MessageType.ACK, address)
        return DHCPMessage(
            MessageType.NAK,
            message.xid,
            message.mac,
            from_client=False,
            options={
                Option.SERVER_ID: pack_address(self.server_id),
                Option.MESSAGE: b"this address is not yours to use",
            },
        )

    def _grant(self, message: DHCPMessage, kind: MessageType, address: str) -> DHCPMessage:
        lease = self.pool.lease_time
        return DHCPMessage(
            kind,
            message.xid,
            message.mac,
            from_client=False,
            ciaddr=message.ciaddr if kind is MessageType.ACK else _NONE,
            yiaddr=address,
            options={
                Option.SERVER_ID: pack_address(self.server_id),
                Option.LEASE_TIME: struct.pack("!I", lease),
                Option.RENEWAL_TIME: struct.pack("!I", lease // 2),
                Option.REBINDING_TIME: struct.pack("!I", lease * 7 // 8),
                Option.SUBNET_MASK: pack_address(self._mask),
                Option.ROUTER: pack_address(self.server_id),
                Option.DNS: pack_address(self.server_id),
            },
        )

    def _send(self, message: DHCPMessage, address: Address) -> None:
        data = message.encode()
        self.trace.emit("server", "dhcp", "send", raw=data, **describe(message))
        send(self._sock, data, address)


def describe(message: DHCPMessage) -> dict[str, Any]:
    """What a trace shows about a message."""
    addresses = (message.yiaddr, message.address(Option.REQUESTED_ADDRESS), message.ciaddr)
    return {
        "type": message.type.name,
        "xid": f"{message.xid:08x}",
        "mac": mac_text(message.mac),
        "address": next((a for a in addresses if a and a != _NONE), None),
        "lease": message.number(Option.LEASE_TIME),
    }
