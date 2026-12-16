"""HTTP/1.1 over TCP: GET and HEAD for the files of one folder."""

from __future__ import annotations

import base64
import hashlib
import logging
import mimetypes
import socket
import threading
from collections.abc import Callable
from email.utils import formatdate
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote, unquote

from ..files import NameRefused, shared_file
from ..net import Address, Channel, tcp_listener
from ..service import Service
from ..trace import NULL_TRACE, Trace
from .message import BadMessage, Head, Stream, content_length

log = logging.getLogger("netlab.http")


class HTTPServer(Service):
    """One thread for each connection, up to a limit. Connections are persistent."""

    name = "http"

    def __init__(
        self,
        root: Path,
        address: Address = ("127.0.0.1", 0),
        *,
        max_connections: int = 32,
        head_timeout: float = 5.0,
        send_timeout: float = 15.0,
        trace: Trace = NULL_TRACE,
    ) -> None:
        super().__init__(address, trace=trace)
        self.root = root
        self._max_connections = max_connections
        self._head_timeout = head_timeout
        self._send_timeout = send_timeout
        self._guard = threading.Lock()
        self._connections: dict[socket.socket, threading.Thread] = {}
        self._digests: dict[tuple[Path, int, int], bytes] = {}

    @property
    def connections(self) -> int:
        with self._guard:
            return len(self._connections)

    def _open(self) -> None:
        mimetypes.init()  # reads the Windows registry once; not during a request
        listener = tcp_listener(self._requested)
        self.address = listener.getsockname()
        self._watch(listener, self._accept)

    def _accept(self, listener: socket.socket) -> None:
        try:
            sock, _ = listener.accept()
        except (BlockingIOError, ConnectionError):
            return
        sock.setblocking(True)
        with self._guard:
            count = len(self._connections)
            if count >= 2 * self._max_connections:
                sock.close()  # not even time to say no
                return
            work = self._serve if count < self._max_connections else self._refuse
            thread = threading.Thread(target=self._connection, args=(sock, work), daemon=True)
            self._connections[sock] = thread
            # Started under the lock, so that stop() never joins a thread too early.
            thread.start()

    def _connection(self, sock: socket.socket, work: Callable[[Channel], None]) -> None:
        try:
            with sock:
                work(Channel(sock, self._stopping.is_set))
        except OSError:  # the client left, was too slow, or the server is stopping
            pass
        except Exception:
            log.exception("a connection failed")
        finally:
            with self._guard:
                self._connections.pop(sock, None)

    def _refuse(self, channel: Channel) -> None:
        channel.send(_response(503, close=True), 1)
        channel.finish()

    def _close(self) -> None:
        with self._guard:
            threads = list(self._connections.values())
        for thread in threads:  # each one notices the flag within 50 ms
            thread.join(2)

    # -- one connection ------------------------------------------------------

    def _serve(self, channel: Channel) -> None:
        stream = Stream(channel)
        while self._exchange(channel, stream):
            pass
        channel.finish()

    def _exchange(self, channel: Channel, stream: Stream) -> bool:
        """Answer one request. True if the connection stays open."""
        request = None
        try:
            request = stream.head(self._head_timeout)
            if request is None:
                return False
            path, size, digest = self._route(request)
        except TimeoutError:
            channel.send(_response(408, close=True), 1)
            return False
        except BadMessage as error:
            # After a malformed request the next boundary is unknown: close.
            return self._fail(channel, error.status, str(error), close=True)
        except NameRefused as error:
            return self._fail(channel, 403, str(error), request)
        except FileNotFoundError:
            return self._fail(channel, 404, "there is no such file", request)
        method, _, version = request.start
        connection = request.headers.get("connection", "").lower()
        close = connection == "close" or (version == "HTTP/1.0" and connection != "keep-alive")
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        headers = {
            "Content-Type": kind,
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}",
            "X-Content-Type-Options": "nosniff",
            "Repr-Digest": f"sha-256=:{base64.b64encode(digest).decode()}:",
        }
        channel.send(_response(200, size=size, close=close, headers=headers), self._send_timeout)
        if method == "GET":
            with open(path, "rb") as file:
                left = size
                while left:
                    block = file.read(min(left, 256 * 1024))
                    if not block:  # the file shrank: closing early tells the client
                        return False
                    channel.send(block, self._send_timeout)
                    left -= len(block)
        self.trace.emit("server", "http", "response", status=200, method=method, size=size)
        return not close

    def _fail(
        self,
        channel: Channel,
        status: int,
        why: str,
        request: Head | None = None,
        *,
        close: bool = False,
    ) -> bool:
        self.trace.emit("server", "http", "response", status=status, why=why)
        answer = _response(status, body=f"{why}\n".encode(), close=close)
        if request is not None and request.start[0] == "HEAD":
            # A body here would be read as the start of the next answer.
            answer = answer[: answer.index(b"\r\n\r\n") + 4]
        channel.send(answer, self._send_timeout)
        return not close

    def _route(self, request: Head) -> tuple[Path, int, bytes]:
        method, target, version = request.start
        self.trace.emit("server", "http", "request", method=method[:16], target=target[:200])
        if version not in ("HTTP/1.1", "HTTP/1.0"):
            raise BadMessage(505, "only HTTP/1.1 is supported")
        if version == "HTTP/1.1" and "host" not in request.headers:
            raise BadMessage(400, "the Host header is missing")
        if "transfer-encoding" in request.headers or content_length(request.headers):
            raise BadMessage(413, "a request body is not accepted")
        if method not in ("GET", "HEAD"):
            raise BadMessage(405, "only GET and HEAD are supported")
        if not target.startswith("/"):
            raise BadMessage(400, "the target is not a path")
        try:
            name = unquote(target[1:].partition("?")[0], errors="strict")
        except UnicodeDecodeError:
            raise BadMessage(400, "the path is not UTF-8") from None
        path = shared_file(self.root, name)
        info = path.stat()
        return path, info.st_size, self._digest(path, info.st_size, info.st_mtime_ns)

    def _digest(self, path: Path, size: int, changed: int) -> bytes:
        key = (path, size, changed)
        with self._guard:
            known = self._digests.get(key)
        if known is None:
            hasher = hashlib.sha256()
            with open(path, "rb") as file:
                while block := file.read(1 << 20):
                    hasher.update(block)
            known = hasher.digest()
            with self._guard:
                if len(self._digests) >= 256:
                    self._digests.clear()
                self._digests[key] = known
        return known


def _response(
    status: int,
    *,
    body: bytes = b"",
    size: int | None = None,
    close: bool = False,
    headers: dict[str, str] | None = None,
) -> bytes:
    lines = [f"HTTP/1.1 {status} {HTTPStatus(status).phrase}"]
    fields = {
        "Date": formatdate(usegmt=True),
        "Content-Length": str(len(body) if size is None else size),
        **({"Content-Type": "text/plain; charset=utf-8"} if body else {}),
        **({"Allow": "GET, HEAD"} if status == 405 else {}),
        **({"Connection": "close"} if close else {}),
        **(headers or {}),
    }
    lines += [f"{name}: {value}" for name, value in fields.items()]
    return "\r\n".join(lines).encode("ascii") + b"\r\n\r\n" + body
