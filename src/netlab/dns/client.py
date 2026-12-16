"""Ask a DNS server one question."""

from __future__ import annotations

import secrets
import socket
import time

from ..net import Address
from ..trace import NULL_TRACE, Trace
from .codec import DNSFormatError, Message, Question, RCode, RType


class DNSError(Exception):
    """No usable answer arrived."""


def resolve(
    server: Address,
    name: str,
    kind: RType = RType.A,
    *,
    timeout: float = 1.0,
    tries: int = 3,
    trace: Trace = NULL_TRACE,
) -> Message:
    """The server's answer, whatever its RCODE. Raises DNSError if there is none."""
    query = Message(secrets.randbits(16), (Question(name, kind),))
    data = query.encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(server)
        for attempt in range(1, tries + 1):
            trace.emit("client", "dns", "ask", raw=data, name=name, type=kind.name, attempt=attempt)
            started = time.perf_counter()
            deadline = started + timeout
            try:
                sock.send(data)
                while (left := deadline - time.perf_counter()) > 0:
                    sock.settimeout(left)
                    raw = sock.recv(65535)
                    try:
                        answer = Message.decode(raw)
                    except DNSFormatError:
                        continue
                    if (
                        answer.id == query.id
                        and answer.response
                        and [q.key() for q in answer.questions]
                        == [q.key() for q in query.questions]
                    ):
                        trace.emit(
                            "client",
                            "dns",
                            "resolved",
                            name=name,
                            type=kind.name,
                            rcode=RCode(answer.rcode).name,
                            answers=[record.to_dict() for record in answer.answers],
                            ms=round((time.perf_counter() - started) * 1000, 3),
                        )
                        return answer
            except (TimeoutError, ConnectionError):
                # Refused means that the port is closed now. It may open before the
                # next attempt, so wait out the rest of this one.
                time.sleep(max(0.0, deadline - time.perf_counter()))
    trace.emit("client", "dns", "failed", name=name, type=kind.name)
    raise DNSError(f"no answer about {name} after {tries} attempts")
