"""The experiments of the demo. The losses are chosen, so it never surprises you."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from ..impairment import PROFILES, Profile, Rule
from .experiment import Plan

_CALM = Profile("Calm link", latency_ms=8)


@dataclass(frozen=True, slots=True)
class Scenario:
    key: str
    plan: Plan
    story: str  # what to watch, for someone who does not know protocols
    expect: str = "done"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.plan.title,
            "story": self.story,
            "expect": self.expect,
            "plan": self.plan.to_dict(),
        }


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        "clean",
        Plan(title="A calm link", profile=_CALM),
        "The picture is cut into 91 pieces. The sender sends one, waits for its "
        "receipt, and only then sends the next.",
    ),
    Scenario(
        "losses",
        Plan(
            title="Chosen losses",
            profile=replace(
                _CALM,
                name="Chosen losses",
                rules=(
                    Rule("drop", "DATA", 12),
                    Rule("drop", "ACK", 31),
                    Rule("duplicate", "DATA", 48),
                    Rule("drop", "DATA", 66),
                    Rule("drop", "DATA", 66, 2),
                ),
            ),
        ),
        "The link now loses piece 12, the receipt for piece 30, and piece 66 twice. "
        "No receipt arrives, the timer runs out and the piece is sent again.",
    ),
    Scenario(
        "random",
        Plan(title="Random losses, one at a time", profile=PROFILES["lossy"], seed=4),
        "Now 12% of the pieces and 6% of the receipts disappear. Every loss stops the "
        "whole transfer until a timer expires.",
    ),
    Scenario(
        "window",
        Plan(title="Random losses, 16 at a time", profile=PROFILES["lossy"], seed=4, window=16),
        "The same bad link, but 16 pieces may travel at once. The receiver keeps what "
        "comes early, and only the missing piece is sent again.",
    ),
    Scenario(
        "dead",
        Plan(
            title="The link dies",
            profile=replace(PROFILES["blackout"], latency_ms=8, outage_after=80),
            max_retries=4,
            idle_timeout=5,
        ),
        "After 80 packets the link stops for good. The sender tries four more times, "
        "waits longer each time, and then reports a failure. No broken file is left.",
        expect="failed",
    ),
)
