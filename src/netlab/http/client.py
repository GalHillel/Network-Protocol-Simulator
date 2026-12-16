"""An HTTP/1.1 download with the same promises as the RUDP one."""

from __future__ import annotations

import base64
import hashlib
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from ..files import Download
from ..net import Address, Channel, Stopped
from ..trace import NULL_TRACE, Trace
from .message import BadMessage, Stream, content_length


class HTTPError(Exception):
    """The download failed. Nothing was written."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class HTTPResult:
    path: Path
    size: int
    sha256: str
    seconds: float  # from connect() to the verified file


def download(
    server: Address,
    name: str,
    folder: Path,
    *,
    save_as: str | None = None,
    replace: bool = False,
    timeout: float = 15.0,
    max_file: int = 1 << 30,
    trace: Trace = NULL_TRACE,
    cancel: threading.Event | None = None,
) -> HTTPResult:
    request = (
        f"GET /{quote(name)} HTTP/1.1\r\nHost: {server[0]}:{server[1]}\r\nConnection: close\r\n\r\n"
    )
    try:
        with Download(folder, save_as or name, replace=replace) as file:
            started = time.perf_counter()  # like RUDP: the file is open, nothing is sent yet
            with socket.create_connection(server, timeout=timeout) as sock:
                channel = Channel(sock, lambda: cancel is not None and cancel.is_set())
                trace.emit("client", "http", "connected")
                channel.send(request.encode("ascii"), timeout)
                stream = Stream(channel)
                head = stream.head(timeout)
                if head is None:
                    raise HTTPError("the server closed the connection without an answer")
                version, status, phrase = head.start
                if not version.startswith("HTTP/1."):
                    raise HTTPError("the answer is not HTTP/1")
                if status != "200":
                    raise HTTPError(f"the server answered {status} {phrase}", int(status))
                size = content_length(head.headers)
                if size > max_file:
                    raise HTTPError("the file is over the size limit")
                hasher, total = hashlib.sha256(), 0
                for piece in stream.body(size, timeout):
                    file.write(piece)
                    hasher.update(piece)
                    total += len(piece)
                    trace.emit(
                        "client", "http", "receive", piece, size=len(piece), total=total, of=size
                    )
                expected = f"sha-256=:{base64.b64encode(hasher.digest()).decode()}:"
                if head.headers.get("repr-digest") != expected:
                    raise HTTPError("the file does not match the server's hash")
                path = file.commit()
                seconds = time.perf_counter() - started
    except Stopped:
        raise HTTPError("cancelled") from None
    except (BadMessage, TimeoutError, ConnectionError) as error:
        raise HTTPError(str(error) or "the server was too slow") from error
    trace.emit("client", "http", "complete", seconds=round(seconds, 6), sha256=hasher.hexdigest())
    return HTTPResult(path, size, hasher.hexdigest(), seconds)
