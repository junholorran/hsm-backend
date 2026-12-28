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


@dataclass(frozen=True)
class ReplayComparison:
    current: ReplayOutcome
    candidate: ReplayOutcome
    gross_r_delta: float | None
    stop_avoided: bool
    target_lost: bool


def compare_pause(
    trades: Iterable[tuple[int, float]],
    *,
    delivered_ts: int,
    side: Literal["UP", "DOWN"],
    entry: float,
    stop: float,
    target: float,
    pause_ts: int | None,
) -> ReplayComparison:
    """Compare both rules on identical price data and an explicit pause."""
    prices = tuple(trades)
    if any(b[0] < a[0] for a, b in zip(prices, prices[1:])):
        raise ValueError("Trade timestamps must be ordered")
    plan = dict(delivered_ts=delivered_ts, side=side, entry=entry, stop=stop, target=target)
    current = replay_outcome(prices, **plan)
    candidate = replay_outcome(prices, **plan, pause_ts=pause_ts)
    candidate_r = 0.0 if candidate.state == "paused" else candidate.gross_r
    delta = (
        candidate_r - current.gross_r
        if current.gross_r is not None and candidate_r is not None else None
    )
    return ReplayComparison(
        current=current,
        candidate=candidate,
        gross_r_delta=delta,
        stop_avoided=current.state == "stop" and candidate.state == "paused",
        target_lost=current.state == "target" and candidate.state == "paused",
    )
