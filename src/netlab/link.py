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
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

from .impairment import DOWN, UP, Impairment, Profile
from .net import Address, Channel, receive, send, tcp_listener, udp_socket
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
        self._clients: OrderedDict[Address, socket.socket] = OrderedDict()

    def _open(self) -> None:
        self._front = udp_socket(self._requested)
        self.address = self._front.getsockname()
        self._watch(self._front, self._from_client)

    def set_profile(self, profile: Profile) -> None:
        """Change the state of the link. Packets on their way keep their fate."""
        self._impairment = Impairment(profile, self._impairment.seed)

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
            if back is not None:
                self._clients.move_to_end(address)
            else:
                if len(self._clients) >= _MAX_CLIENTS:  # forget the one silent for longest
                    self._unwatch(self._clients.popitem(last=False)[1])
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
            if item.sock.fileno() == -1:  # its client was forgotten meanwhile
                continue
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
        self._ids = itertools.count()
        self._threads: list[threading.Thread] = []

    def _open(self) -> None:
        listener = tcp_listener(self._requested)
        self.address = listener.getsockname()
        self._watch(listener, self._accept)

    def _accept(self, listener: socket.socket) -> None:
        try:
            sock, _ = listener.accept()
        except (BlockingIOError, ConnectionError):
            return
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        if len(self._threads) >= _MAX_CLIENTS:
            sock.close()
            return
        thread = threading.Thread(target=self._relay, args=(sock,), daemon=True)
        self._threads.append(thread)
        thread.start()

    def _close(self) -> None:
        for thread in self._threads:
            thread.join(2)
        self._threads.clear()

    def _relay(self, near: socket.socket) -> None:
        """One connection: four workers, a reader and a writer for each direction."""
        with near:
            try:
                far = socket.create_connection(self._server, timeout=2)
            except OSError:
                return
            with far:
                broken = threading.Event()

                def stopping() -> bool:
                    return broken.is_set() or self._stopping.is_set()

                ends = Channel(near, stopping), Channel(far, stopping)
                workers = []
                for source, target, direction in ((*ends, UP), (*reversed(ends), DOWN)):
                    line: queue.Queue[tuple[float, bytes, int]] = queue.Queue(maxsize=256)
                    reader = (self._read, (source, line, direction, broken))
                    writer = (self._write, (target, line, broken))
                    for function, args in (reader, writer):
                        workers.append(threading.Thread(target=function, args=args, daemon=True))
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join()

    def _read(
        self,
        source: Channel,
        line: queue.Queue[tuple[float, bytes, int]],
        direction: str,
        broken: threading.Event,
    ) -> None:
        profile, free_at = self._profile, 0.0
        chunk = b"-"
        while chunk:
            try:
                chunk = source.recv(16 * 1024, None)
            except OSError:
                broken.set()
                chunk = b""
            now = self.clock()
            if profile.bandwidth_kbps:
                free_at = max(now, free_at) + len(chunk) * 8 / (profile.bandwidth_kbps * 1000)
            due, number = max(now, free_at) + profile.latency_ms / 1000, next(self._ids)
            if chunk:
                # What one recv() returned. Not a segment: those stay inside the kernel.
                self.trace.emit(
                    "link",
                    "http",
                    "packet",
                    packet=number,
                    dir=direction,
                    type="STREAM",
                    index=number,
                    copy=1,
                    size=len(chunk),
                    cause="",
                    copies=1,
                    held_back=False,
                    delay_ms=round((due - now) * 1000, 3),
                )
            line.put((due, chunk, number))

    def _write(
        self, target: Channel, line: queue.Queue[tuple[float, bytes, int]], broken: threading.Event
    ) -> None:
        while True:
            due, chunk, number = line.get()
            while (left := due - self.clock()) > 0 and not (
                broken.is_set() or self._stopping.is_set()
            ):
                time.sleep(min(left, 0.05))
            if not chunk:
                break
            if broken.is_set():
                continue  # keep emptying the line, so the reader is never stuck on it
            try:
                target.send(chunk, 15)
                self.trace.emit("link", "http", "deliver", packet=number, duplicate=False)
            except OSError:
                broken.set()
        try:
            target.sock.shutdown(socket.SHUT_WR)  # pass on the end of the stream
        except OSError:
            pass
