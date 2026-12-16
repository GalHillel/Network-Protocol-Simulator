"""What happened, in order: the one source for every metric, chart and animation.

Protocol code emits events as it works. Nothing in the lab is displayed that was
not emitted here first.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

MAX_EVENTS = 200_000


@dataclass(frozen=True, slots=True)
class Event:
    """One observation. ``t`` is in seconds since the trace began."""

    id: int
    t: float
    source: str  # "client", "link", "server", "upstream", "lab"
    proto: str  # "rudp", "http", "dns", "dhcp", "lab"
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    raw: bytes | None = None  # the datagram, when the event is about one

    def to_dict(self, *, with_raw: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "t": round(self.t, 6),
            "source": self.source,
            "proto": self.proto,
            "kind": self.kind,
            "data": self.data,
        }
        if with_raw and self.raw is not None:
            out["raw"] = self.raw.hex()
        return out

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> Event:
        raw = item.get("raw")
        return cls(
            id=int(item["id"]),
            t=float(item["t"]),
            source=str(item["source"]),
            proto=str(item["proto"]),
            kind=str(item["kind"]),
            data=dict(item["data"]),
            raw=bytes.fromhex(raw) if raw else None,
        )


Listener = Callable[[Event], None]


class Trace:
    """A bounded, ordered, thread-safe event log.

    When it is full, a trace of one run keeps its beginning. A ``rolling`` one, for a
    service that runs for hours, keeps the newest events.

    Listeners run while the lock is held, so they see events in order. They must
    not block or emit.
    """

    def __init__(
        self,
        *,
        limit: int = MAX_EVENTS,
        rolling: bool = False,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._clock = clock
        self._origin = clock()
        self.started_at = time.time()
        self._limit = limit
        self._lock = threading.Lock()
        self._rolling = rolling
        self._events: deque[Event] = deque(maxlen=limit)
        self._next_id = 0
        self._listeners: list[Listener] = []
        self.overflow = 0

    def restart(self) -> None:
        """Set the time to zero, for a run that had to wait for its turn."""
        with self._lock:
            self._origin = self._clock()
            self.started_at = time.time()

    def now(self) -> float:
        return self._clock() - self._origin

    def emit(
        self, source: str, proto: str, kind: str, raw: bytes | None = None, **data: Any
    ) -> None:
        with self._lock:
            event = Event(self._next_id, self.now(), source, proto, kind, data, raw)
            self._next_id += 1
            if self._rolling or len(self._events) < self._limit:
                self._events.append(event)
            else:
                self.overflow += 1
            for listener in self._listeners:
                listener(event)

    def listen(self, listener: Listener) -> Callable[[], None]:
        """Call ``listener`` for every new event. Returns a function that stops it."""
        with self._lock:
            self._listeners.append(listener)

        def stop() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return stop

    def events(self) -> list[Event]:
        with self._lock:
            return list(self._events)

    @classmethod
    def replay(cls, events: Iterable[Event]) -> Trace:
        """A finished trace, for example one read back from a file."""
        trace = cls()
        trace._events = deque(events)
        trace._next_id = trace._events[-1].id + 1 if trace._events else 0
        return trace


class _NullTrace(Trace):
    def emit(
        self, source: str, proto: str, kind: str, raw: bytes | None = None, **data: Any
    ) -> None:
        return


NULL_TRACE: Trace = _NullTrace()
