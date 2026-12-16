"""Decides what a bad network does to each packet. Pure logic: no sockets, no clock.

Every decision is drawn from a generator seeded with the identity of the packet
(seed, direction, type, index, copy number), not from one shared stream. The same
seed therefore loses the same packets in every run, even when threads and timers
interleave differently. Bursts, outages and the queue depend on arrival order and
time by nature, so they repeat only as closely as the timing does.
"""

from __future__ import annotations

import random
from collections import Counter, deque
from dataclasses import asdict, dataclass, field, fields
from typing import Any

# Directions, as the client sees them.
UP = "up"  # client to server: OPEN, ACK, FINACK, DNS queries
DOWN = "down"  # server to client: ACCEPT, DATA, FIN, DNS answers


@dataclass(frozen=True, slots=True)
class Rule:
    """Do ``action`` to one chosen packet, for experiments that must not vary."""

    action: str  # "drop" or "duplicate"
    kind: str  # "DATA", "ACK", "FIN", ...
    index: int
    copy: int = 1  # which transmission of it, starting at 1

    def __post_init__(self) -> None:
        if self.action not in ("drop", "duplicate"):
            raise ValueError(f"unknown action {self.action!r}")


@dataclass(frozen=True, slots=True)
class Profile:
    """The state of the link. Each direction is impaired on its own."""

    name: str = "Custom"
    loss: float = 0.0  # chance to lose a packet to the client
    ack_loss: float = 0.0  # chance to lose a packet to the server
    latency_ms: float = 0.0  # one way
    jitter_ms: float = 0.0  # up to this much more, without changing the order
    duplicate: float = 0.0
    reorder: float = 0.0  # chance to hold a packet back so later ones overtake it
    reorder_gap_ms: float = 30.0
    bandwidth_kbps: float = 0.0  # 0 is unlimited
    queue_kb: float = 64.0  # what waits for the bandwidth; the rest is dropped
    burst: float = 0.0  # chance that a run of losses begins
    burst_length: int = 5
    outage_after: int = 0  # the link dies after this many packets; 0 is never
    outage_ms: float = 0.0  # and comes back after this long; 0 is never
    rules: tuple[Rule, ...] = field(default=())

    def __post_init__(self) -> None:
        for name in ("loss", "ack_loss", "duplicate", "reorder", "burst"):
            if not 0 <= getattr(self, name) <= 1:
                raise ValueError(f"{name} must be from 0 to 1")
        limits = {
            "latency_ms": 5_000,
            "jitter_ms": 5_000,
            "reorder_gap_ms": 5_000,
            "bandwidth_kbps": 10_000_000,
            "outage_ms": 60_000,
            "outage_after": 1_000_000,
        }
        for name, limit in limits.items():
            if not 0 <= getattr(self, name) <= limit:
                raise ValueError(f"{name} must be from 0 to {limit}")
        if not 1 <= self.queue_kb <= 100_000 or not 1 <= self.burst_length <= 1_000:
            raise ValueError("queue_kb or burst_length is out of range")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> Profile:
        known = {f.name for f in fields(cls)}
        if unknown := set(item) - known:
            raise ValueError(f"unknown setting: {', '.join(sorted(unknown))}")
        values = dict(item)
        values["rules"] = tuple(Rule(**rule) for rule in item.get("rules", ()))
        return cls(**values)


PROFILES: dict[str, Profile] = {
    "perfect": Profile("Perfect network"),
    "latency": Profile("High latency", latency_ms=120, jitter_ms=10),
    "lossy": Profile("Lossy network", loss=0.12, ack_loss=0.06, latency_ms=15, jitter_ms=3),
    "unstable": Profile(
        "Unstable network",
        loss=0.06,
        ack_loss=0.04,
        latency_ms=25,
        jitter_ms=15,
        duplicate=0.05,
        reorder=0.08,
        burst=0.01,
        burst_length=4,
    ),
    "narrow": Profile("Narrow link", latency_ms=20, bandwidth_kbps=2_000, queue_kb=32),
    "outage": Profile("Temporary outage", latency_ms=15, outage_after=40, outage_ms=700),
    "blackout": Profile("Permanent failure", latency_ms=15, outage_after=40),
}


@dataclass(frozen=True, slots=True)
class Verdict:
    """When to deliver each copy. No copies means the packet is lost, and why."""

    deliveries: tuple[float, ...]
    cause: str = ""  # "loss", "burst", "queue", "outage" or "rule"
    held_back: bool = False
    copy: int = 1


@dataclass(slots=True)
class _Lane:
    """What one direction of the link remembers between packets."""

    free_at: float = 0.0  # when the bandwidth has sent everything accepted so far
    last_delivery: float = 0.0
    burst_left: int = 0
    queue: deque[tuple[float, int]] = field(default_factory=deque)  # (leaves at, bytes)
    queued: int = 0


class Impairment:
    """Applies a profile. ``judge`` is called once for each packet, in order."""

    def __init__(self, profile: Profile, seed: int = 0) -> None:
        self.profile = profile
        self.seed = seed
        self._seen: Counter[tuple[str, str, int]] = Counter()
        self._lanes = {UP: _Lane(), DOWN: _Lane()}
        self._count = 0
        self._outage_from: float | None = None

    def judge(self, direction: str, kind: str, index: int, size: int, now: float) -> Verdict:
        profile, lane = self.profile, self._lanes[direction]
        self._seen[direction, kind, index] += 1
        copy = self._seen[direction, kind, index]
        # Every draw is made every time, so changing one setting does not change
        # what the others do with the same seed.
        rng = random.Random(f"{self.seed}|{direction}|{kind}|{index}|{copy}")
        lost, burst, twice, late, jitter = (rng.random() for _ in range(5))

        if cause := self._loss(direction, kind, index, copy, lost, burst, now):
            return Verdict((), cause, copy=copy)

        leaves = now
        if profile.bandwidth_kbps:
            while lane.queue and lane.queue[0][0] <= now:
                lane.queued -= lane.queue.popleft()[1]
            if lane.queued + size > profile.queue_kb * 1024:
                return Verdict((), "queue", copy=copy)
            leaves = max(now, lane.free_at) + size * 8 / (profile.bandwidth_kbps * 1000)
            lane.free_at = leaves
            lane.queue.append((leaves, size))
            lane.queued += size

        arrives = leaves + (profile.latency_ms + jitter * profile.jitter_ms) / 1000
        held_back = late < profile.reorder
        if held_back:
            arrives += profile.reorder_gap_ms / 1000
        else:
            arrives = lane.last_delivery = max(arrives, lane.last_delivery)
        ruled = Rule("duplicate", kind, index, copy) in profile.rules
        deliveries = (arrives, arrives) if ruled or twice < profile.duplicate else (arrives,)
        return Verdict(deliveries, held_back=held_back, copy=copy)

    def _loss(
        self,
        direction: str,
        kind: str,
        index: int,
        copy: int,
        lost: float,
        burst: float,
        now: float,
    ) -> str:
        profile, lane = self.profile, self._lanes[direction]
        self._count += 1
        if profile.outage_after and self._count > profile.outage_after:
            if self._outage_from is None:
                self._outage_from = now
            if not profile.outage_ms or now < self._outage_from + profile.outage_ms / 1000:
                return "outage"
        if Rule("drop", kind, index, copy) in profile.rules:
            return "rule"
        if lane.burst_left:
            lane.burst_left -= 1
            return "burst"
        if burst < profile.burst:
            lane.burst_left = profile.burst_length - 1
            return "burst"
        if lost < (profile.loss if direction == DOWN else profile.ack_loss):
            return "loss"
        return ""
