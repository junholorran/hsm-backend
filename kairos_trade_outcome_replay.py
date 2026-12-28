"""Compare shadow exits against ordered public trades from the same contract."""

from dataclasses import dataclass
from typing import Iterable, Literal


@dataclass(frozen=True)
class ReplayOutcome:
    state: str
    entry_ts: int | None = None
    exit_ts: int | None = None
    gross_r: float | None = None


def replay_outcome(
    trades: Iterable[tuple[int, float]],
    *,
    delivered_ts: int,
    side: Literal["UP", "DOWN"],
    entry: float,
    stop: float,
    target: float,
    pause_ts: int | None = None,
) -> ReplayOutcome:
    """Estimate a limit entry and bracket exits, using ordered trade prints.

    A trade at the limit is evidence of price availability, not account fill.
    The input must cover the interval being scored and preserve exchange order.
    """
    direction = {"UP": 1, "DOWN": -1}[side]
    risk = (entry - stop) * direction
    reward = (target - entry) * direction
    if risk <= 0 or reward <= 0:
        raise ValueError("Stop and target must lie on opposite sides of entry")

    entry_ts = None
    previous_ts = None
    for timestamp, price in trades:
        if previous_ts is not None and timestamp < previous_ts:
            raise ValueError("Trade timestamps must be ordered")
        previous_ts = timestamp
        if timestamp <= delivered_ts:
            continue
        if entry_ts is None:
            if pause_ts is not None and timestamp >= pause_ts:
                return ReplayOutcome("paused")
            if (price - entry) * direction > 0:
                continue
            entry_ts = timestamp
        if (price - stop) * direction <= 0:
            return ReplayOutcome("stop", entry_ts, timestamp, -1.0)
        if (price - target) * direction >= 0:
            return ReplayOutcome("target", entry_ts, timestamp, reward / risk)
    if entry_ts is not None:
        return ReplayOutcome("open_at_cutoff", entry_ts)
    return ReplayOutcome("no_entry_in_sample")
