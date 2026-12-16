"""Repeatable measurements of the transports on one file and one set of links."""

from __future__ import annotations

import os
import platform
import sys
import time
from collections.abc import Callable
from pathlib import Path
from statistics import median
from typing import Any

from .. import __version__
from ..impairment import Profile
from .experiment import Plan, Run, perform, workspace
from .samples import noise

SIZE = 256 * 1024
LINKS: tuple[tuple[str, Profile], ...] = (
    ("No delay", Profile()),
    ("RTT 20 ms", Profile(latency_ms=10)),
    ("RTT 100 ms", Profile(latency_ms=50)),
    ("RTT 20 ms, 2% loss", Profile(latency_ms=10, loss=0.02, ack_loss=0.02)),
    ("RTT 20 ms, 10% loss", Profile(latency_ms=10, loss=0.10, ack_loss=0.10)),
    ("RTT 20 ms, 4 Mbit/s", Profile(latency_ms=10, bandwidth_kbps=4_000, queue_kb=64)),
)
METHODS: tuple[tuple[str, str, int], ...] = (
    ("RUDP, window 1", "rudp", 1),
    ("RUDP, window 8", "rudp", 8),
    ("RUDP, window 64", "rudp", 64),
    ("HTTP over TCP", "http", 1),
)


def benchmark(repeats: int = 5, progress: Callable[[str], None] = lambda _: None) -> dict[str, Any]:
    """Every method on every link. Each repeat has its own seed, shared by the methods."""
    rows = []
    with workspace() as folder:
        (Path(folder) / "noise.bin").write_bytes(noise(SIZE))
        for link, profile in LINKS:
            for label, protocol, window in METHODS:
                if protocol == "http" and (profile.loss or profile.ack_loss):
                    continue  # the relay cannot lose a TCP segment, so there is nothing to compare
                progress(f"{link}: {label}")
                results = []
                for seed in range(1, repeats + 1):
                    plan = Plan(protocol, "noise.bin", window, 1200, seed, profile, max_retries=12)
                    run = perform(Run(plan), Path(folder))
                    if run.status != "done":
                        raise RuntimeError(f"{label} on {link} failed: {run.error}")
                    results.append(run.summary)
                speeds = [summary["goodput_kbps"] for summary in results]
                rows.append(
                    {
                        "link": link,
                        "method": label,
                        "goodput_kbps": median(speeds),
                        "min_kbps": min(speeds),
                        "max_kbps": max(speeds),
                        "seconds": median(summary["seconds"] for summary in results),
                        "retransmissions": median(s.get("retransmissions", 0) for s in results),
                        "rtt_ms": median(s["rtt_ms"] for s in results)
                        if protocol == "rudp"
                        else None,
                    }
                )
    return {
        "version": __version__,
        "date": time.strftime("%Y-%m-%d"),
        "system": f"{platform.system()} {platform.release()}, {platform.machine()}",
        "processors": os.cpu_count(),
        "python": sys.version.split()[0],
        "bytes": SIZE,
        "repeats": repeats,
        "rows": rows,
    }


def markdown(report: dict[str, Any]) -> str:
    """One table: links down, methods across, median goodput in Mbit/s."""
    cells = {(row["link"], row["method"]): row for row in report["rows"]}
    methods = [label for label, _, _ in METHODS]
    lines = [
        "| Link | " + " | ".join(methods) + " |",
        "| :--- |" + " ---: |" * len(methods),
    ]
    for link, _ in LINKS:
        values = []
        for method in methods:
            row = cells.get((link, method))
            values.append(f"{row['goodput_kbps'] / 1000:.2f}" if row else "not comparable")
        lines.append(f"| {link} | " + " | ".join(values) + " |")
    return "\n".join(lines)
