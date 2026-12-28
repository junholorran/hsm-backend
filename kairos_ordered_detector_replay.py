"""Order the existing Kairos detector evidence for an offline comparison."""

from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class OrderedSetup:
    sequence_id: str
    direction: str
    origin_tf: str
    m1_closed_at: int
    m5_closed_at: int | None
    m15_closed_at: int | None
    stage: str


def order_existing_events(
    events: Iterable[Mapping],
    *,
    cutoff: int,
    bias: str | None,
) -> list[OrderedSetup]:
    """Reuse detector events. The caller supplies existing higher-TF bias.

    H1 needs M5 confirmation. H4 and higher also need M15. A structural
    observation is early notice. Only a displacement-backed zone advances
    the confirmation chain, and a zone is still awaiting a retest.
    """
    next_frames = {"M1": "M5", "M5": "M15"}
    zones = sorted(
        (
            event for event in events
            if event["tipo"] == "UNIFIED_ZONE"
            and event.get("fvg_displacement") is True
            and event["origin"]["ts"] < event["break_ts"]
            <= event["confirmation_close_ts"] <= cutoff
            < event["origin"].get("expires_ts", cutoff + 1)
        ),
        key=lambda event: (event["break_ts"], event["confirmation_close_ts"]),
    )
    by_sequence = {}
    for event in zones:
        key = (event["origin"]["id"], event["sequence_id"], event["direction"])
        by_sequence.setdefault(key, []).append(event)

    result = []
    for (_, sequence, direction), history in by_sequence.items():
        first = next((event for event in history if event["tf"] == "M1"), None)
        if first is None:
            continue
        origin_tf = first["origin"]["tf"]
        required = "M5" if origin_tf == "H1" else "M15"
        confirmed = {"M1": first["break_ts"]}
        prior = first
        for frame, successor in next_frames.items():
            if prior["tf"] != frame:
                break
            follow = next(
                (event for event in history
                 if event["tf"] == successor and event["break_ts"] > prior["break_ts"]),
                None,
            )
            if follow is None:
                break
            confirmed[successor] = follow["break_ts"]
            prior = follow
            if successor == required:
                break

        if bias is None:
            stage = "BIAS_UNVERIFIED"
        elif direction != bias:
            stage = "COUNTER_BIAS_OBSERVATION"
        elif required not in confirmed:
            stage = f"AWAITING_{next_frames[prior['tf']]}"
        else:
            stage = "AWAITING_RETEST"
        result.append(OrderedSetup(
            sequence, direction, origin_tf, confirmed["M1"],
            confirmed.get("M5"), confirmed.get("M15"), stage,
        ))
    return result


def compare_detector_snapshot(
    maps: Mapping,
    candles: Mapping,
    cutoff: int,
    *,
    bias: str | None,
    liquidity_levels: Iterable[Mapping] = (),
    previous_events: Iterable[Mapping] = (),
) -> tuple[list[Mapping], list[OrderedSetup]]:
    """Compare native scanner output with the ordered candidate at one cutoff.

    The caller passes prior detector events from the same pair to preserve
    confirmations that have already left the scanner's delivery window.
    """
    from kairos_unified_flow import build_events

    current = build_events(maps, candles, cutoff, liquidity_levels)
    history = {
        event["key"]: event
        for event in (*previous_events, *current)
        if event["confirmation_close_ts"] <= cutoff
    }
    candidate = order_existing_events(history.values(), cutoff=cutoff, bias=bias)
    return current, candidate
