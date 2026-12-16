"""The RUDP reliability engine: no sockets, no threads, no clock.

``Sender`` and ``Receiver`` are state machines. They are given packets and the time
and return the packets to send. The same code runs over real sockets and, in the
tests, through thousands of random networks in virtual time.

A window of 1 is Stop-and-Wait ARQ. A larger one is Selective Repeat: every packet
has its own timer, and the receiver keeps what arrives out of order.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..trace import NULL_TRACE, Trace
from .packet import (
    MAX_CHUNK,
    MAX_WINDOW,
    Fin,
    Packet,
    PacketError,
    Reason,
    Type,
    decode_bitmap,
    decode_reset,
    encode_bitmap,
    encode_reset,
    unwrap,
    wrap,
)


@dataclass(frozen=True, slots=True)
class Config:
    """Protocol settings. Times are in seconds."""

    window: int = 1
    chunk: int = 1200
    initial_rto: float = 0.5
    min_rto: float = 0.1
    max_rto: float = 2.0
    max_retries: int = 8  # timeouts of one packet before the sender gives up
    idle_timeout: float = 15.0  # the receiver gives up after this much silence
    linger: float = 1.0  # how long the receiver still answers a repeated FIN
    fast_retransmit: int = 3  # later packets acknowledged before one counts as lost
    max_file: int = 1 << 30

    def __post_init__(self) -> None:
        if not 1 <= self.window <= MAX_WINDOW:
            raise ValueError(f"window must be from 1 to {MAX_WINDOW}")
        if not 1 <= self.chunk <= MAX_CHUNK:
            raise ValueError(f"chunk must be from 1 to {MAX_CHUNK}")
        if not 0 < self.min_rto <= self.initial_rto <= self.max_rto:
            raise ValueError("timeouts must satisfy 0 < min_rto <= initial_rto <= max_rto")
        if self.max_retries < 0 or self.fast_retransmit < 1:
            raise ValueError("max_retries or fast_retransmit is out of range")


class TransferFailed(Exception):
    """The transfer ended without a verified file."""

    def __init__(self, reason: Reason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class RttEstimator:
    """Retransmission timeout from measured round trips (RFC 6298).

    The caller follows Karn's rule: a packet that was sent more than once gives no
    sample, because its ACK could belong to either copy.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self.srtt: float | None = None
        self.rttvar = 0.0
        self.rto = config.initial_rto

    def sample(self, rtt: float) -> None:
        if self.srtt is None:
            self.srtt, self.rttvar = rtt, rtt / 2
        else:
            self.rttvar += (abs(self.srtt - rtt) - self.rttvar) / 4
            self.srtt += (rtt - self.srtt) / 8
        rto = self.srtt + 4 * self.rttvar
        self.rto = min(max(rto, self._config.min_rto), self._config.max_rto)

    def backed_off(self, retries: int) -> float:
        return min(self.rto * 2**retries, self._config.max_rto)


class State(Enum):
    ACTIVE = "active"
    FINISHING = "finishing"
    DONE = "done"
    FAILED = "failed"


@dataclass(slots=True)
class _InFlight:
    payload: bytes
    sent_at: float
    deadline: float
    order: int  # position among all transmissions; a burst shares one ``sent_at``
    sends: int = 1
    timeouts: int = 0
    acked: bool = False
    later_acks: int = 0  # packets sent after this one that have been acknowledged


@dataclass(slots=True)
class SenderStats:
    chunks: int = 0
    bytes: int = 0
    transmissions: int = 0  # DATA and FIN, every copy
    retransmissions: int = 0
    timeouts: int = 0
    fast_retransmissions: int = 0
    rtt: list[float] = field(default_factory=list)


