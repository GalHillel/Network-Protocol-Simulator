"""Socket helpers shared by every service and client."""

from __future__ import annotations

import errno
import ipaddress
import selectors
import socket
import sys
import time
from collections.abc import Callable
from typing import Any

Address = tuple[str, int]

WINDOWS = sys.platform == "win32"
# select() on Windows wakes on the 15.6 ms system tick, so short waits need care.
_TICK = 0.018
_NAP = 0.0005
UDP_BUFFER = 4 * 1024 * 1024


def loopback(host: str) -> str:
    """Return ``host`` as an IPv4 loopback address, or refuse it.

    The lab must never answer DHCP or DNS on a network other people use.
    """
    address = ipaddress.IPv4Address("127.0.0.1" if host == "localhost" else host)
    if not address.is_loopback:
        raise ValueError(f"the lab only runs on loopback, not on {host}")
    return str(address)


def udp_socket(address: Address | None = None) -> socket.socket:
    """A non-blocking UDP socket, bound to loopback."""
    host, port = address or ("127.0.0.1", 0)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        _exclusive(sock)
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:
                sock.setsockopt(socket.SOL_SOCKET, option, UDP_BUFFER)
            except OSError:  # macOS refuses sizes over its limit and keeps the default
                pass
        sock.bind((loopback(host), port))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def tcp_listener(address: Address, backlog: int = 64) -> socket.socket:
    host, port = address
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if not WINDOWS:
            # Rebind while old connections are in TIME_WAIT. On Windows the same
            # option would let another program take the port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _exclusive(sock)
        sock.bind((loopback(host), port))
        sock.listen(backlog)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def _exclusive(sock: socket.socket) -> None:
    if sys.platform == "win32":  # written out, so that type checkers know it too
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


def receive(sock: socket.socket) -> tuple[bytes, Address] | None:
    """One datagram from a non-blocking socket, or None when there is none."""
    while True:
        try:
            return sock.recvfrom(65535)
        except (BlockingIOError, InterruptedError):
            return None
        except ConnectionError:
            # An earlier send reached a closed port and the ICMP error is reported
            # here. UDP has no connection to lose, so read on.
            continue


def send(sock: socket.socket, data: bytes, address: Address | None = None) -> bool:
    """Send one datagram. False means the local stack dropped it, as UDP may."""
    try:
        if address is None:
            sock.send(data)
        else:
            sock.sendto(data, address)
        return True
    except (BlockingIOError, InterruptedError, ConnectionError):
        return False
    except OSError as error:
        if error.errno == errno.EMSGSIZE or getattr(error, "winerror", 0) == 10040:
            return False  # larger than a datagram can be
        raise


class Stopped(ConnectionError):
    """The service is stopping, so the exchange was abandoned."""


class Channel:
    """A connected TCP socket whose blocking calls also end when the service stops.

    Closing or shutting down a socket from another thread does not wake a ``recv``
    with a timeout on Windows. So each wait is cut in short slices, and between them
    the flag is checked.
    """

    _SLICE = 0.05

    def __init__(self, sock: socket.socket, stopping: Callable[[], bool] = lambda: False) -> None:
        self.sock = sock
        self._stopping = stopping
        sock.settimeout(self._SLICE)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def recv(self, size: int, timeout: float | None) -> bytes:
        """Between 1 and ``size`` bytes, or nothing at the end of the stream."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self._check(deadline)
            try:
                return self.sock.recv(size)
            except TimeoutError:
                continue

    def send(self, data: bytes, timeout: float | None) -> None:
        """All of ``data``. The kernel may take less in one call, so loop."""
        view = memoryview(data)
        deadline = None if timeout is None else time.monotonic() + timeout
        while view:
            self._check(deadline)
            try:
                view = view[self.sock.send(view) :]
            except TimeoutError:
                continue

    def finish(self) -> None:
        """Say that we are done, then read a little of what the peer still sends.

        Closing a socket with unread data makes TCP reset the connection, and the
        peer may then lose an answer that it has not read yet.
        """
        try:
            self.sock.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.5
            for _ in range(64):
                if not self.recv(16 * 1024, deadline - time.monotonic()):
                    return
        except OSError:
            pass

    def _check(self, deadline: float | None) -> None:
        if self._stopping():
            raise Stopped("the service is stopping")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError


def wait(selector: selectors.BaseSelector, timeout: float | None) -> list[Any]:
    """Like ``select``, but accurate to about a millisecond on Windows too."""
    if timeout is None:
        return selector.select(None)
    if timeout <= 0:
        return selector.select(0)
    if not WINDOWS:
        return selector.select(timeout)
    if timeout > _TICK:
        return selector.select(timeout - _TICK)
    ready = selector.select(0)
    if ready:
        return ready
    time.sleep(min(timeout, _NAP))
    return selector.select(0)
