"""The client side of DORA."""

from __future__ import annotations

import secrets
import socket
import time
from dataclasses import dataclass

from ..net import Address
from ..trace import NULL_TRACE, Trace
from .codec import DHCPFormatError, DHCPMessage, MessageType, Option, pack_address
from .server import describe


class DHCPError(Exception):
    """No lease, because the server refused or because it was silent."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


@dataclass(frozen=True, slots=True)
class Lease:
    address: str
    mask: str
    server_id: str
    seconds: int


class _Exchange:
    """Sends a message again until an answer with the same transaction id arrives."""

    def __init__(
        self, server: Address, mac: bytes, timeout: float, tries: int, trace: Trace
    ) -> None:
        if len(mac) != 6:
            raise ValueError("a hardware address has 6 bytes")
        self.mac = mac
        self.xid = secrets.randbits(32)
        self._timeout = timeout
        self._tries = tries
        self._trace = trace
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.connect(server)

    def __enter__(self) -> _Exchange:
        return self

    def __exit__(self, *_: object) -> None:
        self._sock.close()

    def message(
        self, kind: MessageType, options: dict[int, bytes], ciaddr: str = "0.0.0.0"
    ) -> DHCPMessage:
        return DHCPMessage(kind, self.xid, self.mac, ciaddr=ciaddr, options=options)

    def tell(self, message: DHCPMessage) -> None:
        data = message.encode()
        self._trace.emit("client", "dhcp", "send", raw=data, **describe(message))
        try:
            self._sock.send(data)
        except ConnectionError:  # the port was closed a moment ago; try again later
            pass

    def ask(self, message: DHCPMessage, *wanted: MessageType) -> DHCPMessage:
        for attempt in range(self._tries):
            self.tell(message)
            # Doubling, as RFC 2131 asks, so a busy server is not flooded.
            deadline = time.monotonic() + self._timeout * 2**attempt
            while (left := deadline - time.monotonic()) > 0:
                self._sock.settimeout(left)
                try:
                    answer = DHCPMessage.decode(self._sock.recv(2048))
                except (TimeoutError, DHCPFormatError):
                    continue
                except ConnectionError:
                    time.sleep(min(left, 0.05))
                    continue
                ours = answer.xid == self.xid and answer.mac == self.mac and not answer.from_client
                if ours and answer.type in wanted:
                    return answer
        self._trace.emit("client", "dhcp", "failed", why="no answer")
        raise DHCPError(f"no answer to {message.type.name} after {self._tries} attempts")

    def finish(self, answer: DHCPMessage) -> Lease:
        if answer.type is MessageType.NAK:
            self._trace.emit("client", "dhcp", "failed", why="refused")
            raise DHCPError("the server refused the address", refused=True)
        lease = Lease(
            answer.yiaddr,
            answer.address(Option.SUBNET_MASK) or "",
            answer.address(Option.SERVER_ID) or "",
            answer.number(Option.LEASE_TIME) or 0,
        )
        self._trace.emit("client", "dhcp", "bound", address=lease.address, lease=lease.seconds)
        return lease


def acquire(
    server: Address,
    mac: bytes,
    *,
    wanted: str | None = None,
    timeout: float = 0.5,
    tries: int = 3,
    trace: Trace = NULL_TRACE,
) -> Lease:
    """The full exchange: DISCOVER, OFFER, REQUEST, ACK."""
    with _Exchange(server, mac, timeout, tries, trace) as exchange:
        hint: dict[int, bytes] = {}
        if wanted:
            hint[Option.REQUESTED_ADDRESS] = pack_address(wanted)
        discover = exchange.message(MessageType.DISCOVER, hint)
        offer = exchange.ask(discover, MessageType.OFFER)
        chosen: dict[int, bytes] = {Option.REQUESTED_ADDRESS: pack_address(offer.yiaddr)}
        if Option.SERVER_ID in offer.options:
            chosen[Option.SERVER_ID] = offer.options[Option.SERVER_ID]
        request = exchange.message(MessageType.REQUEST, chosen)
        return exchange.finish(exchange.ask(request, MessageType.ACK, MessageType.NAK))


def renew(
    server: Address,
    mac: bytes,
    lease: Lease,
    *,
    timeout: float = 0.5,
    tries: int = 3,
    trace: Trace = NULL_TRACE,
) -> Lease:
    """Extend a lease that is in use: one REQUEST with the address in ``ciaddr``."""
    with _Exchange(server, mac, timeout, tries, trace) as exchange:
        request = exchange.message(MessageType.REQUEST, {}, ciaddr=lease.address)
        return exchange.finish(exchange.ask(request, MessageType.ACK, MessageType.NAK))


def release(server: Address, mac: bytes, lease: Lease, *, trace: Trace = NULL_TRACE) -> None:
    """Give the address back. DHCP has no answer to this message."""
    with _Exchange(server, mac, 0, 0, trace) as exchange:
        identity: dict[int, bytes] = {Option.SERVER_ID: pack_address(lease.server_id)}
        exchange.tell(exchange.message(MessageType.RELEASE, identity, ciaddr=lease.address))