class Sender:
    """Delivers the bytes of ``read`` in order, or fails with a reason."""

    def __init__(
        self,
        session: int,
        first: int,
        read: Callable[[int], bytes],
        config: Config,
        *,
        trace: Trace = NULL_TRACE,
        source: str = "server",
    ) -> None:
        self.session = session
        self.first = first
        self.state = State.ACTIVE
        self.error: TransferFailed | None = None
        self.stats = SenderStats()
        self._read = read
        self._config = config
        self._trace = trace
        self._source = source
        self._base = first  # oldest packet not acknowledged
        self._next = first  # next packet to send for the first time
        self._flight: dict[int, _InFlight] = {}
        self._rtt = RttEstimator(config)
        self._backoff = 0
        self._hash = hashlib.sha256()
        self._exhausted = False
        self._fin: _InFlight | None = None

    # -- input ---------------------------------------------------------------

    def on_packet(self, packet: Packet, now: float) -> None:
        if self.state in (State.DONE, State.FAILED):
            return
        if packet.type is Type.ACK:
            self._on_ack(packet, now)
        elif packet.type is Type.FINACK and self._fin is not None:
            if packet.payload == b"\x00":
                self.state = State.DONE
                self._emit("state", state="done")
            else:
                self._fail(Reason.PROTOCOL, "the receiver computed a different hash")
        elif packet.type is Type.RESET:
            reason, message = decode_reset(packet.payload)
            self._fail(reason, f"the receiver ended the transfer: {message}")

    def _on_ack(self, packet: Packet, now: float) -> None:
        expected = unwrap(packet.seq, self._base)
        if not self._base <= expected <= self._next:
            # An old ACK that was delayed, or one for something never sent.
            self._emit("ack_ignored", index=expected - self.first)
            return
        arrived = [index for index in self._flight if index < expected]
        arrived += [
            index for index in decode_bitmap(expected, packet.payload) if index in self._flight
        ]
        for index in arrived:
            item = self._flight[index]
            if item.acked:
                continue
            item.acked = True
            item.payload = b""
            if item.sends == 1:
                self._sample(index, now - item.sent_at)
            for other in self._flight.values():
                if not other.acked and other.order < item.order:
                    other.later_acks += 1
        for index in range(self._base, expected):
            self._flight.pop(index, None)
        self._base = expected

    def _sample(self, index: int, rtt: float) -> None:
        self._rtt.sample(rtt)
        self._backoff = 0
        self.stats.rtt.append(rtt)
        self._emit(
            "rtt",
            index=index - self.first,
            sample_ms=_ms(rtt),
            srtt_ms=_ms(self._rtt.srtt or 0),
            rto_ms=_ms(self._rtt.rto),
        )

    # -- output --------------------------------------------------------------

    def poll(self, now: float) -> list[Packet]:
        """Every packet that is due at ``now``."""
        out: list[Packet] = []
        if self.state is State.ACTIVE:
            self._retransmit(now, out)
            self._fill_window(now, out)
            if self._exhausted and not self._flight and self.state is State.ACTIVE:
                self.state = State.FINISHING
                self._emit("state", state="finishing")
        if self.state is State.FINISHING:
            self._finish(now, out)
        return out

    def next_deadline(self) -> float | None:
        if self.state is State.FINISHING and self._fin is not None:
            return self._fin.deadline
        deadlines = [item.deadline for item in self._flight.values() if not item.acked]
        return min(deadlines, default=None)

    def _retransmit(self, now: float, out: list[Packet]) -> None:
        for index, item in self._flight.items():
            if item.acked:
                continue
            if item.later_acks >= self._config.fast_retransmit:
                cause = "fast"
                self.stats.fast_retransmissions += 1
            elif item.deadline <= now:
                cause = "timeout"
                if not self._timed_out(item, index - self.first, now):
                    return
            else:
                continue
            item.later_acks = 0
            item.sends += 1
            item.sent_at = now
            item.order = self._transmission()
            item.deadline = now + self._rtt.backed_off(item.timeouts)
            self.stats.retransmissions += 1
            self._send_data(index, item, cause, out)

    def _timed_out(self, item: _InFlight, index: int | None, now: float) -> bool:
        """Count a timeout. False when it was the last one allowed."""
        self.stats.timeouts += 1
        item.timeouts += 1
        self._backoff = max(self._backoff, item.timeouts)
        what = "FIN" if index is None else f"packet {index}"
        self._emit(
            "timeout",
            index=index,
            waited_ms=_ms(now - item.sent_at),
            attempt=item.timeouts,
            limit=self._config.max_retries,
        )
        if item.timeouts > self._config.max_retries:
            self._fail(Reason.GAVE_UP, f"no ACK for {what} after {item.sends} attempts")
            return False
        return True

    def _fill_window(self, now: float, out: list[Packet]) -> None:
        # The limit is on the span, not on the count, so a packet can never be
        # further ahead than the receiver has room for.
        while (
            self.state is State.ACTIVE
            and not self._exhausted
            and self._next - self._base < self._config.window
        ):
            payload = self._read(self._config.chunk)
            if not payload:
                self._exhausted = True
                return
            self._hash.update(payload)
            deadline = now + self._rtt.backed_off(self._backoff)
            item = _InFlight(payload, now, deadline, self._transmission())
            self._flight[self._next] = item
            self.stats.chunks += 1
            self.stats.bytes += len(payload)
            self._send_data(self._next, item, "new", out)
            self._next += 1

    def _send_data(self, index: int, item: _InFlight, cause: str, out: list[Packet]) -> None:
        self._emit(
            "send_data",
            index=index - self.first,
            seq=wrap(index),
            size=len(item.payload),
            attempt=item.sends,
            cause=cause,
            in_flight=sum(not other.acked for other in self._flight.values()),
            rto_ms=_ms(item.deadline - item.sent_at),
        )
        out.append(Packet(Type.DATA, self.session, wrap(index), item.payload))

    def _transmission(self) -> int:
        self.stats.transmissions += 1
        return self.stats.transmissions

    def _finish(self, now: float, out: list[Packet]) -> None:
        if self._fin is None:
            fin = Fin(self.stats.bytes, self._hash.digest())
            deadline = now + self._rtt.backed_off(self._backoff)
            self._fin = _InFlight(fin.encode(), now, deadline, self._transmission())
        elif self._fin.deadline > now or not self._timed_out(self._fin, None, now):
            return
        else:
            self._transmission()
            self._fin.sends += 1
            self._fin.sent_at = now
            self._fin.deadline = now + self._rtt.backed_off(self._fin.timeouts)
        self._emit("send_fin", attempt=self._fin.sends, sha256=self._fin.payload[8:].hex())
        out.append(Packet(Type.FIN, self.session, wrap(self._next), self._fin.payload))

    def cancel(self, message: str) -> Packet:
        self._fail(Reason.CANCELLED, message)
        return Packet(Type.RESET, self.session, 0, encode_reset(Reason.CANCELLED, message))

    def _fail(self, reason: Reason, message: str) -> None:
        self.state = State.FAILED
        self.error = TransferFailed(reason, message)
        self._flight.clear()
        self._emit("failed", reason=reason.name, message=message)

    def _emit(self, kind: str, **data: Any) -> None:
        raw = data.pop("raw", None)
        self._trace.emit(self._source, "rudp", kind, raw, session=self.session, **data)


