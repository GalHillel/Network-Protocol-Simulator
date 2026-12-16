"""A network element that real traffic crosses and where bad things happen to it.

The client talks to the link and the link talks to the server, over real sockets.
Neither end knows it is there, so the protocol under test runs unchanged.
"""

from __future__ import annotations

import heapq
import itertools
import queue
import socket
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from .impairment import DOWN, UP, Impairment, Profile
from .net import Address, receive, send, tcp_listener, udp_socket
from .service import Service
from .trace import NULL_TRACE, Trace

Classifier = Callable[[str, bytes], tuple[str, int, dict[str, object]]]

_BATCH = 64
_MAX_CLIENTS = 64


def number_datagrams() -> Classifier:
    """The default classifier: datagrams have no type and are only counted."""
    counts: Counter[str] = Counter()

    def classify(direction: str, data: bytes) -> tuple[str, int, dict[str, object]]:
        counts[direction] += 1
        return "DATAGRAM", counts[direction] - 1, {}

    return classify


@dataclass(order=True, slots=True)
class _Delivery:
    due: float
    order: int
    sock: socket.socket = field(compare=False)
    address: Address | None = field(compare=False)
    data: bytes = field(compare=False)
    packet_id: int = field(compare=False)
    copy: int = field(compare=False)


class UDPLink(Service):
    """Forwards datagrams between clients and one server through an Impairment."""

    name = "udp-link"

    def __init__(
        self,
        server: Address,
        profile: Profile,
        *,
        seed: int = 0,
        classify: Classifier | None = None,
        trace: Trace = NULL_TRACE,
        proto: str = "rudp",
    ) -> None:
        super().__init__(trace=trace)
        self._server = server
        self._impairment = Impairment(profile, seed)
        self._classify = classify or number_datagrams()
        self._proto = proto
        self._heap: list[_Delivery] = []
        self._order = itertools.count()
        self._ids = itertools.count()
        self._clients: dict[Address, socket.socket] = {}

    def _open(self) -> None:
        self._front = udp_socket(self._requested)
        self.address = self._front.getsockname()
        self._watch(self._front, self._from_client)

    def _close(self) -> None:
        self._heap.clear()
        self._clients.clear()

    def _from_client(self, sock: socket.socket) -> None:
        for _ in range(_BATCH):
            item = receive(sock)
            if item is None:
                return
            data, address = item
            back = self._clients.get(address)
            if back is None:
                if len(self._clients) >= _MAX_CLIENTS:
                    continue
                # One socket per client, as in NAT, so answers find their way back.
                back = udp_socket()
                back.connect(self._server)
                self._clients[address] = back
                self._watch(back, lambda s, a=address: self._from_server(s, a))  # type: ignore[misc]
            self._forward(UP, data, back, None)

    def _from_server(self, sock: socket.socket, client: Address) -> None:
        for _ in range(_BATCH):
            item = receive(sock)
            if item is None:
                return
            self._forward(DOWN, item[0], self._front, client)

    def _forward(
        self, direction: str, data: bytes, sock: socket.socket, address: Address | None
    ) -> None:
        now = self.clock()
        kind, index, details = self._classify(direction, data)
        verdict = self._impairment.judge(direction, kind, index, len(data), now)
        packet_id = next(self._ids)
        self.trace.emit(
            "link",
            self._proto,
            "packet" if verdict.deliveries else "drop",
            raw=data,
            packet=packet_id,
            dir=direction,
            type=kind,
            index=index,
            copy=verdict.copy,
            size=len(data),
            cause=verdict.cause,
            copies=len(verdict.deliveries),
            held_back=verdict.held_back,
            delay_ms=round((verdict.deliveries[0] - now) * 1000, 3) if verdict.deliveries else None,
            **details,
        )
        for copy, due in enumerate(verdict.deliveries):
            heapq.heappush(
                self._heap, _Delivery(due, next(self._order), sock, address, data, packet_id, copy)
            )

    def _tick(self, now: float) -> float | None:
        while self._heap and self._heap[0].due <= now:
            item = heapq.heappop(self._heap)
            sent = send(item.sock, item.data, item.address)
            self.trace.emit(
                "link",
                self._proto,
                "deliver" if sent else "local_drop",
                packet=item.packet_id,
                duplicate=item.copy > 0,
            )
        return self._heap[0].due if self._heap else None


