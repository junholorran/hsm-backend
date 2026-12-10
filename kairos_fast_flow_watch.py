"""Early Ludo reversal notices on closed M1/M5 after a native HTF zone touch."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from kairos_fvg_force_shadow import _metrics
from kairos_htf_fvg_alerts import formation_close
from kairos_ludo_structure import structure_snapshot

MINUTE = 60_000
ORIGINS = ("W1", "D1", "H4", "H1")
FLOW = {"W1": 10_080 * MINUTE, "D1": 1440 * MINUTE,
        "H4": 240 * MINUTE, "H1": 60 * MINUTE}
ZONE_SIDES = {"FVG_bullish": "UP", "IFVG_bullish": "UP",
              "FVG_bearish": "DOWN", "IFVG_bearish": "DOWN"}
ACTIVE = {"ATIVA", "TOCADA", "PARCIAL", "IFVG"}
# At most one four-hour candle between the touch and the first reversal.
TOUCH_WINDOW = 240 * MINUTE
RETRY_WINDOW = 15 * MINUTE
HIGH_LEVELS = {"PMH", "PWH", "PDH", "EQH", "SWING_HIGH", "LUDO_SWING_HIGH"}
LOW_LEVELS = {"PML", "PWL", "PDL", "EQL", "SWING_LOW", "LUDO_SWING_LOW"}


def enabled():
    return os.environ.get("KAIROS_FAST_FLOW_WATCH", "").strip().lower() == "true"


def matching_origin(maps, m1, event, earlier, origin_tfs=ORIGINS):
    start = event["open_ts"]
    candidates = []
    for tf in origin_tfs:
        for zone in (maps.get(tf) or {}).get("zones", []):
            kind = zone.get("tipo")
            if ZONE_SIDES.get(kind) != event["side"] or zone.get("state") not in ACTIVE:
                continue
            if not (zone.get("ludo_fvg") or zone.get("lux_fvg") or zone.get("lux_ifvg")):
                continue
            if kind.startswith("IFVG"):
                flipped = zone.get("flip_ts")
                ready = flipped + FLOW[tf] if flipped is not None else None
            else:
                ready = formation_close(zone, tf)
            if ready is None or ready >= start:
                continue
            bottom, top = zone["bottom"], zone["top"]
            up = event["side"] == "UP"
            rows = [c for c in m1 if ready <= c["t"] < start]
            if any((c["l"] <= bottom if up else c["h"] >= top)
                   for c in rows if not kind.startswith("IFVG")):
                continue
            # The native map owns IFVG invalidation on the zone's timeframe.
            touches = [c for c in rows if c["h"] >= bottom and c["l"] <= top]
            if not touches:
                continue
            # Find the first bar of the latest continuous interaction.
            touch = touches[-1]
            for previous in reversed(touches[:-1]):
                if touch["t"] - previous["t"] != MINUTE:
                    break
                touch = previous
            if not start - TOUCH_WINDOW <= touch["t"]:
                continue
            if any(c["close_ts"] > touch["t"] and c["open_ts"] < start
                   and c["side"] == event["side"]
                   for c in earlier):
                continue
            candidates.append(dict(tf=tf, tipo=kind, bottom=bottom, top=top,
                                   touch_close_ts=touch["t"] + MINUTE))
    return max(candidates, key=lambda x: (x["touch_close_ts"], FLOW[x["tf"]]), default=None)


def reaction_liquidity(minute, levels, origin, event):
    """Find a first breach and reclaim on closed M1 bars of this reaction."""
    up = event["side"] == "UP"
    types = LOW_LEVELS if up else HIGH_LEVELS
    touch_open = origin["touch_close_ts"] - MINUTE
    rows = [c for c in minute if c["t"] + MINUTE <= event["close_ts"]]
    matches = []
    for level in levels:
        tf, kind = level.get("tf"), level.get("type")
        known, value = level.get("confirmed_ts"), level.get("level")
        if tf not in (*ORIGINS, "MN", "M15") or kind not in types or known is None or value is None:
            continue
        captured = level.get("captured_ts")
        capture_confirmed = level.get("capture_confirm_ts")
        if captured is not None and capture_confirmed is None:
            capture_confirmed = captured + FLOW.get(tf, 15 * MINUTE)
        if capture_confirmed is not None and capture_confirmed <= touch_open:
            continue
        for i, candle in enumerate(rows):
            extreme = candle["l" if up else "h"]
            if candle["t"] < known or not (extreme < value if up else extreme > value):
                continue
            if candle["t"] >= touch_open:
                # The break must end on the reclaimed side of the swept level.
                reclaimed = event["close"] > value if up else event["close"] < value
                reclaim = next((c for c in rows[i:] if (c["c"] > value if up else c["c"] < value)), None)
                if reclaimed and reclaim is not None:
                    matches.append(dict(tf=tf, tipo=kind, level=value, extreme=extreme,
                                        sweep_ts=candle["t"] + MINUTE,
                                        reclaim_ts=reclaim["t"] + MINUTE))
            break
    return max(matches, key=lambda x: (x["sweep_ts"], FLOW.get(x["tf"], 0)), default=None)


def build_events(maps, candles, cutoff, liquidity_levels=()):
    """Emit context/zone stages, using only data known at each break."""
    out = []
    minute = [c for c in candles.get("M1", []) if c["t"] + MINUTE <= cutoff]
    if not minute or minute[-1]["t"] + MINUTE != cutoff:
        return out
    if structure_snapshot(minute, MINUTE, cutoff)["status"] != "OK":
        return out
    for tf, duration in (("M1", MINUTE), ("M5", 5 * MINUTE)):
        rows = [c for c in candles.get(tf, []) if c["t"] + duration <= cutoff]
        if not rows or rows[-1]["t"] + duration != cutoff // duration * duration:
            continue
        events = structure_snapshot(rows, duration, cutoff)["events"]
        for index, event in enumerate(events):
            closed = event["close_ts"]
            if event["kind"] != "CHoCH" or closed < cutoff - RETRY_WINDOW:
                continue
            flow = {}
            for higher, period in FLOW.items():
                state = structure_snapshot(candles.get(higher, []), period, closed)["state"]
                flow[higher] = state["direction"] if state else None
            side = event["side"]
            if any(flow[higher] != side for higher in ("D1", "H4")) or flow["H1"] not in ("UP", "DOWN"):
                continue
            h1_conflict = flow["H1"] != side
            origin_tfs = ORIGINS[:-1] if h1_conflict else ORIGINS
            origin = matching_origin(maps, minute, event, events[:index], origin_tfs)
            if origin is None:
                continue
            liquidity = reaction_liquidity(minute, liquidity_levels, origin, event)
            displacement = _metrics(rows, event["index"], side, duration)["experimental_balanced"]
            key = f"FAST_FLOW|{tf}|{event['side']}|{closed}"
            report = dict(key=key, notice_kind="FAST_FLOW_FVG", tf=tf,
                          direction=event["side"], level=event["level"], close=event["close"],
                          confirmation_close_ts=closed, break_ts=closed, flow=flow, origin=origin,
                          h1_conflict=h1_conflict, liquidity=liquidity, displacement=displacement)
            out.append(report)
            for leg_break in events[index:]:
                # A subsequent BOS may supply the imbalance when the first
                # CHoCH left none, while structure is still in the same leg.
                if leg_break["side"] != event["side"]:
                    break
                i = leg_break["index"]
                if not 0 < i < len(rows) - 1:
                    break
                first, _, third = rows[i-1:i+2]
                if event["side"] == "UP":
                    bottom, top = first["h"], third["l"]
                else:
                    bottom, top = third["h"], first["l"]
                if bottom >= top:
                    continue
                ready = third["t"] + duration
                visited = any(c["t"] >= ready and c["h"] >= bottom and c["l"] <= top
                              for c in minute)
                protected = leg_break["opposite_level"]
                failed = any(c["t"] >= ready and
                             (c["l"] <= protected if event["side"] == "UP" else c["h"] >= protected)
                             for c in minute)
                if not visited and not failed:
                    out.append(dict(report, key=key+"|ZONE",
                                    confirmation_close_ts=ready,
                                    fvg_bottom=bottom, fvg_top=top,
                                    protection=protected, fvg_break_kind=leg_break["kind"],
                                    fvg_break_ts=leg_break["close_ts"]))
                break
    return sorted(out, key=lambda e: e["confirmation_close_ts"])


def format_watch(pair, event):
    clock = lambda t: datetime.fromtimestamp(t/1000, ZoneInfo("Europe/Lisbon")).strftime("%d/%m %H:%M")
    def price(value):
        return f"{value:.8f}".rstrip("0").rstrip(".").replace(".", ",")
    up = event["direction"] == "UP"
    origin = event["origin"]
    lines = [
        f"🔎 KAIROS | {'FVG PARA RETESTE' if 'fvg_bottom' in event else 'PRIMEIRA VIRADA'} {event['tf']}",
        f"{pair} · {'COMPRA' if up else 'VENDA'} EM OBSERVAÇÃO",
        f"Toque {origin['tf']} {origin['tipo'].split('_')[0]} "
        f"{price(origin['bottom'])}–{price(origin['top'])} · {clock(origin['touch_close_ts'])}",
        "Fluxo " + " | ".join(f"{tf} { {'UP':'↑','DOWN':'↓'}.get(side,'↔')}"
                             for tf, side in event["flow"].items()),
        f"CHoCH {event['tf']} além de {price(event['level'])}, "
        f"fechou {price(event['close'])} · {clock(event['break_ts'])}",
    ]
    if event.get("h1_conflict"):
        lines.append("H1 em sentido contrário · reação a observar.")
    liquidity = event.get("liquidity")
    if liquidity:
        lines.append(f"💧 Varredura {liquidity['tf']} {liquidity['tipo']} @ {price(liquidity['level'])} · "
                     f"pavio {price(liquidity['extreme'])} às {clock(liquidity['sweep_ts'])} · "
                     f"fechou de volta às {clock(liquidity['reclaim_ts'])}")
    else:
        lines.append("💧 Varredura nesta reação por confirmar.")
    displacement = {True: "confirmado", False: "abaixo do critério",
                    None: "histórico insuficiente"}[event.get("displacement")]
    lines.append(f"Deslocamento do CHoCH {event['tf']} · {displacement}")
    if "fvg_bottom" in event:
        lines.append(f"FVG do {event['fvg_break_kind']} das {clock(event['fvg_break_ts'])}: "
                     f"{price(event['fvg_bottom'])}–{price(event['fvg_top'])} · "
                     f"proteção de referência {price(event['protection'])} · aguardar reteste")
    else:
        lines.append("Aguardar FVG da quebra e reteste.")
    return "\n".join(lines + ["CONTEXTO · SEM ORDEM · DEMO / MANUAL"])

