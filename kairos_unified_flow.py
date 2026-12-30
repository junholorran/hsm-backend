"""Follow native M1 → M5 → M15 confirmations from one causal origin."""
import hashlib
import json
import os
from bisect import bisect_left
from dataclasses import asdict

from kairos_alert_presentation import price, stamp
from kairos_fast_flow_watch import (
    BREAK_PERIODS, HIGH_LEVELS, LOW_LEVELS, MINUTE, RETRY_WINDOW, TOUCH_WINDOW,
    break_fvg, live_rejections,
)
from kairos_fvg_force_shadow import _metrics
from kairos_htf_fvg_alerts import HTF_FVG_TFS, formation_close
from kairos_ludo_structure import structure_snapshot
from kairos_setup_evidence_replay import assess_setup

MAX_SEND_AGE_MS = 90_000
FIRST_BREAK_WINDOW_MS = 90_000
PREVIOUS_CONFIRMATION = {"M5": "M1", "M15": "M5"}


def delivery_age_ms(event, now_ms):
    return max(0, now_ms - event['confirmation_close_ts'])


PRIORITY = {tf: len(HTF_FVG_TFS) - i for i, tf in enumerate(HTF_FVG_TFS)}


def mode():
    return os.environ.get('KAIROS_UNIFIED_FLOW', 'SHADOW').strip().upper()


def fresh_start_ms():
    value = os.environ.get('KAIROS_UNIFIED_START_MS', '').strip()
    return int(value) if value.isascii() and value.isdecimal() else None


