"""Early Ludo reversal notices on closed M1/M5 after a native HTF zone touch."""
import os
from bisect import bisect_left
from datetime import datetime
from zoneinfo import ZoneInfo

from kairos_fvg_force_shadow import _metrics
from kairos_htf_fvg_alerts import formation_close
from kairos_ludo_structure import structure_snapshot
from kairos_reaction_episode import ENTRY_TOUCH_TFS as ORIGINS

MINUTE = 60_000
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
BREAK_PERIODS = {"M1": MINUTE, "M5": 5 * MINUTE, "M15": 15 * MINUTE}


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


def live_rejections(maps, candles, minute, levels, cutoff):
    """Track first breaches and closing reclaims of levels known before the breach."""
    starts = [c["t"] for c in minute]
    since = cutoff - TOUCH_WINDOW - RETRY_WINDOW
    references = list(levels)
    for hour in candles.get("H1", []):
        known = hour["t"] + FLOW["H1"]
        if known + FLOW["H1"] <= since or known >= cutoff:
            continue
        references.extend(
            dict(tf="H1", type=kind, level=hour[field], confirmed_ts=known,
                 expires_ts=known + FLOW["H1"])
            for kind, field in (("H1_HIGH", "h"), ("H1_LOW", "l"))
        )
    episodes = {}
    for ref in references:
        tf, kind = ref.get("tf"), ref.get("type")
        known, level = ref.get("confirmed_ts"), ref.get("level")
        if tf not in (*ORIGINS, "MN", "M15") or known is None or level is None:
            continue
        if kind in HIGH_LEVELS or kind == "H1_HIGH":
            side = "DOWN"
        elif kind in LOW_LEVELS or kind == "H1_LOW":
            side = "UP"
        else:
            continue
        is_sale = side == "DOWN"
        expiry = ref.get("expires_ts", cutoff)
        captured = ref.get("captured_ts")
        if captured is not None:
            capture_tf = ref.get("captured_tf") or tf
            capture_end = ref.get("capture_confirm_ts") or captured + FLOW.get(capture_tf, 15 * MINUTE)
            if capture_end <= starts[0]:
                continue
        if known < starts[0] and (minute[0]["o"] > level if is_sale else minute[0]["o"] < level):
            continue
        breach, extreme = None, None
        for i in range(bisect_left(starts, known), len(minute)):
            bar = minute[i]
            if bar["t"] >= expiry:
                break
            edge = bar["h"] if is_sale else bar["l"]
            beyond = edge > level if is_sale else edge < level
            if beyond:
                if breach is None:
                    breach = bar["t"] + MINUTE
                if extreme is None or (edge > extreme if is_sale else edge < extreme):
                    extreme = edge
            reclaimed = bar["c"] < level if is_sale else bar["c"] > level
            if breach is None or not reclaimed:
                continue
            confirmed = bar["t"] + MINUTE
            if confirmed >= since and confirmed - breach <= TOUCH_WINDOW:
                liquidity = dict(tf=tf, tipo=kind, level=level, extreme=extreme,
                                 sweep_ts=breach,
                                 reclaim_ts=confirmed, reclaim_close=bar["c"])
                episodes.setdefault((side, confirmed), []).append(liquidity)
            break
    for (side, confirmed), references in sorted(episodes.items(), key=lambda item: item[0][1]):
        origin = matching_origin(maps, minute, dict(side=side, open_ts=confirmed), [])
        eligible = [ref for ref in references if origin or (
            ref["tf"] != "M15" and ref["tipo"] not in ("H1_HIGH", "H1_LOW"))]
        if eligible:
            liquidity = max(eligible, key=lambda r: (r["tf"] == "MN", FLOW.get(r["tf"], 0),
                            r["tipo"] in ("EQH", "EQL"), abs(r["extreme"] - r["level"])))
            yield dict(direction=side, origin=origin, liquidity=liquidity,
                       episode_id=f"{side}|{confirmed}", confirmation_close_ts=confirmed)


