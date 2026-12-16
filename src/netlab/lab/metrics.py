"""Numbers computed from the events of a run, and from nothing else."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from statistics import median
from typing import TYPE_CHECKING, Any

from ..trace import Event

if TYPE_CHECKING:
    from .experiment import Plan


def summarize(events: Iterable[Event], plan: Plan) -> dict[str, Any]:
    """What happened in a run.

    ``goodput`` counts each byte of the file once. ``throughput`` counts everything
    the endpoints put on the wire, with headers, copies and ACKs. Speeds are in
    kilobits per second and exist only for a transfer that was completed.
    """
    causes: Counter[str] = Counter()
    sends: Counter[str] = Counter()
    count: Counter[str] = Counter()
    rtt: list[float] = []
    file_bytes = payload_sent = wire = 0
    seconds: float | None = None
    digest = ""
    for event in events:
        kind, data = event.kind, event.data
        if event.source == "link" and kind in ("packet", "drop"):
            count["packets"] += 1
            wire += data["size"]
            if kind == "drop":
                causes[data["cause"]] += 1
            elif data["copies"] > 1:
                count["copied_by_link"] += 1
            if data.get("held_back"):
                count["held_back_by_link"] += 1
        elif event.source == "link" and kind == "relay":
            wire += data["size"]
        elif event.source == "link":
            continue  # "deliver" here means a datagram, not a piece of the file
        elif kind == "send_data":
            sends[data["cause"]] += 1
            payload_sent += data["size"]
        elif kind == "rtt":
            rtt.append(data["sample_ms"])
        elif (event.proto, kind) in (("rudp", "deliver"), ("http", "receive")):
            file_bytes = data["total"]
        elif kind == "complete":
            seconds = data["seconds"]
            digest = data.get("sha256", digest)
        elif kind == "verified":
            digest = data["sha256"]
        elif kind in ("timeout", "duplicate", "held", "outside_window"):
            count[kind] += 1

    retransmissions = sum(sends.values()) - sends["new"]
    summary: dict[str, Any] = {
        "seconds": seconds,
        "bytes": file_bytes,
        "sha256": digest,
        "verified": bool(digest and seconds is not None),
        "wire_bytes": wire,
        "goodput_kbps": _rate(file_bytes, seconds),
        "throughput_kbps": _rate(wire, seconds),
    }
    if plan.protocol == "rudp":
        typical = round(median(rtt), 3) if rtt else None
        summary |= {
            "packets": count["packets"],
            "data_packets": sum(sends.values()),
            "retransmissions": retransmissions,
            "timeouts": count["timeout"],
            "fast_retransmissions": sends["fast"],
            "dropped": sum(causes.values()),
            "dropped_by_cause": dict(causes),
            "duplicates": count["duplicate"],
            "out_of_order": count["held"],
            "copied_by_link": count["copied_by_link"],
            "held_back_by_link": count["held_back_by_link"],
            "rtt_ms": typical,
            "rtt_min_ms": min(rtt, default=None),
            "rtt_p95_ms": sorted(rtt)[int(len(rtt) * 0.95)] if rtt else None,
            "rtt_samples": len(rtt),
            # How much of the sent file data was needed.
            "efficiency": round(file_bytes / payload_sent, 4) if payload_sent else None,
            # Theory, not a measurement: one window for each round trip.
            "window_limit_kbps": _rate(plan.window * plan.chunk, typical / 1000)
            if typical
            else None,
        }
    return summary


def _rate(size: int, seconds: float | None) -> float | None:
    return round(size * 8 / seconds / 1000, 1) if seconds and size else None
