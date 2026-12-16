"""A run in the formats of other tools."""

from __future__ import annotations

import csv
import io
import json

from ..pcap import write_pcapng
from .experiment import Run


def export(run: Run, suffix: str) -> bytes:
    """A run as ``.json``, ``.csv`` or ``.pcapng``."""
    events = run.trace.events()
    if suffix == ".json":
        return run.to_json().encode("utf-8")
    if suffix == ".pcapng":
        return write_pcapng(events, run.started_at)
    if suffix == ".csv":
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(["id", "seconds", "source", "protocol", "event", "details"])
        for e in events:
            details = json.dumps(e.data, ensure_ascii=False)
            writer.writerow([e.id, f"{e.t:.6f}", e.source, e.proto, e.kind, details])
        return out.getvalue().encode("utf-8")
    raise ValueError("the output name must end in .pcapng, .csv or .json")