def break_fvg(rows, leg_break, minute, duration):
    i = leg_break["index"]
    if not 0 < i < len(rows) - 1:
        return None
    first, _, third = rows[i-1:i+2]
    up = leg_break["side"] == "UP"
    bottom, top = (first["h"], third["l"]) if up else (third["h"], first["l"])
    if bottom >= top:
        return None
    ready = third["t"] + duration
    protected = leg_break.get("opposite_level")
    if protected is None or (protected >= bottom if up else protected <= top):
        return None
    for bar in minute:
        if bar["t"] < ready:
            continue
        if bar["h"] >= bottom and bar["l"] <= top:
            return None
        if (bar["l"] <= protected if up else bar["h"] >= protected):
            return None
    return dict(confirmation_close_ts=ready, fvg_bottom=bottom, fvg_top=top,
                protection=protected, fvg_break_kind=leg_break["kind"],
                fvg_break_ts=leg_break["close_ts"], fvg_break_level=leg_break["level"],
                fvg_break_close=leg_break["close"], fvg_displacement=_metrics(
                    rows, i, leg_break["side"], duration)["experimental_balanced"])


def liquidity_notices(maps, candles, minute, levels, structures, cutoff):
    """Observe one sequence per rejection and follow its first shift and strong BOS."""
    timeline = [(e["confirmation_close_ts"], 0, e, None)
                for e in live_rejections(maps, candles, minute, levels, cutoff)]
    for tf, (rows, events) in structures.items():
        timeline.extend((e["close_ts"], BREAK_PERIODS[tf], e, tf) for e in events
                        if e["close_ts"] >= cutoff - TOUCH_WINDOW - RETRY_WINDOW)
    active = {}
    notices = []
    for ts, period, event, tf in sorted(timeline, key=lambda item: item[:2]):
        if tf is None:
            side = event["direction"]
            episode = dict(event, notice_kind="FAST_FLOW_FVG",
                           key=f"FAST_REJECTION|{event['episode_id']}", tf="M1", stage="REJECTION")
            active[side] = (episode, {})
            notices.append(episode)
            continue
        side = event["side"]
        opposite = "UP" if side == "DOWN" else "DOWN"
        # A reversal on the same timeframe ends its previous leg.
        if event["kind"] == "CHoCH" and opposite in active:
            opposite_stages = active[opposite][1]
            if tf in opposite_stages:
                opposite_stages[tf] = ("ENDED", ts)
        if side not in active:
            continue
        episode, stages = active[side]
        age = ts - episode["confirmation_close_ts"]
        level = episode["liquidity"]["level"]
        reclaimed = event["close"] < level if side == "DOWN" else event["close"] > level
        if not 0 <= age <= TOUCH_WINDOW or not reclaimed:
            continue
        rows, _ = structures[tf]
        if event["kind"] == "CHoCH" and tf not in stages:
            stage = "CONFIRMATION" if stages else "SHIFT"
            stages[tf] = ("SHIFT", ts)
        elif event["kind"] == "BOS":
            tf_stage, _ = stages.get(tf, (None, None))
            m1_stage, m1_shift_ts = stages.get("M1", (None, None))
            if tf_stage == "SHIFT":
                stage = "CONTINUATION"
            elif (tf == "M5" and tf_stage is None
                  and m1_stage in ("SHIFT", "CONTINUATION") and m1_shift_ts < ts):
                stage = "CONFIRMATION"
            else:
                continue
        else:
            continue
        displacement = _metrics(rows, event["index"], side, period)["experimental_balanced"]
        if event["kind"] == "BOS":
            if displacement is not True:
                continue
            _, shift_ts = stages.get(tf, (None, ts))
            stages[tf] = ("CONTINUATION", shift_ts)
        report = dict(episode, stage=stage, tf=tf, key=f"{episode['key']}|{stage}|{tf}",
                      break_kind=event["kind"], level=event["level"], close=event["close"],
                      confirmation_close_ts=ts, break_ts=ts, displacement=displacement)
        notices.append(report)
        if displacement is True and (zone := break_fvg(rows, event, minute, period)):
            notices.append(dict(report, **zone, key=report["key"] + "|ZONE"))
    return [e for e in notices if e["confirmation_close_ts"] >= cutoff - RETRY_WINDOW]


