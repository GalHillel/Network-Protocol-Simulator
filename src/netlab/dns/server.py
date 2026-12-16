"""The two DNS servers of the lab.

``ZoneServer`` is authoritative for one zone held in memory. ``Forwarder`` answers
from a cache and asks the ZoneServer for the rest. It is a forwarder and not a
recursive resolver: it never walks from the root servers, and it never leaves
loopback.
"""

from __future__ import annotations

import secrets
import socket
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from ..net import Address, receive, send, udp_socket
from ..service import Service
from ..trace import NULL_TRACE, Trace
from .codec import (
    CLASS_IN,
    MAX_UDP,
    SOA,
    DNSFormatError,
    Message,
    Question,
    RCode,
    Record,
    RType,
    normal,
    type_name,
)

MAX_TTL = 86_400
_BATCH = 64
_MAX_CHAIN = 8


# -- authoritative zone ---------------------------------------------------------


class Zone:
    """Names and records under one origin. Safe to change while it is served."""

    def __init__(self, origin: str, records: Iterable[Record] = (), *, negative_ttl: int = 30):
        self.origin = normal(origin)
        self.soa = Record(
            self.origin,
            RType.SOA,
            3600,
            SOA(f"ns.{self.origin}", f"admin.{self.origin}", 1, 3600, 600, 86_400, negative_ttl),
        )
        self._lock = threading.Lock()
        self._records: dict[str, list[Record]] = {}
        for record in records:
            self.add(record)

    def add(self, record: Record) -> None:
        name = normal(record.name)
        if not self.contains(name):
            raise ValueError(f"{record.name} is not in {self.origin}")
        Message(0, answers=(record,)).encode()  # refuses data that cannot be sent
        with self._lock:
            self._records.setdefault(name, []).append(replace(record, name=name))

    def contains(self, name: str) -> bool:
        return name == self.origin or name.endswith(f".{self.origin}")

    def records(self) -> list[Record]:
        with self._lock:
            return [record for records in self._records.values() for record in records]

    def answer(self, query: Message) -> Message:
        question = query.questions[0]
        name = normal(question.name)
        if not self.contains(name):
            return query.reply(RCode.REFUSED)
        answers: list[Record] = []
        with self._lock:
            for _ in range(_MAX_CHAIN):
                here = self._records.get(name)
                if here is None:
                    break
                found = [record for record in here if record.type == question.type]
                answers += found
                alias = [record for record in here if record.type == RType.CNAME]
                if found or not alias:
                    break
                answers += alias
                name = normal(str(alias[0].data))
            if name == self.origin and question.type == RType.SOA:
                answers.append(self.soa)
            # A name also exists if there is only something below it (RFC 8020).
            exists = name == self.origin or any(
                known == name or known.endswith(f".{name}") for known in self._records
            )
        rcode = RCode.NOERROR if exists or not self.contains(name) else RCode.NXDOMAIN
        final = any(record.type == question.type for record in answers)
        return query.reply(
            rcode,
            answers=tuple(answers),
            # The SOA tells a resolver how long it may remember "no" (RFC 2308).
            authority=() if final else (self.soa,),
            authoritative=True,
        )


class _UDPServer(Service):
    """Receives queries and hands the valid ones to ``_on_query``."""

    role = "server"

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
                query = Message.decode(data)
            except DNSFormatError as error:
                self.trace.emit(self.role, "dns", "rejected", raw=data, why=str(error))
                if len(data) >= 12 and not data[2] & 0x80:
                    ident = int.from_bytes(data[:2], "big")
                    self._answer(Message(ident, response=True, rcode=RCode.FORMERR), address)
                continue
            if query.response:  # answering an answer could start an endless exchange
                continue
            if len(query.questions) != 1:
                # Without the questions: thousands of them would not fit in a datagram.
                self._answer(replace(query, questions=()).reply(RCode.FORMERR), address)
            elif query.opcode != 0:
                self._answer(query.reply(RCode.NOTIMP), address)
            elif query.questions[0].cls != CLASS_IN:
                self._answer(query.reply(RCode.REFUSED), address)
            else:
                self._on_query(query, address)

    def _on_query(self, query: Message, address: Address) -> None:
        raise NotImplementedError

    def _answer(self, message: Message, address: Address) -> None:
        data = message.encode(limit=MAX_UDP)
        question = message.questions[0] if message.questions else Question("", 0)
        self.trace.emit(
            self.role,
            "dns",
            "answer",
            raw=data,
            name=question.name,
            type=type_name(question.type),
            rcode=RCode(message.rcode).name if message.rcode in RCode._value2member_map_ else "?",
            answers=[record.to_dict() for record in message.answers],
        )
        send(self._sock, data, address)


