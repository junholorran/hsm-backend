"""Render a compact Telegram card from an existing, confirmed scalp event."""
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

LISBON = ZoneInfo("Europe/Lisbon")


def price(value):
    return f"{value:.8f}".rstrip("0").rstrip(".").replace(".", ",")


def clock(timestamp):
    return datetime.fromtimestamp(timestamp / 1000, LISBON).strftime("%H:%M")


def caption(pair, event):
    up = event["direction"] == "UP"
    entry = event["fvg_top"] if up else event["fvg_bottom"]
    stop = event["protection"]
    continuation = event["fvg_break_kind"] == "BOS"
    from kairos_fast_flow_watch import confirmed_first_break_setup
    first_break = confirmed_first_break_setup(event)
    title = "CONTINUAÇÃO" if continuation else "PRIMEIRA QUEBRA" if first_break else "SCALP"
    origin = event.get("origin") or {}
    sweep = event.get("liquidity") or {}
    lines = [
        f"🎯 {pair} · {'COMPRA' if up else 'VENDA'} · {title} {event['tf']}",
        f"Aguardar reteste · Plano disponível às {clock(event['confirmation_close_ts'])} Portugal",
        "",
        f"Entrada {price(entry)}  |  Stop {price(stop)}  |  Alvo 1R {price(2 * entry - stop)}",
        f"{event['fvg_break_kind']} às {clock(event['fvg_break_ts'])} · nível {price(event['fvg_break_level'])}",
    ]
    if origin:
        lines.append(f"Origem · {origin['tipo'].split('_')[0]} {origin['tf']} "
                     f"{price(origin['bottom'])}–{price(origin['top'])} às {clock(origin['touch_close_ts'])}")
    if sweep:
        lines.append(f"Varredura · {price(sweep['level'])} às {clock(sweep['reclaim_ts'])}")
    if (event.get("flow") or {}).get("H1") == ("DOWN" if up else "UP"):
        lines.append("Contexto · H1 contrário")
    return "\n".join(lines)


