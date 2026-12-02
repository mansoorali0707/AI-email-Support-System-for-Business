"""Step 4: deterministic, explainable priority score. The LLM only supplies signals."""

from dataclasses import dataclass, field
from typing import Optional

from app.yaml_config import triage_config

LEVELS = ["P1", "P2", "P3", "P4"]


@dataclass
class PriorityResult:
    priority: str
    score: int
    breakdown: list[dict] = field(default_factory=list)


def score_ticket(
    category: str,
    signals: list[str],
    sentiment: Optional[str],
    tier: Optional[str],
    repeat_contact: bool,
) -> PriorityResult:
    cfg = triage_config().priority
    parts: list[dict] = []

    def add(reason: str, points: int) -> None:
        if points:
            parts.append({"reason": reason, "points": points})

    add(f"category:{category}", int(cfg["base"].get(category, 10)))
    for sig in signals:
        add(f"signal:{sig}", int(cfg["signals"].get(sig, 0)))
    if sentiment:
        add(f"sentiment:{sentiment}", int(cfg["sentiment"].get(sentiment, 0)))
    if tier:
        add(f"tier:{tier}", int(cfg["tier"].get(tier, 0)))
    if repeat_contact:
        add("repeat_contact", int(cfg["repeat_contact_points"]))

    total = sum(p["points"] for p in parts)
    priority = "P4"
    for level in LEVELS:
        if total >= int(cfg["thresholds"][level]):
            priority = level
            break
    return PriorityResult(priority, total, parts)


def bump(priority: str) -> str:
    i = LEVELS.index(priority) if priority in LEVELS else 2
    return LEVELS[max(0, i - 1)]


def rank(priority: Optional[str]) -> int:
    return LEVELS.index(priority) if priority in LEVELS else 9