class TCPLink(Service):
    """Adds delay and a bandwidth limit to TCP connections.

    This is a relay: each side has its own TCP connection, so the delay is applied
    to the byte stream and not to segments. It cannot lose a segment, and TCP's
    congestion control never sees the added round trip.
    """

    name = "tcp-link"

    def __init__(self, server: Address, profile: Profile, *, trace: Trace = NULL_TRACE) -> None:
        super().__init__(trace=trace)
        self._server = server
        self._profile = profile
        self._open_sockets: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self._guard = threading.Lock()

    def _open(self) -> None:
        listener = tcp_listener(self._requested)
        self.address = listener.getsockname()
        self._watch(listener, self._accept)

    def _accept(self, listener: socket.socket) -> None:
        try:
            near, _ = listener.accept()
        except (BlockingIOError, ConnectionError):
            return
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        if len(self._threads) >= 4 * 16:
            near.close()
            return
        try:
            far = socket.create_connection(self._server, timeout=2)
        except OSError:
            near.close()
            return
        pair = _Pair(near, far)
        with self._guard:
            self._open_sockets |= {near, far}
        for source, target, direction in ((near, far, UP), (far, near, DOWN)):
            for sock in (source,):
                sock.setblocking(True)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            line: queue.Queue[tuple[float, bytes]] = queue.Queue(maxsize=256)
            for target_function, args in (
                (self._read, (source, line, direction)),
                (self._write, (target, line, pair)),
            ):
                thread = threading.Thread(target=target_function, args=args, daemon=True)
                thread.start()
                self._threads.append(thread)

    def _read(
        self, source: socket.socket, line: queue.Queue[tuple[float, bytes]], direction: str
    ) -> None:
        profile, free_at = self._profile, 0.0
        chunk = b"-"
        while chunk:
            try:
                chunk = source.recv(16 * 1024)
            except OSError:
                chunk = b""
            now = self.clock()
            if profile.bandwidth_kbps:
                free_at = max(now, free_at) + len(chunk) * 8 / (profile.bandwidth_kbps * 1000)
            due = max(now, free_at) + profile.latency_ms / 1000
            if chunk:
                self.trace.emit("link", "http", "relay", dir=direction, size=len(chunk))
            line.put((due, chunk))

    def _write(
        self, target: socket.socket, line: queue.Queue[tuple[float, bytes]], pair: _Pair
    ) -> None:
        broken = False
        while True:
            due, chunk = line.get()
            if broken and chunk:
                continue  # keep emptying the line, so the reader can finish
            while (left := due - self.clock()) > 0 and not self._stopping.is_set():
                time.sleep(min(left, 0.05))
            try:
                if chunk:
                    target.sendall(chunk)
                else:
                    target.shutdown(socket.SHUT_WR)
            except OSError:
                broken = True
                pair.abort()
            if not chunk:
                break
        if pair.finished():
            with self._guard:
                self._open_sockets -= {pair.near, pair.far}
            pair.close()

    def _close(self) -> None:
        with self._guard:
            sockets = list(self._open_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in self._threads:
            thread.join(2)
        self._threads.clear()


class _Pair:
    """The two connections of one relay. Closed when both directions have ended."""

    def __init__(self, near: socket.socket, far: socket.socket) -> None:
        self.near, self.far = near, far
        self._left = 2
        self._lock = threading.Lock()

    def finished(self) -> bool:
        with self._lock:
            self._left -= 1
            return self._left == 0

    def abort(self) -> None:
        for sock in (self.near, self.far):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self.near.close()
        self.far.close()