def build_events(maps, candles, cutoff, liquidity_levels=()):
    """Emit context/zone stages, using only data known at each break."""
    out = []
    minute = [c for c in candles.get("M1", []) if c["t"] + MINUTE <= cutoff]
    if not minute or minute[-1]["t"] + MINUTE != cutoff:
        return out
    minute_structure = structure_snapshot(minute, MINUTE, cutoff)
    if minute_structure["status"] != "OK":
        return out
    structures = {}
    for tf, duration in BREAK_PERIODS.items():
        rows = [c for c in candles.get(tf, []) if c["t"] + duration <= cutoff]
        if not rows or rows[-1]["t"] + duration != cutoff // duration * duration:
            continue
        structure = minute_structure if tf == "M1" else structure_snapshot(rows, duration, cutoff)
        events = structure["events"]
        structures[tf] = rows, events
    episodes = liquidity_notices(maps, candles, minute, liquidity_levels, structures, cutoff)
    flow_by_close = {}

    def flow_at(closed):
        if closed not in flow_by_close:
            flow = {}
            for higher, period in FLOW.items():
                state = structure_snapshot(candles.get(higher, []), period, closed)["state"]
                flow[higher] = state["direction"] if state else None
            flow_by_close[closed] = flow
        return flow_by_close[closed]

    for episode in episodes:
        episode["flow"] = flow_at(episode.get("break_ts", episode["confirmation_close_ts"]))
        episode["tipo"] = "FAST_RETEST" if "fvg_bottom" in episode else "FAST_" + episode["stage"]
    out.extend(episodes)
    episode_breaks = {(e["tf"], e.get("break_ts")) for e in episodes if "fvg_bottom" not in e}
    episode_zones = {(e["tf"], e["fvg_break_ts"]) for e in episodes if "fvg_bottom" in e}
    for tf, (rows, events) in structures.items():
        if tf == "M15":
            continue
        duration = BREAK_PERIODS[tf]
        for index, event in enumerate(events):
            closed = event["close_ts"]
            if event["kind"] != "CHoCH" or closed < cutoff - RETRY_WINDOW:
                continue
            flow = flow_at(closed)
            side = event["side"]
            h1_conflict = flow["H1"] == ("UP" if side == "DOWN" else "DOWN")
            origin = matching_origin(maps, minute, event, events[:index])
            if origin is None:
                continue
            liquidity = reaction_liquidity(minute, liquidity_levels, origin, event)
            displacement = _metrics(rows, event["index"], side, duration)["experimental_balanced"]
            key = f"FAST_FLOW|{tf}|{event['side']}|{closed}"
            report = dict(key=key, notice_kind="FAST_FLOW_FVG", tf=tf,
                          direction=event["side"], level=event["level"], close=event["close"],
                          confirmation_close_ts=closed, break_ts=closed, flow=flow, origin=origin,
                          h1_conflict=h1_conflict, liquidity=liquidity, displacement=displacement)
            if (tf, closed) not in episode_breaks:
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
                zone = break_fvg(rows, leg_break, minute, duration)
                leg_key = tf, leg_break["close_ts"]
                if zone and leg_key not in episode_zones and leg_key not in episode_breaks:
                    out.append(dict(report, **zone, key=key + "|ZONE"))
                break
    return sorted(out, key=lambda e: e["confirmation_close_ts"])


def scalp_plan_requirements(event):
    liquidity = event.get("liquidity") or {}
    missing = []
    origin = event.get("origin") or {}
    structural_sweep = (liquidity.get("tf") in (*ORIGINS, "MN")
                        and liquidity.get("tipo") in HIGH_LEVELS | LOW_LEVELS)
    htf_touch = (origin.get("tf") in ORIGINS and origin.get("touch_close_ts") is not None
                and origin["touch_close_ts"] <= event.get("break_ts", -1)
                and ZONE_SIDES.get(origin.get("tipo")) == event["direction"])
    if not (structural_sweep or htf_touch):
        missing.append("varredura e rejeição de liquidez estrutural H1 ou superior, ou toque em FVG/IFVG H1, H4, D1 ou W1")
    if "fvg_bottom" not in event:
        missing.append("FVG causal fresco com stop estrutural")
    elif event.get("fvg_displacement") is not True:
        missing.append("deslocamento na quebra que formou o FVG")
    return missing


