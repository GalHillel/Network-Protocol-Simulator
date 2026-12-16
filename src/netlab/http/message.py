"""Finding HTTP messages in a TCP stream (RFC 9112, the part the lab needs).

TCP delivers bytes, not messages. One ``recv`` may hold half a request or three of
them, so everything here works on a buffer and never assumes a boundary.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass

from ..net import Channel

MAX_HEAD = 16 * 1024
MAX_HEADERS = 64
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


class BadMessage(Exception):
    """The peer sent something that is not acceptable HTTP."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


@dataclass(frozen=True, slots=True)
class Head:
    """The first line and the headers. Header names are in lower case."""

    start: tuple[str, str, str]
    headers: dict[str, str]


class Stream:
    """Buffered reading from a connection, with a deadline for each head."""

    def __init__(self, channel: Channel) -> None:
        self._channel = channel
        self._buffer = bytearray()

    def head(self, timeout: float) -> Head | None:
        """The next message head, or None if the peer closed between messages.

        ``timeout`` covers the whole head, so a peer that sends one byte at a time
        cannot hold the connection for longer.
        """
        deadline = time.monotonic() + timeout
        while (end := self._buffer.find(b"\r\n\r\n")) < 0:
            if len(self._buffer) > MAX_HEAD:
                raise BadMessage(431, "the headers are too long")
            data = self._channel.recv(8192, deadline - time.monotonic())
            if not data:
                if self._buffer:
                    raise BadMessage(400, "the connection closed inside the headers")
                return None
            self._buffer += data
        if end > MAX_HEAD:
            raise BadMessage(431, "the headers are too long")
        head = bytes(self._buffer[:end])
        del self._buffer[: end + 4]
        return parse_head(head)

    def body(self, size: int, timeout: float) -> Iterator[bytes]:
        """Yield exactly ``size`` bytes. A shorter stream is an error, not an end."""
        left = size
        while left:
            if self._buffer:
                piece = bytes(self._buffer[:left])
                del self._buffer[:left]
            else:
                piece = self._channel.recv(min(left, 256 * 1024), timeout)
                if not piece:
                    raise BadMessage(502, f"the connection closed {left} bytes too early")
            left -= len(piece)
            yield piece


def parse_head(data: bytes) -> Head:
    try:
        lines = data.decode("ascii").split("\r\n")
    except UnicodeDecodeError:
        raise BadMessage(400, "the headers are not ASCII") from None
    start = lines[0].split(" ", 2)
    if len(start) != 3 or not all(start[:2]):
        raise BadMessage(400, "the first line is not valid")
    if len(lines) - 1 > MAX_HEADERS:
        raise BadMessage(431, "there are too many headers")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or not _TOKEN.fullmatch(name):
            raise BadMessage(400, "a header is not valid")
        name, value = name.lower(), value.strip(" \t")
        if any(char < " " and char != "\t" for char in value):
            raise BadMessage(400, "a header has a control character")
        if name in headers:
            if name in ("content-length", "host", "transfer-encoding"):
                raise BadMessage(400, f"{name} appears twice")
            value = f"{headers[name]}, {value}"
        headers[name] = value
    return Head((start[0], start[1], start[2]), headers)


def content_length(headers: dict[str, str]) -> int:
    value = headers.get("content-length", "0")
    if not (value.isascii() and value.isdigit()):
        raise BadMessage(400, "Content-Length is not a number")
    return int(value)