def _id(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()[:16]


def _closed(rows, period, cutoff):
    result = [row for row in rows if row['t'] + period <= cutoff]
    if not result or result[-1]['t'] + period != cutoff // period * period:
        return []
    if any(b['t'] - a['t'] != period for a, b in zip(result, result[1:])):
        return []
    return result


def _fvg_formation(rows, tf, created, kind, bottom, top):
    if created is None or len(rows) < 3:
        return None
    for index in range(len(rows) - 1, 1, -1):
        if rows[index]['t'] == created:
            first, middle, third = rows[index - 2:index + 1]
            break
    else:
        return None
    if (formation_close({'created_ts': first['t']}, tf) != middle['t']
            or formation_close({'created_ts': middle['t']}, tf) != third['t']):
        return None
    bounds = (first['h'], third['l']) if kind == 'FVG_bullish' else (third['h'], first['l'])
    if bounds == (bottom, top):
        return first['t'], middle['t'], third['t']
    return None


def _poi_origins(maps, minute, cutoff, candles=None):
    native = candles or {}
    since = cutoff - TOUCH_WINDOW - RETRY_WINDOW
    for tf in HTF_FVG_TFS:
        frame = maps.get(tf) or {}
        for collection in ('zones', 'order_blocks'):
            for zone in frame.get(collection, []):
                kind = zone.get('tipo', '')
                ob = collection == 'order_blocks'
                inverted = kind in ('IFVG_bullish', 'IFVG_bearish')
                if ob:
                    if kind not in ('OB_bullish', 'OB_bearish') or zone.get('state') != 'ATIVA':
                        continue
                    formed = zone.get('break_ts')
                elif inverted:
                    if zone.get('state') != 'IFVG' or not zone.get('mother_fvg_id'):
                        continue
                    formed = zone.get('flip_ts')
                    if formed is None or formed <= (zone.get('created_ts') or 0):
                        continue
                else:
                    if kind not in ('FVG_bullish', 'FVG_bearish') or zone.get('state') not in ('ATIVA', 'TOCADA', 'PARCIAL'):
                        continue
                    if not (zone.get('ludo_fvg') or zone.get('lux_fvg')):
                        continue
                    formed = zone.get('created_ts')
                ready = formation_close({'created_ts': formed}, tf)
                if ready is None:
                    continue
                bottom, top = zone.get('bottom'), zone.get('top')
                if bottom is None or top is None or bottom >= top:
                    continue
                evidence = {}
                if not ob:
                    mother_kind = kind
                    formed_at = formed
                    if inverted:
                        mother_kind = 'FVG_bearish' if kind == 'IFVG_bullish' else 'FVG_bullish'
                        formed_at = zone['created_ts']
                        flip = next((bar for bar in reversed(native.get(tf, []))
                                     if bar['t'] == formed), None)
                        if flip is None:
                            continue
                        body_crossed = (max(flip['o'], flip['c']) > top if kind == 'IFVG_bullish'
                                        else min(flip['o'], flip['c']) < bottom)
                        if not body_crossed:
                            continue
                        evidence.update(flip_open_ts=formed, flip_close_ts=ready,
                                        mother_fvg_id=zone['mother_fvg_id'])
                    formation = _fvg_formation(native.get(tf, []), tf, formed_at,
                                               mother_kind, bottom, top)
                    if formation is None:
                        continue
                    evidence.update(formation_ts=formation,
                                    formation_close_ts=formation_close({'created_ts': formed_at}, tf))
                for index, bar in enumerate(minute):
                    touched = bar['t'] >= ready and bar['h'] >= bottom and bar['l'] <= top
                    if index and touched and bar['t'] + MINUTE >= since:
                        touch = bar['t'] + MINUTE
                        yield dict(id=_id('POI', tf, kind, formed, bottom, top, touch),
                                   tf=tf, kind=kind, ts=touch, bottom=bottom, top=top,
                                   side='UP' if kind.endswith('_bullish') else 'DOWN', **evidence)
                    if touched:
                        break


def _sweep_origins(candles, minute, levels, cutoff):
    structural = [level for level in levels if level.get('tf') in HTF_FVG_TFS
                  and level.get('type') in HIGH_LEVELS | LOW_LEVELS]
    # No POI is passed here, so the existing detector cannot admit hourly
    # candle highs/lows or M15 levels through the POI exception.
    for event in live_rejections({}, candles, minute, structural, cutoff):
        level = event['liquidity']
        tf, kind, value = level['tf'], level['tipo'], level['level']
        if tf not in HTF_FVG_TFS or kind not in HIGH_LEVELS | LOW_LEVELS:
            continue
        reclaimed = level['reclaim_ts']
        up = event['direction'] == 'UP'
        origin = dict(id=_id('SWEEP', tf, kind, value, level['sweep_ts']),
                      tf=tf, kind=kind, ts=reclaimed, price=value,
                      side=event['direction'], sweep=level)
        for bar in minute:
            if bar['t'] < reclaimed:
                continue
            lost_level = bar['c'] < value if up else bar['c'] > value
            if lost_level:
                origin['expires_ts'] = bar['t'] + MINUTE
                break
        yield origin


def _accepted_origins(minute, levels, cutoff):
    """Continuation needs a close through liquidity and a retest holding outside."""
    since = cutoff - TOUCH_WINDOW - RETRY_WINDOW
    for level in levels:
        tf, kind = level.get('tf'), level.get('type')
        known, value = level.get('confirmed_ts'), level.get('level')
        if (tf not in HTF_FVG_TFS or kind not in HIGH_LEVELS | LOW_LEVELS
                or known is None or value is None):
            continue
        up = kind in HIGH_LEVELS
        captured = level.get('captured_ts')
        capture_close = level.get('capture_confirm_ts')
        if capture_close is not None and capture_close <= minute[0]['t']:
            continue
        if capture_close is None and captured is not None and captured < minute[0]['t']:
            continue
        if known < minute[0]['t'] and (minute[0]['o'] > value if up else minute[0]['o'] < value):
            continue
        crossed = None
        accepted = None
        for bar in minute:
            if bar['t'] < known:
                continue
            closed = bar['t'] + MINUTE
            outside = bar['c'] > value if up else bar['c'] < value
            if not outside:
                if accepted is not None:
                    yield dict(accepted, expires_ts=closed)
                accepted = None
                crossed = None
                continue
            if crossed is None:
                crossed = closed
                continue
            tested = bar['l'] <= value if up else bar['h'] >= value
            if accepted is None and tested and closed >= since and closed - crossed <= TOUCH_WINDOW:
                accepted = dict(id=_id('ACCEPTANCE', tf, kind, value, crossed),
                                tf=tf, kind=kind, ts=closed, price=value,
                                side='UP' if up else 'DOWN',
                                sweep=dict(sweep_ts=crossed), accepted=True)
        if accepted is not None:
            yield accepted


def _qualifies(origin, event):
    closed = event['close_ts']
    if not 0 < closed - origin['ts'] <= TOUCH_WINDOW:
        return False
    if origin.get('expires_ts', closed + 1) <= closed:
        return False
    up = event['side'] == 'UP'
    if 'sweep' in origin:
        return origin['side'] == event['side'] and (
            event['close'] > origin['price'] if up else event['close'] < origin['price'])
    return origin['side'] == event['side'] and (
        event['close'] > origin['top'] if up else event['close'] < origin['bottom'])


def _next_liquidity(levels, minute, entry, side, cutoff, *, timeframes=HTF_FVG_TFS):
    """Choose the closest intact structural level known when publishing the plan."""
    up = side == 'UP'
    kinds = HIGH_LEVELS if up else LOW_LEVELS
    times = [bar['t'] for bar in minute]
    candidates = []
    for level in levels:
        tf, kind = level.get('tf'), level.get('type')
        known, value = level.get('confirmed_ts'), level.get('level')
        if (tf not in timeframes or kind not in kinds or known is None or value is None
                or known > cutoff or (value <= entry if up else value >= entry)):
            continue
        if any(level.get(field) is not None and level[field] <= cutoff
               for field in ('captured_ts', 'capture_confirm_ts')):
            continue
        if known < times[0]:
            native_state_known = ('capture_confirm_ts' in level or
                                  (level.get('state') == 'ACTIVE' and 'captured_ts' in level))
            if not native_state_known:
                continue
        since = bisect_left(times, known)
        if any(bar['h'] >= value if up else bar['l'] <= value for bar in minute[since:]):
            continue
        candidates.append(dict(tf=tf, kind=kind, price=value, confirmed_ts=known))
    return min(candidates, key=lambda level: (
        abs(level['price'] - entry), -PRIORITY[level['tf']], level['kind']
    ), default=None)


def _is_next_confirmation(origin, sequence, tf, event, progress, first_observed):
    if (sequence, tf) in first_observed:
        return False
    if tf == 'M1':
        first_kind = 'BOS' if origin.get('accepted') else 'CHoCH'
        return (event['kind'] == first_kind
                and 0 < event['close_ts'] - origin['ts'] <= FIRST_BREAK_WINDOW_MS)
    previous_tf = PREVIOUS_CONFIRMATION.get(tf)
    previous = progress.get((sequence, previous_tf))
    confirmation_kind = 'BOS' if origin.get('accepted') else 'CHoCH'
    return (event['kind'] == confirmation_kind and previous is not None
            and previous['break'] < event['close_ts'])


def _entry_status(zone, minute, cutoff, opposite_break):
    """Classify the frozen FVG using only evidence available at cutoff."""
    up = zone['direction'] == 'UP'
    floor, ceiling = zone['fvg_bottom'], zone['fvg_top']
    ready = zone['confirmation_close_ts']
    invalidated = opposite_break is not None and zone['break_ts'] < opposite_break <= cutoff
    first_touch = None
    for bar in minute:
        if bar['t'] < ready or bar['t'] + MINUTE > cutoff:
            continue
        if bar['c'] < floor if up else bar['c'] > ceiling:
            invalidated = True
        if bar['l'] <= zone['protection'] if up else bar['h'] >= zone['protection']:
            invalidated = True
        if first_touch is None and bar['h'] >= floor and bar['l'] <= ceiling:
            first_touch = bar['t'] + MINUTE
    return invalidated, first_touch


def _confirmed_entries(progress, minute, opposite_breaks, cutoff, liquidity_levels):
    """Arm at M15 confirmation, using the causal M5 or M1 FVG."""
    for (sequence, tf), m15 in progress.items():
        if tf != 'M15' or not m15['break']:
            continue
        confirmed = m15['break']
        if not cutoff - RETRY_WINDOW <= confirmed <= cutoff:
            continue
        m1 = progress[(sequence, 'M1')]
        m5 = progress[(sequence, 'M5')]
        zones = (m5.get('zone'), m1.get('zone'))
        zone = next((candidate for candidate in zones
                     if candidate and candidate['confirmation_close_ts'] <= confirmed), None)
        if not zone or zone['origin'].get('expires_ts', cutoff + 1) <= cutoff:
            continue
        opposite = 'DOWN' if zone['direction'] == 'UP' else 'UP'
        invalidated, first_touch = _entry_status(
            zone, minute, cutoff, opposite_breaks.get((zone['tf'], opposite)))
        if invalidated or first_touch is not None:
            continue
        entry = zone['fvg_top'] if zone['direction'] == 'UP' else zone['fvg_bottom']
        yield dict(
            zone, key=f'UNIFIED|{sequence}|ENTRY', tipo='UNIFIED_ENTRY',
            entry_authorized=True, confirmation_close_ts=confirmed,
            fvg_ready_ts=zone['confirmation_close_ts'],
            chain_close_ts={'M1': m1['break'], 'M5': m5['break'], 'M15': confirmed},
            liquidity_target=_next_liquidity(liquidity_levels, minute, entry, zone['direction'], cutoff),
            higher_liquidity_target=_next_liquidity(
                liquidity_levels, minute, entry, zone['direction'], cutoff,
                timeframes=('W1', 'D1', 'H4')),
        )


def build_events(maps, candles, cutoff, liquidity_levels=()):
    minute = _closed(candles.get('M1', []), MINUTE, cutoff)
    if not minute:
        return []
    origins = [*_sweep_origins(candles, minute, liquidity_levels, cutoff),
               *_accepted_origins(minute, liquidity_levels, cutoff),
               *_poi_origins(maps, minute, cutoff, candles)]
    start = fresh_start_ms()
    if start is not None:
        origins = [origin for origin in origins if origin['ts'] >= start
                   and (origin.get('sweep') or {}).get('sweep_ts', origin['ts']) >= start]
    if not origins:
        return []
    timeline = []
    for tf, duration in BREAK_PERIODS.items():
        rows = _closed(candles.get(tf, []), duration, cutoff)
        if rows:
            timeline.extend((event['close_ts'], duration, tf, rows, event)
                            for event in structure_snapshot(rows, duration, cutoff, include_protected=True)['events']
                            if event['close_ts'] >= cutoff - 2 * TOUCH_WINDOW - RETRY_WINDOW)
    progress = {}
    first_observed = set()
    result = []
    opposite_breaks = {}
    for closed, duration, tf, rows, event in sorted(timeline, key=lambda row: row[:2]):
        side = event['side']
        if event['kind'] in ('BOS', 'CHoCH'):
            opposite_breaks[(tf, side)] = closed
        balanced = _metrics(rows, event['index'], side, duration)['experimental_balanced'] is True
        eligible = []
        for origin in origins:
            sequence = _id(origin['id'], side)
            if _qualifies(origin, event) and _is_next_confirmation(
                    origin, sequence, tf, event, progress, first_observed):
                eligible.append(origin)
        if not eligible:
            continue
        sweep_candidates = [origin for origin in eligible if 'sweep' in origin]
        origin = max(sweep_candidates or eligible, key=lambda o: (o['ts'], PRIORITY[o['tf']]))
        sequence = _id(origin['id'], side)
        base = dict(notice_kind='UNIFIED_FLOW', tf=tf, direction=side, origin=origin,
                    sequence_id=sequence, break_level=event['level'], break_kind=event['kind'],
                    break_ts=closed, entry_authorized=False)
        scope = (sequence, tf)
        is_first = scope not in first_observed
        first_observed.add(scope)
        if not balanced:
            if is_first and closed >= cutoff - RETRY_WINDOW:
                result.append(dict(base, key=f'UNIFIED|{sequence}|{tf}|FIRST_OBSERVED',
                                   confirmation_close_ts=closed, tipo='UNIFIED_STRUCTURE_OBSERVED'))
            continue
        state = progress.setdefault(scope, {'break': None, 'has_zone': False})
        if state['has_zone']:
            continue
        if state['break'] is None:
            state['break'] = closed
            if closed >= cutoff - RETRY_WINDOW:
                result.append(dict(base, key=f'UNIFIED|{sequence}|{tf}|SHIFT',
                                   confirmation_close_ts=closed, tipo='UNIFIED_SHIFT'))
        if tf == 'M15':
            continue
        # Freeze the causal zone even if it has already been consumed.
        protected = event.get('protected_level', event.get('opposite_level'))
        protected_origin = event.get('protected_origin_ts', event.get('opposite_origin_ts'))
        causal_break = dict(event, opposite_level=protected)
        zone = break_fvg(rows, causal_break, [], duration)
        if zone and zone['fvg_displacement'] is True:
            state['has_zone'] = True
            state['zone'] = dict(base, **zone, protection_origin_ts=protected_origin)
            if (zone['confirmation_close_ts'] >= cutoff - RETRY_WINDOW
                    and break_fvg(rows, causal_break, minute, duration)):
                entry = zone['fvg_top'] if side == 'UP' else zone['fvg_bottom']
                target = _next_liquidity(liquidity_levels, minute, entry, side, cutoff)
                higher_target = _next_liquidity(
                    liquidity_levels, minute, entry, side, cutoff, timeframes=('W1', 'D1', 'H4'))
                result.append(dict(base, **zone, key=f'UNIFIED|{sequence}|{tf}|ZONE',
                                   tipo='UNIFIED_ZONE', protection_origin_ts=protected_origin,
                                   liquidity_target=target, higher_liquidity_target=higher_target))
    result.extend(_confirmed_entries(progress, minute, opposite_breaks, cutoff, liquidity_levels))
    active = [event for event in result if event['origin'].get('expires_ts', cutoff + 1) > cutoff]
    return sorted(active, key=lambda event: event['confirmation_close_ts'])


def format_notice(pair, event):
    origin = event['origin']
    up = event['direction'] == 'UP'
    side = 'COMPRA' if up else 'VENDA'
    ready = event.get('entry_authorized') is True
    zone_observed = event.get('tipo') == 'UNIFIED_ZONE'
    observed = event.get('tipo') == 'UNIFIED_STRUCTURE_OBSERVED'
    if ready:
        stage = 'AGUARDAR RETESTE'
    else:
        stage = ('FVG EM OBSERVAÇÃO' if zone_observed else
                 'EM OBSERVAÇÃO' if observed else
                 'CONFIRMAÇÃO' if event['tf'] == 'M15' else 'AGUARDAR FVG')
    icon = '🎯' if ready else '👀'
    lines = [f'{icon} KAIROS | {pair} · {side} {event["tf"]} · {stage}']

    if ready:
        entry = event['fvg_top'] if up else event['fvg_bottom']
        stop = event['protection']
        risk = abs(entry - stop)
        lines.append(f'Limite {price(entry)} · Stop estrutural {price(stop)}')
        target = event.get('liquidity_target')
        if target:
            level = target['price']
            reward = f' · {abs(level - entry) / risk:.2f}R bruto' if risk else ''
            lines.append(f'TP {price(level)} · {target["tf"]} {target["kind"]}{reward}')
        else:
            lines.append('TP · sem alvo de liquidez confirmado')
        higher = event.get('higher_liquidity_target')
        if higher and (not target or higher['price'] != target['price']):
            lines.append(f'Liquidez maior {price(higher["price"])} · {higher["tf"]} {higher["kind"]}')

    if 'sweep' in origin:
        reference = f'{origin["tf"]} {origin["kind"]} {price(origin["price"])}'
        reaction = ('Continuação · aceitação e reteste' if origin.get('accepted')
                    else 'Reversão · varredura e recuperação')
    else:
        reference = f'{origin["tf"]} {origin["kind"]} {price(origin["bottom"])}–{price(origin["top"])}'
        reaction = ('Quebra através de zona contrária'
                    if origin.get('side') not in (None, event['direction']) else 'Toque')

    lines.append(f'{reaction} · {reference}')
    if origin.get('flip_close_ts') is not None:
        lines.append(f'Inversão confirmada em {stamp(origin["flip_close_ts"])} Portugal')
    lines.append(f'{event["break_kind"]} {price(event["break_level"])} · {stamp(event["break_ts"])} Portugal')
    if ready:
        lines.append(f'FVG {price(event["fvg_bottom"])}–{price(event["fvg_top"])} · execução manual')
        closes = event['chain_close_ts']
        sequence_times = ' · '.join(f'{tf} {stamp(closed)}' for tf, closed in closes.items())
        lines.append(sequence_times + ' Portugal')
    elif observed:
        lines.append('Deslocamento por validar · sem entrada')
    else:
        lines.append('Sem entrada')
    lines.append(f'Sequência {event["sequence_id"][:8]}')
    return '\n'.join(lines)


_shadow_events = {}


def observe(pair, events, cutoff):
    """Emit real scanner evidence without publishing a Telegram plan."""
    events = tuple(events)
    pending = _shadow_events.setdefault(pair, {})
    for key, closed in list(pending.items()):
        if closed < cutoff - RETRY_WINDOW:
            del pending[key]
    for event in events:
        if event['key'] in pending:
            continue
        pending[event['key']] = event['confirmation_close_ts']
        origin = event['origin']
        evidence = assess_setup(event, events, cutoff_ts=cutoff)
        print('[KAIROS_SETUP_EVIDENCE_SHADOW] ' + json.dumps({
            'pair': pair, 'sequence_id': event['sequence_id'],
            'tf': event['tf'], 'ready_ts': event['confirmation_close_ts'],
            **asdict(evidence),
        }, separators=(',', ':')), flush=True)
        print('[KAIROS_UNIFIED_SHADOW] ' + json.dumps({
            'pair': pair, 'sequence_id': event['sequence_id'], 'tf': event['tf'],
            'side': event['direction'], 'type': event['tipo'],
            'origin_tf': origin['tf'], 'origin_type': origin['kind'],
            'origin_price': origin.get('price'), 'origin_bottom': origin.get('bottom'),
            'origin_top': origin.get('top'), 'break_ts': event['break_ts'],
            'break_level': event['break_level'], 'ready_ts': event['confirmation_close_ts'],
        }, separators=(',', ':')), flush=True)


def inventory_levels(swings):
    """Reuse the scanner's nearby and outer native Ludo pivots."""
    levels = {}
    for tf, frame in swings.items():
        if frame.get('status') != 'OK':
            continue
        for side in ('high', 'low'):
            pivots = frame.get(side) or {}
            for pivot in pivots.values():
                if not pivot:
                    continue
                kind = 'LUDO_SWING_' + side.upper()
                crossed = pivot.get('first_cross_closed_ts')
                duration = formation_close({'created_ts': pivot['origin_ts']}, tf) - pivot['origin_ts']
                key = (tf, kind, pivot['price'], pivot['origin_ts'])
                levels[key] = dict(tf=tf, type=kind, level=pivot['price'],
                                   confirmed_ts=pivot['confirmed_ts'],
                                   capture_confirm_ts=crossed,
                                   captured_ts=crossed - duration if crossed else None)
    return list(levels.values())

