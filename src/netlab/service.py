"""One lifecycle for every server in the lab: start, ready, stop, start again."""

from __future__ import annotations

import abc
import logging
import selectors
import socket
import threading
import time
from collections.abc import Callable

from .net import Address, loopback, wait
from .trace import NULL_TRACE, Trace

log = logging.getLogger("netlab")


class ServiceError(RuntimeError):
    """The service cannot do that in its current state."""


class Service(abc.ABC):
    """A loopback server with one event-loop thread that owns all of its state.

    ``start`` returns after the sockets are bound, so the caller can connect at
    once and gets a bind error as an exception. ``stop`` wakes the loop, waits for
    it and leaves no socket or thread behind.
    """

    name = "service"

    def __init__(self, address: Address = ("127.0.0.1", 0), *, trace: Trace = NULL_TRACE) -> None:
        self._requested: Address = (loopback(address[0]), address[1])
        self.address: Address = self._requested
        self.trace = trace
        self.clock: Callable[[], float] = time.perf_counter
        self._lifecycle = threading.Lock()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None

    # -- for subclasses ------------------------------------------------------

    @abc.abstractmethod
    def _open(self) -> None:
        """Bind and register sockets. Set ``self.address``."""

    def _tick(self, now: float) -> float | None:
        """Do what is due and return when to be called again, or None."""
        return None

    def _close(self) -> None:
        """Release what ``_open`` did not register."""

    def _watch(self, sock: socket.socket, on_ready: Callable[[socket.socket], object]) -> None:
        self._selector.register(sock, selectors.EVENT_READ, on_ready)

    def _unwatch(self, sock: socket.socket) -> None:
        try:
            self._selector.unregister(sock)
        except (KeyError, ValueError):
            pass
        sock.close()

    # -- lifecycle -----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, *, same_address: bool = False) -> Service:
        """Start, on the address of the previous time if ``same_address``."""
        with self._lifecycle:
            if self._thread is not None:
                raise ServiceError(f"{self.name} is already running")
            if same_address:
                self._requested = self.address
            self._stopping.clear()
            self.error = None
            self._selector = selectors.DefaultSelector()
            self._wake_in, self._wake_out = socket.socketpair()
            self._wake_out.setblocking(False)
            self._watch(self._wake_out, lambda sock: sock.recv(64))
            try:
                self._open()
            except BaseException:
                self._release()
                raise
            self._thread = threading.Thread(
                target=self._run, name=f"netlab-{self.name}", daemon=True
            )
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """Stop and release everything. Safe to call twice."""
        with self._lifecycle:
            if self._thread is None:
                return
            self._stopping.set()
            self._wake()
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise ServiceError(f"{self.name} did not stop within {timeout} s")
            self._thread = None

    def _wake(self) -> None:
        try:
            self._wake_in.send(b"!")
        except OSError:  # the loop has ended and closed the pair
            pass

    def _run(self) -> None:
        try:
            while not self._stopping.is_set():
                deadline = self._tick(self.clock())
                timeout = None if deadline is None else deadline - self.clock()
                for key, _ in wait(self._selector, timeout):
                    if key.fileobj.fileno() != -1:  # an earlier callback may have closed it
                        key.data(key.fileobj)
        except Exception as error:
            self.error = error
            log.exception("%s stopped because of an error", self.name)
        finally:
            self._release()

    def _release(self) -> None:
        try:
            self._close()
        finally:
            for key in list(self._selector.get_map().values()):
                key.fileobj.close()  # type: ignore[union-attr]
            self._selector.close()
            self._wake_in.close()

    def __enter__(self) -> Service:
        if not self.running:
            self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
