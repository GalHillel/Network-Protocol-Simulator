"""One experiment: a real file, a real protocol and a link in a chosen state."""

from __future__ import annotations

import itertools
import json
import secrets
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import __version__
from ..http import HTTPError, HTTPServer, download
from ..impairment import PROFILES, Profile
from ..link import TCPLink, UDPLink
from ..rudp import Config, RUDPServer, TransferFailed, fetch
from ..rudp.observe import classifier
from ..trace import Event, Trace
from .metrics import summarize
from .samples import PICTURE, prepare

FORMAT = "netlab-run/1"


@dataclass(frozen=True, slots=True)
class Plan:
    protocol: str = "rudp"  # or "http"
    file: str = PICTURE
    window: int = 1
    chunk: int = 1200
    seed: int = 1
    profile: Profile = field(default_factory=Profile)
    max_retries: int = 8
    idle_timeout: float = 15.0
    title: str = ""

    def __post_init__(self) -> None:
        if self.protocol not in ("rudp", "http"):
            raise ValueError("the protocol must be rudp or http")
        if not 1 <= self.idle_timeout <= 120 or not 0 <= self.max_retries <= 20:
            raise ValueError("idle_timeout or max_retries is out of range")
        Config(window=self.window, chunk=self.chunk)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "profile": self.profile.to_dict()}

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> Plan:
        values = dict(item)
        profile = values.get("profile", "perfect")
        values["profile"] = (
            PROFILES[profile] if isinstance(profile, str) else Profile.from_dict(profile)
        )
        return cls(**values)

    @property
    def method(self) -> str:
        if self.protocol == "http":
            return "HTTP over TCP"
        return "Stop-and-Wait" if self.window == 1 else f"Selective Repeat, window {self.window}"


_numbers = itertools.count(1)


@dataclass(slots=True)
class Run:
    plan: Plan
    trace: Trace = field(default_factory=Trace)
    id: str = field(default_factory=lambda: f"{next(_numbers)}-{secrets.token_hex(3)}")
    status: str = "running"  # "running", "done", "failed" or "cancelled"
    error: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    recorded: bool = False  # read back from a file, not performed now

    def brief(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "plan": self.plan.to_dict(),
            "method": self.plan.method,
            "status": self.status,
            "error": self.error,
            "summary": self.summary,
            "started_at": self.started_at,
            "recorded": self.recorded,
        }

    def to_json(self) -> str:
        """The run with every packet, to open again later."""
        return json.dumps(
            {
                "format": FORMAT,
                "version": __version__,
                **self.brief(),
                "events": [event.to_dict(with_raw=True) for event in self.trace.events()],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str) -> Run:
        """Read a saved run. The numbers are computed again from its events."""
        try:
            item = json.loads(text, parse_constant=_not_a_number)
            json.dumps(item, ensure_ascii=False).encode("utf-8")  # no broken characters
            if item["format"] != FORMAT:
                raise ValueError(f"unknown format {item['format']!r}")
            plan = Plan.from_dict(item["plan"])
            status = str(item["status"])
            if status not in ("done", "failed", "cancelled"):
                raise ValueError("the run was not finished")
            trace = Trace.replay(Event.from_dict(event) for event in item["events"])
            return cls(
                plan,
                trace,
                status=status,
                error=str(item["error"]),
                summary=summarize(trace.events(), plan),
                started_at=float(item["started_at"]),
                recorded=True,
            )
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
            raise ValueError(f"this is not a saved run: {error}") from None


def _not_a_number(name: str) -> None:
    raise ValueError(f"{name} is not allowed in a saved run")


def perform(run: Run, shared: Path, *, cancel: threading.Event | None = None) -> Run:
    """Do the experiment and fill in the status and the summary.

    The client, the link and the server run in this process, each with its own
    sockets and thread. Every packet crosses the loopback interface twice.
    """
    plan, trace = run.plan, run.trace
    trace.emit("lab", "lab", "start", plan=plan.to_dict(), method=plan.method)
    try:
        with tempfile.TemporaryDirectory(prefix="netlab-") as inbox:
            if plan.protocol == "rudp":
                _over_rudp(plan, trace, shared, Path(inbox), cancel)
            else:
                _over_http(plan, trace, shared, Path(inbox), cancel)
        run.status = "done"
    except (TransferFailed, HTTPError, OSError, ValueError) as error:
        stopped = cancel is not None and cancel.is_set()
        run.status = "cancelled" if stopped else "failed"
        run.error = str(error)
    run.summary = summarize(trace.events(), plan)
    trace.emit("lab", "lab", "end", status=run.status, error=run.error, summary=run.summary)
    return run


def _over_rudp(
    plan: Plan, trace: Trace, shared: Path, inbox: Path, cancel: threading.Event | None
) -> None:
    config = Config(
        window=plan.window,
        chunk=plan.chunk,
        max_retries=plan.max_retries,
        idle_timeout=plan.idle_timeout,
        linger=0.3,
    )
    # The seed also fixes the session and the sequence numbers, so that two runs put
    # identical packets on the wire.
    session = (plan.seed * 2_654_435_761 + 1) % 2**32
    first = plan.seed * 40_503 % 2**16
    server = RUDPServer(
        shared, config=replace(config, window=256), trace=trace, first_seq=lambda: first
    )
    with server:
        link = UDPLink(
            server.address, plan.profile, seed=plan.seed, classify=classifier(), trace=trace
        )
        with link:
            fetch(
                link.address,
                plan.file,
                inbox,
                config=config,
                session=session,
                trace=trace,
                cancel=cancel,
            )


def _over_http(
    plan: Plan, trace: Trace, shared: Path, inbox: Path, cancel: threading.Event | None
) -> None:
    with (
        HTTPServer(shared, trace=trace) as server,
        TCPLink(server.address, plan.profile, trace=trace) as link,
    ):
        download(link.address, plan.file, inbox, trace=trace, cancel=cancel)


def workspace() -> tempfile.TemporaryDirectory[str]:
    """A temporary shared folder that already holds the sample picture."""
    folder = tempfile.TemporaryDirectory(prefix="netlab-shared-")
    prepare(Path(folder.name))
    return folder