def render(pair, event, candles):
    """Use only the closed candles available when the plan became ready."""
    ready = event["confirmation_close_ts"]
    duration = {"M1": 60_000, "M5": 300_000, "M15": 900_000}[event["tf"]]
    bars = [bar for bar in candles if bar["t"] + duration <= ready][-42:]
    if not bars or bars[-1]["t"] + duration != ready // duration * duration:
        return None
    buying = event["direction"] == "UP"
    bottom, top = event["fvg_bottom"], event["fvg_top"]
    entry, stop = top if buying else bottom, event["protection"]
    reference_only = event["tf"] == "M15"
    target = None if reference_only else 2 * entry - stop
    origin = event.get("origin") or {}
    levels = [value for value in (entry, stop, target, bottom, top, event.get("fvg_break_level")) if value is not None]
    if origin:
        levels.extend([origin["bottom"], origin["top"]])
    lo = min(*levels, *(bar["l"] for bar in bars))
    hi = max(*levels, *(bar["h"] for bar in bars))
    padding = (hi - lo) * .10
    lo, hi = lo - padding, hi + padding

    image = Image.new("RGB", (1100, 750), "#0b1321")
    draw = ImageDraw.Draw(image)

    def label(x, y, value, size=22, color="#eaf1fa"):
        draw.text((x, y), value, font=ImageFont.load_default(size=size), fill=color)

    def y(value):
        return round(590 - (value - lo) / (hi - lo) * 405)

    def band(x1, x2, a, b, color):
        draw.rectangle((x1, min(y(a), y(b)), x2, max(y(a), y(b))), fill=color)

    label(45, 28, "KAIROS  /  " + event["tf"], color="#9bb8ff")
    label(45, 65, f"{pair} · {'COMPRA' if buying else 'VENDA'}", 45)
    label(45, 130, f"Aguardar reteste · {clock(ready)} Portugal", 25, "#fac787")
    draw.rectangle((45, 185, 1055, 590), fill="#101c2d", outline="#2c3c52")
    if origin:
        band(46, 740, origin["bottom"], origin["top"], "#303d50")
        label(58, max(188, y(origin["top"]) - 22),
              f"{origin['tipo'].split('_')[0]} {origin['tf']}", 18)
    if not reference_only:
        band(740, 1054, entry, stop, "#382938")
        band(740, 1054, entry, target, "#183d40")
    band(740, 1054, bottom, top, "#33415d")
    spacing = 674 / len(bars)
    for index, bar in enumerate(bars):
        x = round(54 + (index + .5) * spacing)
        opening, closing = y(bar["o"]), y(bar["c"])
        color = "#62dfbf" if bar["c"] >= bar["o"] else "#ff8594"
        draw.line((x, y(bar["h"]), x, y(bar["l"])), fill=color, width=2)
        half = max(2, round(spacing * .27))
        draw.rectangle((x-half, min(opening, closing), x+half, max(opening, closing)), fill=color)
    sweep = event.get("liquidity") or {}
    markers = [(event["fvg_break_level"], event["fvg_break_kind"], "#9bb8ff")]
    if "level" in sweep:
        markers.append((sweep["level"], "Varredura", "#fac787"))
    for value, name, color in markers:
        if lo < value < hi:
            for x in range(50, 735, 13):
                draw.line((x, y(value), x+6, y(value)), fill=color)
            label(56, max(188, y(value)-22), f"{name}  {price(value)}", 17, color)
    if reference_only:
        price_labels = [(stop, "Proteção ref.", "#ff8594")]
        label(760, (y(bottom) + y(top)) // 2, "Zona de entrada", 20)
    else:
        price_labels = [(entry, "Entrada", "#eaf1fa"), (stop, "Stop", "#ff8594"), (target, "Alvo 1R", "#62dfbf")]
    for value, name, color in price_labels:
        if value is None:
            continue
        draw.line((740, y(value), 1054, y(value)), fill=color, width=2)
        label(760, y(value) - 23, f"{name}  {price(value)}", 20, color)
    label(45, 610, clock(bars[0]["t"]), color="#9cb0c8")
    label(698, 610, clock(ready), color="#9cb0c8")
    label(45, 670, f"{event['fvg_break_kind']}  {price(event['fvg_break_level'])} · {clock(event['fvg_break_ts'])}", 22)
    label(620, 670, f"FVG {event['tf']}  {price(bottom)}–{price(top)}", 22)
    png = BytesIO()
    image.save(png, "PNG")
    return png.getvalue()


def m15_page(events, candles, fallback):
    """Freeze a card only for a new plan already authorized by the M15 stream."""
    plan = next((event for event in events if event["stage"] == "M15_ARMADO"), None)
    if not plan or not candles:
        return None
    details = plan.get("plan_details") or {}
    zone = plan.get("parent_zone") or details.get("parent_zone") or plan.get("zone") or {}
    br = details.get("m15_break") or {}
    if any(zone.get(k) is None for k in ("bottom", "top")) or br.get("level") is None:
        return None
    from kairos_notice_brief import plan_ref

    ready = max(event["observed_ts"] for event in events)
    direction = plan.get("direction")
    if direction not in ("LONG", "SHORT"):
        return None
    stop = plan.get("invalidation", details.get("invalidation"))
    break_ts = plan.get("break_ts") or br.get("close_ts")
    if not break_ts or break_ts > ready:
        return None
    card = dict(tf="M15", direction="UP" if direction == "LONG" else "DOWN",
                confirmation_close_ts=ready, fvg_break_ts=break_ts,
                fvg_break_kind=br.get("kind") or "Quebra", fvg_break_level=br["level"],
                fvg_bottom=zone["bottom"], fvg_top=zone["top"], protection=stop)
    title = "COMPRA" if direction == "LONG" else "VENDA"
    lines = [
        f"🎯 {plan['pair']} · {title} M15",
        f"Aguardar reteste · Plano {plan_ref(plan)} · {clock(ready)} Portugal",
        "",
        f"Zona de entrada {price(zone['bottom'])}–{price(zone['top'])}",
        f"{card['fvg_break_kind']} às {clock(break_ts)} · nível {price(br['level'])}",
    ]
    if stop is not None:
        lines.append(f"Proteção de referência {price(stop)}")
    if (first := plan.get("first_intention")):
        lines.append(f"Primeira intenção {first['tf']} · {clock(first['close_ts'])} · {price(first['level'])}")
    if plan.get("h1_context") in ("UP", "DOWN") and plan["h1_context"] != card["direction"]:
        lines.append("Contexto · H1 contrário")
    origins = set()
    for event in events:
        capture = event.get("capture") or {}
        location = capture.get("htf_location") or {}
        if location.get("bottom") is not None and location.get("top") is not None:
            origins.add(f"{(location.get('tipo') or 'FVG').split('_')[0]} {location.get('tf')} "
                        f"{price(location['bottom'])}–{price(location['top'])}")
        elif capture.get("nivel") is not None:
            origins.add(f"Liquidez {capture.get('liquidity_tf')} · {price(capture['nivel'])}")
    if len(origins) == 1:
        lines.append("Origem · " + next(iter(origins)))
    elif origins:
        lines.append(f"Contexto · {len(origins)} zonas ou níveis associados ao plano")
    for low, high in sorted({(event["zone"]["bottom"], event["zone"]["top"])
                              for event in events if event["stage"] == "M5_ARMADO"
                              and event.get("zone_tf", "M5") == "M5" and event.get("zone")}):
        lines.append(f"M5 opcional · {price(low)}–{price(high)}")
    caption_text = "\n".join(lines)
    if len(caption_text) > 900:
        return None
    return dict(card=card, caption=caption_text, candles=candles, fallback=fallback)
