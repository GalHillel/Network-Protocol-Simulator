"""The sending side: many sessions on one UDP socket and one thread."""

from __future__ import annotations

import logging
import secrets
import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..files import NameRefused, shared_file
from ..net import Address, receive, send, udp_socket
from ..service import Service
from ..trace import NULL_TRACE, Trace
from .engine import Config, Sender, State
from .packet import (
    Accept,
    Open,
    Packet,
    PacketError,
    Reason,
    Type,
    encode_reset,
    wrap,
)

log = logging.getLogger("netlab.rudp")

_BATCH = 64  # datagrams read before timers get a turn
_REMEMBER = 10.0  # seconds a closed session is kept, so a late OPEN cannot restart it

Key = tuple[Address, int]


@dataclass(slots=True)
class _Session:
    """One transfer. The address and the session id together identify it."""

    address: Address
    name: str
    accept: Packet
    sender: Sender
    file: BinaryIO
    confirmed: bool = False  # the client has answered ACCEPT, so its address is real
    accept_sends: int = 0
    accept_deadline: float = 0.0


class RUDPServer(Service):
    """Serves the files of one folder.

    Every session is touched only by the event-loop thread. There is no lock and no
    per-packet thread, so an ACK cannot race the code that waits for it.
    """

    name = "rudp"

    def __init__(
        self,
        root: Path,
        address: Address = ("127.0.0.1", 0),
        *,
        config: Config | None = None,
        max_sessions: int = 64,
        trace: Trace = NULL_TRACE,
        first_seq: Callable[[], int] = lambda: secrets.randbelow(1 << 16),
    ) -> None:
        super().__init__(address, trace=trace)
        self.root = root
        self.config = config or Config(window=64)
        self.max_sessions = max_sessions
        self._first_seq = first_seq
        self._sessions: dict[Key, _Session] = {}
        self._closed: dict[Key, float] = {}
        self.rejected = 0

    @property
    def sessions(self) -> int:
        return len(self._sessions)

    def _open(self) -> None:
        self._sock = udp_socket(self._requested)
        self.address = self._sock.getsockname()
        self._watch(self._sock, self._on_readable)

    def _close(self) -> None:
        for session in self._sessions.values():
            if session.sender.state is not State.DONE:
                self._send(session.sender.cancel("the server is stopping"), session.address)
            session.file.close()
        self._sessions.clear()
        self._closed.clear()

    # -- packets in ----------------------------------------------------------

    def _on_readable(self, sock: socket.socket) -> None:
        for _ in range(_BATCH):
            item = receive(sock)
            if item is None:
                return
            data, address = item
            try:
                self._on_packet(Packet.decode(data), address)
            except PacketError as error:
                self.rejected += 1
                self.trace.emit("server", "rudp", "rejected", raw=data, why=str(error))

    def _on_packet(self, packet: Packet, address: Address) -> None:
        key = (address, packet.session)
        session = self._sessions.get(key)
        if packet.type is Type.OPEN:
            if session is not None:
                if not session.confirmed:  # our ACCEPT was lost
                    self._send(session.accept, address)
            elif key not in self._closed:
                self._on_open(packet, address, key)
            return
        if session is None:
            return
        now = self.clock()
        if not session.confirmed and packet.type is not Type.RESET:
            if packet.type is not Type.ACK or packet.seq != session.accept.seq:
                return
            session.confirmed = True
            self.trace.emit("server", "rudp", "state", session=packet.session, state="sending")
        session.sender.on_packet(packet, now)

    def _on_open(self, packet: Packet, address: Address, key: Key) -> None:
        request = Open.decode(packet.payload)
        refusal: tuple[Reason, str] | None = None
        file: BinaryIO | None = None
        size = 0
        if len(self._sessions) >= self.max_sessions:
            refusal = Reason.BUSY, "the server has too many sessions"
        else:
            try:
                path = shared_file(self.root, request.name)
                size = path.stat().st_size
                file = open(path, "rb")
            except NameRefused as error:
                refusal = Reason.REFUSED, str(error)
            except FileNotFoundError:
                refusal = Reason.NOT_FOUND, "there is no such file"
            except OSError:
                refusal = Reason.REFUSED, "the file cannot be read"
            else:
                if size > self.config.max_file:
                    file.close()
                    refusal = Reason.TOO_LARGE, "the file is over the size limit"
        if refusal is not None or file is None:
            reason, message = refusal or (Reason.REFUSED, "the file cannot be read")
            self.trace.emit("server", "rudp", "refused", session=packet.session, reason=reason.name)
            self._send(
                Packet(Type.RESET, packet.session, 0, encode_reset(reason, message)), address
            )
            return
        config = Config(
            window=min(request.window, self.config.window),
            chunk=min(request.chunk, self.config.chunk),
            initial_rto=self.config.initial_rto,
            min_rto=self.config.min_rto,
            max_rto=self.config.max_rto,
            max_retries=self.config.max_retries,
            fast_retransmit=self.config.fast_retransmit,
        )
        first = self._first_seq()
        accept = Accept(config.window, config.chunk, size)
        self._sessions[key] = _Session(
            address=address,
            name=request.name,
            accept=Packet(Type.ACCEPT, packet.session, wrap(first), accept.encode()),
            sender=Sender(packet.session, first, file.read, config, trace=self.trace),
            file=file,
        )
        self.trace.emit(
            "server",
            "rudp",
            "open",
            session=packet.session,
            name=request.name,
            size=size,
            window=config.window,
            chunk=config.chunk,
            first_seq=wrap(first),
        )

    # -- packets out ---------------------------------------------------------

    def _tick(self, now: float) -> float | None:
        deadlines: list[float] = []
        for key, session in list(self._sessions.items()):
            sender = session.sender
            if not session.confirmed and sender.state is State.ACTIVE:
                self._offer(session, now)
                deadline: float | None = session.accept_deadline
            else:
                try:
                    for packet in sender.poll(now):
                        self._send(packet, session.address)
                except OSError as error:
                    log.warning("reading %s failed: %s", session.name, error)
                    self._send(sender.cancel("the server could not read the file"), session.address)
                deadline = sender.next_deadline()
            if sender.state in (State.DONE, State.FAILED):
                self._end(key, session, now)
            elif deadline is not None:
                deadlines.append(deadline)
        for key, until in list(self._closed.items()):
            if until <= now:
                del self._closed[key]
            else:
                deadlines.append(until)
        return min(deadlines, default=None)

    def _offer(self, session: _Session, now: float) -> None:
        """Send ACCEPT until the client answers. Nothing larger goes out before that."""
        if session.accept_sends and now < session.accept_deadline:
            return
        if session.accept_sends > self.config.max_retries:
            session.sender.cancel("the client never confirmed the session")
            return
        delay = self.config.initial_rto * 2**session.accept_sends
        session.accept_deadline = now + min(delay, self.config.max_rto)
        session.accept_sends += 1
        self._send(session.accept, session.address)

    def _end(self, key: Key, session: _Session, now: float) -> None:
        sender = session.sender
        if sender.error is not None and sender.error.reason is Reason.GAVE_UP:
            payload = encode_reset(Reason.GAVE_UP, str(sender.error))
            self._send(Packet(Type.RESET, sender.session, 0, payload), session.address)
        session.file.close()
        del self._sessions[key]
        self._closed[key] = now + _REMEMBER
        stats = sender.stats
        self.trace.emit(
            "server",
            "rudp",
            "closed",
            session=sender.session,
            state=sender.state.value,
            chunks=stats.chunks,
            transmissions=stats.transmissions,
            retransmissions=stats.retransmissions,
            timeouts=stats.timeouts,
            fast_retransmissions=stats.fast_retransmissions,
        )

    def _send(self, packet: Packet, address: Address) -> None:
        send(self._sock, packet.encode(), address)