def format_watch(pair, event):
    clock = lambda t: datetime.fromtimestamp(t/1000, ZoneInfo("Europe/Lisbon")).strftime("%d/%m %H:%M")
    def price(value):
        return f"{value:.8f}".rstrip("0").rstrip(".").replace(".", ",")
    up = event["direction"] == "UP"
    origin = event["origin"]
    stage = event.get("stage")
    title = {"REJECTION": "VARREDURA COM REJEIÇÃO", "CONFIRMATION": "CONFIRMAÇÃO DA VIRADA",
             "CONTINUATION": "CONTINUAÇÃO COM DESLOCAMENTO"}.get(stage, "PRIMEIRA VIRADA")
    if "fvg_bottom" in event:
        title = "FVG PARA RETESTE"
    missing = scalp_plan_requirements(event) if event["tf"] in ("M1", "M5") else None
    plan = missing == []
    lines = [
        f"🎯 KAIROS | PLANO SCALP {event['tf']}" if plan else f"🔎 KAIROS | {title} {event['tf']}",
        f"{pair} · {'COMPRA' if up else 'VENDA'}" + ("" if plan else " EM OBSERVAÇÃO"),
    ]
    if origin:
        lines.append(f"Toque {origin['tf']} {origin['tipo'].split('_')[0]} "
                     f"{price(origin['bottom'])}–{price(origin['top'])} · {clock(origin['touch_close_ts'])}")
    if event.get("flow"):
        lines.append("Fluxo " + " | ".join(f"{tf} { {'UP':'↑','DOWN':'↓'}.get(side,'↔')}"
                                         for tf, side in event["flow"].items()))
    if (event.get("flow") or {}).get("H1") == ("DOWN" if up else "UP"):
        lines.append("Contexto: estrutura H1 em sentido contrário.")
    liquidity = event.get("liquidity")
    if liquidity:
        kind = {"H1_HIGH": "máxima da hora anterior", "H1_LOW": "mínima da hora anterior"}.get(
            liquidity["tipo"], f"{liquidity['tf']} {liquidity['tipo']}")
        closing = liquidity.get("reclaim_close")
        close_detail = f" em {price(closing)}" if closing is not None else ""
        lines.append(f"💧 Varredura {kind} @ {price(liquidity['level'])} · "
                     f"extremo {price(liquidity['extreme'])} · "
                     f"fechou de volta{close_detail} às {clock(liquidity['reclaim_ts'])}")
    else:
        lines.append("💧 Varredura nesta reação por confirmar.")
    if stage == "REJECTION":
        lines.append("Aguardar a primeira quebra de estrutura.")
    else:
        break_kind = event.get("break_kind", "CHoCH")
        lines.append(f"{break_kind} {event['tf']} além de {price(event['level'])}, "
                     f"fechou {price(event['close'])} · {clock(event['break_ts'])}")
        displacement = {True: "confirmado", False: "abaixo do critério",
                        None: "histórico insuficiente"}[event.get("displacement")]
        lines.append(f"Deslocamento do {break_kind} {event['tf']} · {displacement}")
    if "fvg_bottom" in event:
        lines.append(f"FVG do {event['fvg_break_kind']} além de {price(event['fvg_break_level'])}, "
                     f"fechou {price(event['fvg_break_close'])} às {clock(event['fvg_break_ts'])}: "
                     f"{price(event['fvg_bottom'])}–{price(event['fvg_top'])} · "
                     f"proteção de referência {price(event['protection'])} · aguardar reteste")
    elif stage and stage != "REJECTION" and event.get("displacement") is not True:
        lines.append("Aguardar deslocamento.")
    elif stage != "REJECTION":
        lines.append("Aguardar FVG da quebra e reteste.")
    if plan:
        entry = event["fvg_top"] if up else event["fvg_bottom"]
        stop = event["protection"]
        target = entry + (entry - stop)
        lines.append(f"Entrada limite de referência {price(entry)} · stop estrutural {price(stop)} · alvo 1R {price(target)}")
        return "\n".join(lines + ["PLANO DISPONÍVEL · AGUARDAR RETESTE · DEMO / MANUAL"])
    if missing:
        lines.append("Falta para plano scalp: " + " / ".join(missing) + ".")
    return "\n".join(lines + ["CONTEXTO · SEM ORDEM · DEMO / MANUAL"])


def confirmed_first_break_setup(event):
    """Recognize the complete reversal sequence on an already ready scalp."""
    if (event.get("fvg_break_kind") != "CHoCH"
            or event.get("stage") not in (None, "SHIFT", "CONFIRMATION")
            or event.get("tf") not in ("M1", "M5")
            or scalp_plan_requirements(event)):
        return False

    origin = event.get("origin") or {}
    sweep = event.get("liquidity") or {}
    side = event.get("direction")
    sweep_types = (LOW_LEVELS | {"H1_LOW"}) if side == "UP" else (HIGH_LEVELS | {"H1_HIGH"})
    if (origin.get("tf") not in ORIGINS or ZONE_SIDES.get(origin.get("tipo")) != side
            or sweep.get("tf") not in (*ORIGINS, "MN") or sweep.get("tipo") not in sweep_types):
        return False

    touch = origin.get("touch_close_ts")
    breached = sweep.get("sweep_ts")
    reclaimed = sweep.get("reclaim_ts")
    broken = event.get("fvg_break_ts")
    ready = event.get("confirmation_close_ts")
    if any(ts is None for ts in (touch, breached, reclaimed, broken, ready)):
        return False
    return touch <= breached <= reclaimed < broken < ready