@dataclass(slots=True)
class ReceiverStats:
    packets: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    outside_window: int = 0
    bytes: int = 0


class Receiver:
    """Puts chunks back in order, hands them to ``write`` once, and checks the hash."""

    def __init__(
        self,
        session: int,
        first: int,
        size: int,
        write: Callable[[bytes], None],
        window: int,
        *,
        trace: Trace = NULL_TRACE,
        source: str = "client",
    ) -> None:
        self.session = session
        self.first = first
        self.size = size
        self.state = State.ACTIVE
        self.error: TransferFailed | None = None
        self.stats = ReceiverStats()
        self.sha256 = ""
        self._write = write
        self._window = window
        self._trace = trace
        self._source = source
        self._expected = first
        self._held: dict[int, bytes] = {}
        self._hash = hashlib.sha256()

    def on_packet(self, packet: Packet) -> list[Packet]:
        """The replies to ``packet``."""
        if packet.type is Type.RESET and self.state is State.ACTIVE:
            reason, message = decode_reset(packet.payload)
            self._fail(reason, f"the sender ended the transfer: {message}")
        elif packet.type is Type.DATA and self.state is State.ACTIVE:
            return self._on_data(packet)
        elif packet.type is Type.FIN:
            return self._on_fin(packet)
        return []

    def ack(self) -> Packet:
        bitmap = encode_bitmap(self._expected, self._held)
        self._emit("send_ack", index=self._expected - self.first, held=len(self._held))
        return Packet(Type.ACK, self.session, wrap(self._expected), bitmap)

    def _on_data(self, packet: Packet) -> list[Packet]:
        index = unwrap(packet.seq, self._expected)
        relative = index - self.first
        self.stats.packets += 1
        if index < self._expected or index in self._held:
            # Our ACK was lost or late. Acknowledge again, or the sender never stops.
            self.stats.duplicates += 1
            self._emit("duplicate", index=relative)
            return [self.ack()] if index >= self.first else []
        if index >= self._expected + self._window:
            self.stats.outside_window += 1
            self._emit("outside_window", index=relative)
            return []
        if index > self._expected:
            self.stats.out_of_order += 1
            self._held[index] = packet.payload
            self._emit("held", index=relative, waiting_for=self._expected - self.first)
            return [self.ack()]
        self._deliver(packet.payload)
        while self.state is State.ACTIVE and self._expected in self._held:
            self._deliver(self._held.pop(self._expected))
        if self.state is State.FAILED:
            return [
                Packet(Type.RESET, self.session, 0, encode_reset(Reason.PROTOCOL, str(self.error)))
            ]
        return [self.ack()]

    def _deliver(self, payload: bytes) -> None:
        if not payload or self.stats.bytes + len(payload) > self.size:
            self._fail(Reason.PROTOCOL, "the sender sent more data than it announced")
            return
        self._write(payload)
        self._hash.update(payload)
        self.stats.bytes += len(payload)
        self._emit(
            "deliver",
            raw=payload,
            index=self._expected - self.first,
            size=len(payload),
            total=self.stats.bytes,
            of=self.size,
        )
        self._expected += 1

    def _on_fin(self, packet: Packet) -> list[Packet]:
        if self.state is State.ACTIVE:
            if unwrap(packet.seq, self._expected) != self._expected:
                return []
            fin = Fin.decode(packet.payload)
            self.sha256 = self._hash.hexdigest()
            if fin.size == self.stats.bytes == self.size and fin.digest == self._hash.digest():
                self.state = State.DONE
                self._emit("verified", sha256=self.sha256, size=self.size)
            else:
                self._fail(Reason.PROTOCOL, "the file does not match the sender's hash")
                self._emit("send_finack", ok=False)
                return [Packet(Type.FINACK, self.session, packet.seq, b"\x01")]
        if self.state is not State.DONE:
            return []
        self._emit("send_finack", ok=True)
        return [Packet(Type.FINACK, self.session, packet.seq, b"\x00")]

    def _fail(self, reason: Reason, message: str) -> None:
        self.state = State.FAILED
        self.error = TransferFailed(reason, message)
        self._held.clear()
        self._emit("failed", reason=reason.name, message=message)

    def _emit(self, kind: str, **data: Any) -> None:
        raw = data.pop("raw", None)
        self._trace.emit(self._source, "rudp", kind, raw, session=self.session, **data)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 3)


__all__ = [
    "Config",
    "PacketError",
    "Receiver",
    "RttEstimator",
    "Sender",
    "State",
    "TransferFailed",
]
