"""The receiving side: ask for a file, put it together, prove it is the same file."""

from __future__ import annotations

import secrets
import selectors
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..files import Download
from ..net import Address, receive, send, udp_socket, wait
from ..trace import NULL_TRACE, Trace
from .engine import Config, Receiver, ReceiverStats, State, TransferFailed
from .packet import Accept, Open, Packet, PacketError, Reason, Type, decode_reset, encode_reset

_CANCEL_POLL = 0.1


@dataclass(frozen=True, slots=True)
class TransferResult:
    path: Path
    size: int
    sha256: str
    seconds: float  # from the first OPEN to the verified file
    window: int
    chunk: int
    stats: ReceiverStats


def fetch(
    server: Address,
    name: str,
    folder: Path,
    *,
    config: Config | None = None,
    save_as: str | None = None,
    replace: bool = False,
    session: int | None = None,
    trace: Trace = NULL_TRACE,
    cancel: threading.Event | None = None,
) -> TransferResult:
    """Download ``name`` into ``folder``.

    Returns only after the SHA-256 matched and the file has its final name. Raises
    TransferFailed otherwise, and then nothing is left on disk.
    """
    client = _Client(server, config or Config(), session, trace, cancel)
    try:
        with Download(folder, save_as or name, replace=replace) as download:
            return client.run(name, download)
    finally:
        client.close()


class _Client:
    def __init__(
        self,
        server: Address,
        config: Config,
        session: int | None,
        trace: Trace,
        cancel: threading.Event | None,
    ) -> None:
        self._config = config
        self._session = secrets.randbits(32) if session is None else session
        self._trace = trace
        self._cancel = cancel
        self._sock: socket.socket = udp_socket()
        # A connected UDP socket only receives from this address. The kernel drops
        # what anyone else sends, before our checks.
        self._sock.connect(server)
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._sock, selectors.EVENT_READ)

    def close(self) -> None:
        self._selector.close()
        self._sock.close()

    def run(self, name: str, download: Download) -> TransferResult:
        started = time.perf_counter()
        packet, accept = self._handshake(name)
        receiver = Receiver(
            self._session, packet.seq, accept.size, download.write, accept.window, trace=self._trace
        )
        try:
            self._send(receiver.ack())  # confirms the session; the data starts now
            self._receive(receiver, packet)
            path = download.commit()
        except BaseException as error:
            if receiver.state is not State.FAILED or not isinstance(error, TransferFailed):
                self._reset(error)
            raise
        seconds = time.perf_counter() - started
        self._trace.emit(
            "client", "rudp", "complete", session=self._session, seconds=round(seconds, 6)
        )
        self._linger(receiver)
        return TransferResult(
            path, accept.size, receiver.sha256, seconds, accept.window, accept.chunk, receiver.stats
        )

    def _handshake(self, name: str) -> tuple[Packet, Accept]:
        config = self._config
        request = Open(config.window, config.chunk, name)
        packet = Packet(Type.OPEN, self._session, 0, request.encode())
        rto = config.initial_rto
        for attempt in range(1, config.max_retries + 2):
            self._emit("send_open", attempt=attempt, name=name, window=config.window)
            self._send(packet)
            deadline = time.perf_counter() + rto
            while (reply := self._next_packet(deadline)) is not None:
                if reply.type is Type.RESET:
                    reason, message = decode_reset(reply.payload)
                    self._emit("failed", reason=reason.name, message=message)
                    raise TransferFailed(reason, message)
                if reply.type is Type.ACCEPT:
                    return reply, self._check(Accept.decode(reply.payload))
            self._emit("timeout", index=None, attempt=attempt, limit=config.max_retries)
            rto = min(rto * 2, config.max_rto)
        self._emit("failed", reason="GAVE_UP", message="the server does not answer")
        raise TransferFailed(Reason.GAVE_UP, "the server does not answer")

    def _check(self, accept: Accept) -> Accept:
        config = self._config
        if not 1 <= accept.window <= config.window or not 1 <= accept.chunk <= config.chunk:
            raise TransferFailed(Reason.PROTOCOL, "the server chose settings we did not offer")
        if accept.size > config.max_file:
            raise TransferFailed(Reason.TOO_LARGE, "the file is over the size limit")
        return accept

    def _receive(self, receiver: Receiver, accepted: Packet) -> None:
        idle = self._config.idle_timeout
        deadline = time.perf_counter() + idle
        while receiver.state is State.ACTIVE:
            packet = self._next_packet(deadline)
            if packet is None:
                message = f"nothing arrived for {idle:g} s"
                self._emit("failed", reason="GAVE_UP", message=message)
                raise TransferFailed(Reason.GAVE_UP, message)
            deadline = time.perf_counter() + idle
            if packet.type is Type.ACCEPT and packet.seq == accepted.seq:
                replies = [receiver.ack()]  # our confirmation was lost
            else:
                replies = receiver.on_packet(packet)
            for reply in replies:
                self._send(reply)
        if receiver.error is not None:
            raise receiver.error

    def _linger(self, receiver: Receiver) -> None:
        """Answer a repeated FIN, because our FINACK may have been lost.

        No number of messages makes both sides certain (the two generals problem).
        The file is already safe here, so the wait is short and only helps the sender
        to close cleanly.
        """
        until = time.perf_counter() + self._config.linger
        try:
            while (packet := self._next_packet(until)) is not None:
                for reply in receiver.on_packet(packet):
                    self._send(reply)
        except TransferFailed:  # cancelled while lingering: the file is complete
            pass

    def _next_packet(self, deadline: float) -> Packet | None:
        """The next valid packet of this session, or None at the deadline."""
        while True:
            if self._cancel is not None and self._cancel.is_set():
                self._emit("failed", reason="CANCELLED", message="cancelled")
                raise TransferFailed(Reason.CANCELLED, "cancelled")
            item = receive(self._sock)
            if item is None:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return None
                wait(self._selector, min(remaining, _CANCEL_POLL) if self._cancel else remaining)
                continue
            try:
                packet = Packet.decode(item[0])
                if packet.session == self._session:
                    return packet
                why = "it belongs to another session"
            except PacketError as error:
                why = str(error)
            self._trace.emit("client", "rudp", "rejected", raw=item[0], why=why)

    def _send(self, packet: Packet) -> None:
        send(self._sock, packet.encode())

    def _reset(self, error: BaseException) -> None:
        reason = error.reason if isinstance(error, TransferFailed) else Reason.CANCELLED
        payload = encode_reset(reason, "the client stopped")
        self._send(Packet(Type.RESET, self._session, 0, payload))

    def _emit(self, kind: str, **data: Any) -> None:
        self._trace.emit("client", "rudp", kind, session=self._session, **data)