class ZoneServer(_UDPServer):
    name = "dns-zone"
    role = "upstream"

    def __init__(
        self, zone: Zone, address: Address = ("127.0.0.1", 0), *, trace: Trace = NULL_TRACE
    ) -> None:
        super().__init__(address, trace=trace)
        self.zone = zone
        self.queries = 0

    def _on_query(self, query: Message, address: Address) -> None:
        self.queries += 1
        self._answer(self.zone.answer(query), address)


# -- caching forwarder ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    message: Message
    stored: float
    ttl: int

    def left(self, now: float) -> int:
        return max(0, int(self.ttl - (now - self.stored)))


class Cache:
    """Answers by name and type, each for as long as its TTL allows.

    Holds negative answers too. The least recently used entry goes first when full.
    """

    def __init__(self, size: int = 1000, clock: Callable[[], float] = time.monotonic) -> None:
        self._size = size
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int], Entry] = OrderedDict()
        self.hits = self.misses = 0

    def put(self, question: Question, message: Message) -> int:
        """Keep an answer. Returns its lifetime in seconds, 0 if it may not be kept."""
        ttl = _lifetime(message)
        if ttl > 0:
            with self._lock:
                self._entries[question.key()] = Entry(message, self._clock(), ttl)
                self._entries.move_to_end(question.key())
                while len(self._entries) > self._size:
                    self._entries.popitem(last=False)
        return ttl

    def get(self, question: Question) -> Message | None:
        """A stored answer whose TTLs are reduced by the time it has been here."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(question.key())
            if entry is None or entry.left(now) <= 0:
                self._entries.pop(question.key(), None)
                self.misses += 1
                return None
            self._entries.move_to_end(question.key())
            self.hits += 1
        age = int(now - entry.stored)
        message = entry.message
        return replace(
            message,
            answers=tuple(replace(r, ttl=max(0, r.ttl - age)) for r in message.answers),
            authority=tuple(replace(r, ttl=max(0, r.ttl - age)) for r in message.authority),
        )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def snapshot(self) -> list[dict[str, object]]:
        now = self._clock()
        with self._lock:
            entries = list(self._entries.items())
        return [
            {
                "name": name,
                "type": type_name(kind),
                "rcode": RCode(entry.message.rcode).name,
                "data": [str(record.to_dict()["data"]) for record in entry.message.answers],
                "ttl": entry.ttl,
                "left": entry.left(now),
            }
            for (name, kind), entry in entries
            if entry.left(now) > 0
        ]


def _lifetime(message: Message) -> int:
    if message.truncated or message.rcode not in (RCode.NOERROR, RCode.NXDOMAIN):
        return 0
    if message.answers and message.rcode == RCode.NOERROR:
        return min(MAX_TTL, *(record.ttl for record in message.answers))
    for record in message.authority:
        if isinstance(record.data, SOA):
            return min(record.ttl, record.data.minimum, MAX_TTL)
    return 0


@dataclass(slots=True)
class _Pending:
    """One question on its way upstream, and everyone who waits for the answer."""

    question: Question
    sock: socket.socket
    query: Message
    deadline: float
    tries: int = 1
    waiting: list[tuple[Message, Address]] = field(default_factory=list)


class Forwarder(_UDPServer):
    name = "dns"

    def __init__(
        self,
        upstream: Address,
        address: Address = ("127.0.0.1", 0),
        *,
        timeout: float = 0.5,
        tries: int = 3,
        max_pending: int = 64,
        cache: Cache | None = None,
        trace: Trace = NULL_TRACE,
    ) -> None:
        super().__init__(address, trace=trace)
        self.upstream = upstream
        self.cache = cache or Cache()
        self._timeout = timeout
        self._tries = tries
        self._max_pending = max_pending
        self._pending: dict[tuple[str, int], _Pending] = {}

    def _close(self) -> None:
        self._pending.clear()

    def _on_query(self, query: Message, address: Address) -> None:
        question = query.questions[0]
        label: dict[str, Any] = {"name": question.name, "type": type_name(question.type)}
        self.trace.emit("server", "dns", "query", **label)
        cached = self.cache.get(question)
        if cached is not None:
            self.trace.emit("server", "dns", "cache_hit", **label)
            self._answer(self._adapt(cached, query), address)
            return
        self.trace.emit("server", "dns", "cache_miss", **label)
        pending = self._pending.get(question.key())
        if pending is not None:
            # The same question is already on its way. Asking once is enough.
            self.trace.emit("server", "dns", "joined", **label)
            if len(pending.waiting) < self._max_pending:
                pending.waiting.append((query, address))
            return
        if len(self._pending) >= self._max_pending:
            self._answer(query.reply(RCode.SERVFAIL), address)
            return
        # A new socket has a random port and the query a random id. A forged answer
        # has to guess both (RFC 5452).
        sock = udp_socket()
        sock.connect(self.upstream)
        ask = Message(secrets.randbits(16), (question,))
        pending = _Pending(question, sock, ask, self.clock() + self._timeout)
        pending.waiting.append((query, address))
        self._pending[question.key()] = pending
        self._watch(sock, lambda s, p=pending: self._on_upstream(s, p))  # type: ignore[misc]
        self._ask(pending)

    def _ask(self, pending: _Pending) -> None:
        data = pending.query.encode()
        question = pending.question
        self.trace.emit(
            "server",
            "dns",
            "forward",
            raw=data,
            name=question.name,
            type=type_name(question.type),
            attempt=pending.tries,
        )
        send(pending.sock, data)

    def _on_upstream(self, sock: socket.socket, pending: _Pending) -> None:
        while (item := receive(sock)) is not None:
            try:
                answer = Message.decode(item[0])
            except DNSFormatError:
                continue
            same = [q.key() for q in answer.questions] == [pending.question.key()]
            if not answer.response or answer.id != pending.query.id or not same:
                self.trace.emit("server", "dns", "rejected", raw=item[0], why="not our question")
                continue
            kept = self.cache.put(pending.question, answer)
            if kept:
                question = pending.question
                self.trace.emit(
                    "server",
                    "dns",
                    "cached",
                    name=question.name,
                    type=type_name(question.type),
                    ttl=kept,
                )
            self._finish(pending, answer)
            return

    def _tick(self, now: float) -> float | None:
        for pending in list(self._pending.values()):
            if pending.deadline > now:
                continue
            if pending.tries >= self._tries:
                self.trace.emit("server", "dns", "upstream_timeout", name=pending.question.name)
                self._finish(pending, pending.query.reply(RCode.SERVFAIL))
                continue
            pending.tries += 1
            pending.deadline = now + self._timeout
            self._ask(pending)
        return min((pending.deadline for pending in self._pending.values()), default=None)

    def _finish(self, pending: _Pending, answer: Message) -> None:
        del self._pending[pending.question.key()]
        self._unwatch(pending.sock)
        for query, address in pending.waiting:
            self._answer(self._adapt(answer, query), address)

    @staticmethod
    def _adapt(answer: Message, query: Message) -> Message:
        """The answer with the id and the exact question of this client."""
        return replace(
            answer,
            id=query.id,
            questions=query.questions,
            authoritative=False,
            recursion_desired=query.recursion_desired,
            recursion_available=True,
            additional=(),
        )
