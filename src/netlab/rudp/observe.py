"""Tells the link what an RUDP datagram is, so a rule can say "DATA 4"."""

from __future__ import annotations

from ..link import Classifier
from .packet import HEADER_SIZE, peek, unwrap


def classifier() -> Classifier:
    """Number DATA, ACK and FIN from the start of their session, as people do.

    ACK n means "n chunks have arrived in order". The first sequence number is
    learned from ACCEPT as it passes.
    """
    first: dict[bytes, int] = {}
    near: dict[tuple[bytes, str], int] = {}

    def classify(direction: str, data: bytes) -> tuple[str, int, dict[str, object]]:
        seen = peek(data)
        if seen is None:
            return "UNKNOWN", 0, {}
        kind, seq = seen
        session = data[4:8]
        if kind == "ACCEPT":
            first.setdefault(session, seq)
        start = first.get(session)
        index = 0
        if start is not None and kind in ("DATA", "ACK", "FIN", "FINACK"):
            reference = near.get((session, direction), start)
            absolute = unwrap(seq, reference)
            near[session, direction] = max(reference, absolute)
            index = absolute - start
        return kind, index, {"seq": seq, "payload": len(data) - HEADER_SIZE}

    return classify
