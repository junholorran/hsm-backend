"""Read-only assessment of a pending Kairos plan for offline replay."""

from dataclasses import dataclass
from typing import Iterable, Literal, Mapping


@dataclass(frozen=True)
class PauseEvidence:
    sequence_id: str
    break_ts: int
    break_level: float


def pending_plan_pause(
    plan: Mapping,
    subsequent_breaks: Iterable[Mapping],
    *,
    execution_state: Literal["pending", "filled", "unknown", "closed"],
    delivered_ts: int,
    cutoff_ts: int,
) -> PauseEvidence | None:
    """Return the first opposing close on the plan's own pair and timeframe.

    An observed structural break can pause a pending plan without qualifying
    an opposite entry. Callers must supply the actual execution state and
    normalize scanner events to include the pair.
    """
    if execution_state != "pending" or plan["tipo"] != "UNIFIED_ZONE":
        return None

    opposite = {"UP": "DOWN", "DOWN": "UP"}[plan["direction"]]
    eligible = (
        event for event in subsequent_breaks
        if event["pair"] == plan["pair"]
        and event["tf"] == plan["tf"]
        and event["direction"] == opposite
        and event["tipo"] in {"UNIFIED_SHIFT", "UNIFIED_STRUCTURE_OBSERVED"}
        and delivered_ts < event["break_ts"]
        <= event["confirmation_close_ts"] <= cutoff_ts
    )
    first = min(
        eligible,
        key=lambda event: (
            event["break_ts"], event["confirmation_close_ts"], event["sequence_id"]
        ),
        default=None,
    )
    if first is None:
        return None
    return PauseEvidence(
        sequence_id=first["sequence_id"],
        break_ts=first["break_ts"],
        break_level=first["break_level"],
    )
