"""Independent offline reversal candidate over closed Bybit candles.

This first model uses a supplied higher-timeframe context and liquidity level.
It derives its own sweep, shift and FVG from candles rather than alert events.
"""

from dataclasses import dataclass
from typing import Iterable, Literal, Mapping


@dataclass(frozen=True)
class ReversalSetup:
    side: str
    liquidity: float
    swept_at: int
    pivot: float
    broken_at: int
    ready_at: int
    fvg_bottom: float
    fvg_top: float
    stop: float


def find_reversal(
    candles: Iterable[Mapping],
    *,
    side: Literal["UP", "DOWN"],
    liquidity: float,
    cutoff: int,
    period_ms: int,
) -> ReversalSetup | None:
    """Find the latest sweep and its first shift with a three-candle gap."""
    if period_ms <= 0:
        raise ValueError("period_ms must be positive")
    direction = {"UP": 1, "DOWN": -1}[side]
    bars = [bar for bar in candles if bar["t"] + period_ms <= cutoff]
    if any(b["t"] != a["t"] + period_ms for a, b in zip(bars, bars[1:])):
        raise ValueError("Closed candle data must be consecutive")

    pivot_key = "h" if side == "UP" else "l"
    extreme_key = "l" if side == "UP" else "h"
    pivot = None
    sweep = None
    pending = None
    setup = None

    for index in range(2, len(bars)):
        left, middle, bar = bars[index - 2:index + 1]
        closed = bar["t"] + period_ms
        if sweep and direction * (bar[extreme_key] - sweep[1]) < 0:
            sweep = pending = setup = None

        if (
            direction * (bar[extreme_key] - liquidity) < 0
            and direction * (bar["c"] - liquidity) > 0
            and pivot is not None
        ):
            sweep = (closed, bar[extreme_key], pivot)
            pending = setup = None

        if pending and index == pending[0] + 1:
            bottom, top = (
                (left["h"], bar["l"]) if side == "UP" else (bar["h"], left["l"])
            )
            if bottom < top:
                setup = ReversalSetup(
                    side, liquidity, sweep[0], sweep[2],
                    pending[1], closed, bottom, top, sweep[1],
                )
            pending = None

        if (
            sweep and closed > sweep[0] and setup is None and pending is None
            and direction * (middle["c"] - sweep[2]) <= 0
            and direction * (bar["c"] - sweep[2]) > 0
            and direction * (bar["c"] - bar["o"]) > 0
        ):
            pending = (index, closed)

        if (
            direction * (middle[pivot_key] - left[pivot_key]) > 0
            and direction * (middle[pivot_key] - bar[pivot_key]) > 0
        ):
            pivot = middle[pivot_key]

    return setup
