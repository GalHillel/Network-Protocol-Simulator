from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from netlab.trace import Trace


@pytest.fixture
def trace() -> Trace:
    return Trace()


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    folder = tmp_path / "shared"
    folder.mkdir()
    return folder


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    return tmp_path / "inbox"


@pytest.fixture(autouse=True)
def nothing_left_behind():
    """Every test must end with the threads it started with."""
    before = set(threading.enumerate())
    yield
    for thread in set(threading.enumerate()) - before:
        thread.join(3)
    left = [t.name for t in set(threading.enumerate()) - before if t.is_alive()]
    assert not left, f"threads still running: {left}"


@pytest.fixture
def udp():
    """Plain UDP sockets that act as a hostile or hand-written peer."""
    made: list[socket.socket] = []

    def make() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(3)
        made.append(sock)
        return sock

    yield make
    for sock in made:
        sock.close()


def kinds(trace: Trace, kind: str, **match: object) -> list[dict]:
    """The data of every event of one kind."""
    return [
        event.data
        for event in trace.events()
        if event.kind == kind and all(event.data.get(k) == v for k, v in match.items())
    ]
