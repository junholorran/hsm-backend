"""Read-only setup evidence for the Kairos offline comparison."""

from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class SetupEvidence:
    direction: str
    origin_tf: str
    origin_kind: str
    origin_reaction: str
    break_level: float
    displacement: str
    causal_fvg: bool
    later_m5_close: int | None
    later_m15_close: int | None
    retest: str


def assess_setup(
    event: Mapping,
    history: Iterable[Mapping],
    *,
    cutoff_ts: int,
    delivered_ts: int | None = None,
    first_retest_ts: int | None = None,
) -> SetupEvidence:
    """Summarize scanner evidence without authorizing or blocking entries."""
    if event["confirmation_close_ts"] > cutoff_ts:
        raise ValueError("The setup event must be known by the replay cutoff")

    origin = event["origin"]
    if origin.get("accepted"):
        reaction = "acceptance_and_retest"
    elif origin.get("sweep"):
        reaction = "sweep_and_reclaim"
    else:
        reaction = "poi_touch"

    kind = event["tipo"]
    displacement = (
        "confirmed" if kind in {"UNIFIED_SHIFT", "UNIFIED_ZONE"} else "unverified"
    )
    causal_fvg = kind == "UNIFIED_ZONE" and event.get("fvg_displacement") is True
    related = tuple(
        item for item in history
        if item["sequence_id"] == event["sequence_id"]
        and item["direction"] == event["direction"]
        and item["tipo"] in {"UNIFIED_SHIFT", "UNIFIED_ZONE"}
        and item["break_ts"] <= item["confirmation_close_ts"] <= cutoff_ts
    )

    def next_close(tf: str, after: int) -> int | None:
        return min(
            (item["break_ts"] for item in related
             if item["tf"] == tf and item["break_ts"] > after),
            default=None,
        )

    m5 = next_close("M5", event["break_ts"]) if event["tf"] == "M1" else None
    m15 = next_close("M15", m5) if m5 is not None else None
    retest = "unverified"
    if (
        causal_fvg and delivered_ts is not None and first_retest_ts is not None
        and event["confirmation_close_ts"] <= min(delivered_ts, first_retest_ts)
        and max(delivered_ts, first_retest_ts) <= cutoff_ts
    ):
        if first_retest_ts < delivered_ts:
            retest = "before_delivery"
        elif first_retest_ts > delivered_ts:
            retest = "after_delivery"

    return SetupEvidence(
        direction=event["direction"],
        origin_tf=origin["tf"],
        origin_kind=origin["kind"],
        origin_reaction=reaction,
        break_level=event["break_level"],
        displacement=displacement,
        causal_fvg=causal_fvg,
        later_m5_close=m5,
        later_m15_close=m15,
        retest=retest,
    )
