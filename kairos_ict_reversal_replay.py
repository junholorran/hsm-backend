"""Offline ICT 2022 replay for a mapped higher-timeframe FVG episode."""

from kairos_fvg_force_shadow import _metrics
from kairos_ludo_structure import structure_snapshot

DURATIONS = {"M1": 60_000, "M5": 300_000, "M15": 900_000}


def _overlaps(candle, bottom, top):
    return candle["l"] <= top and candle["h"] >= bottom


def _first_candidate(candles, tf, duration, cutoff, zone, level, direction):
    rows = [c for c in candles if c["t"] + duration <= cutoff]
    structure = structure_snapshot(rows, duration, cutoff)
    if structure["status"] != "OK":
        return None

    bullish = direction == "LONG"
    side = "UP" if bullish else "DOWN"
    capture = None
    touched = False
    events = {e["index"]: e for e in structure["events"] if e["side"] == side}
    # The caller supplies the timestamp at which both HTF references were known.
    known = max(zone["known_ts"], level["known_ts"])
    for index, bar in enumerate(rows):
        if bar["t"] < known:
            continue
        close_ts = bar["t"] + duration
        invalidated = zone.get("invalidated_ts")
        if invalidated is not None and close_ts >= invalidated:
            return None
        touched = touched or _overlaps(bar, zone["bottom"], zone["top"])
        extreme = bar["l"] if bullish else bar["h"]
        raid = extreme < level["price"] if bullish else extreme > level["price"]
        reclaim = bar["c"] > level["price"] if bullish else bar["c"] < level["price"]
        if touched and raid:
            capture = (bar, extreme)
        if not capture or index < 2:
            continue

        # A is the candle before the break, B breaks, C confirms the FVG.
        first, breaking = rows[index - 2:index]
        event = events.get(index - 1)
        sweep, protection = capture
        beyond_protection = extreme < protection if bullish else extreme > protection
        if not event or not reclaim or beyond_protection or first["t"] < sweep["t"]:
            continue
        if event["open_ts"] < sweep["t"] + duration:
            continue
        if event["level_known_ts"] > breaking["t"]:
            continue
        reclaimed_on_break = (breaking["c"] > level["price"] if bullish
                              else breaking["c"] < level["price"])
        if not reclaimed_on_break or not _metrics(rows, index - 1, side, duration)["experimental_balanced"]:
            continue
        bottom, top = ((first["h"], bar["l"]) if bullish else (bar["h"], first["l"]))
        if bottom >= top:
            continue

        result = dict(tf=tf, direction=direction, break_ts=event["close_ts"],
                      break_level=event["level"], capture_ts=sweep["t"] + duration,
                      ready_ts=close_ts, fvg_bottom=bottom, fvg_top=top,
                      protection=protection, status="AWAITING_RETEST")
        for later in rows[index + 1:]:
            confirmed = later["t"] + duration
            failed = later["l"] <= protection if bullish else later["h"] >= protection
            if failed or (invalidated is not None and confirmed >= invalidated):
                return dict(result, status="INVALIDATED", invalidated_ts=confirmed)
            if _overlaps(later, bottom, top):
                return dict(result, status="RETEST_OBSERVED", retest_ts=confirmed)
        return result
    return None


def replay_episode(candles_by_tf, cutoff, *, zone, liquidity, direction):
    """Report each timeframe and the earliest confirmed FVG, without placing orders.

    Call with a bounded episode, the mapped directional H1/H4 FVG, and the
    corresponding liquidity level with its original availability timestamp.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    if zone["tf"] not in ("H1", "H4") or zone["bottom"] >= zone["top"]:
        raise ValueError("expected an ordered H1/H4 zone")
    if liquidity["side"] != {"LONG": "LOW", "SHORT": "HIGH"}[direction]:
        raise ValueError("liquidity side must match the reversal direction")
    candidates = {}
    for tf, duration in DURATIONS.items():
        candidate = _first_candidate(
            candles_by_tf.get(tf, []), tf, duration, cutoff, zone, liquidity, direction
        )
        if candidate is not None:
            candidates[tf] = candidate
    first = min(candidates.values(),
                key=lambda c: (c["ready_ts"], -DURATIONS[c["tf"]]), default=None)
    m15 = candidates.get("M15")
    return dict(first=first, candidates=candidates,
                retested_before_m15=bool(first and m15 and first.get("retest_ts")
                                         and first["retest_ts"] < m15["ready_ts"]))
