"""Recent intact Ludo extremes; separate from Lux50 and HTF FVG origins.

Only levels actually published by the existing closed-native Ludo structure
are considered. A completed right-hand native candle must confirm the local
turn before the first strict M15 crossing. No old level gets a new capture.
"""
import math

from kairos_ludo_structure import DURATIONS as STRUCTURE_DURATIONS, structure_snapshot

DURATIONS={'H4':14400000,'H1':3600000,'M15':900000}
M15=900000


def _closed(rows, duration, cutoff, *, native_alignment=False):
    cs=[c for c in rows if isinstance(c,dict) and isinstance(c.get('t'),(int,float))
        and math.isfinite(c['t']) and c['t']+duration<=cutoff]
    alignment = cs[0]['t'] % duration if cs and native_alignment else 0
    expected_close = cutoff - (cutoff - alignment) % duration
    if (not cs or cs[-1]['t']+duration!=expected_close
            or any(b['t']-a['t']!=duration for a,b in zip(cs,cs[1:]))):
        return []
    if any(not all(isinstance(c.get(k),(int,float)) and math.isfinite(c[k]) for k in ('o','h','l','c'))
           or not 0<c['l']<=min(c['o'],c['c'])<=max(c['o'],c['c'])<=c['h'] for c in cs):
        return []
    return cs


def _confirmed_pivot(native, idx, side):
    if not 0 < idx < len(native) - 1:
        return False
    left, bar, right = native[idx - 1:idx + 2]
    if side == 'HIGH':
        return bar['h'] > left['h'] and right['h'] <= bar['h']
    return bar['l'] < left['l'] and right['l'] >= bar['l']


def swing_inventory(tf_map, cutoff):
    """Report nearby and deeper confirmed Ludo swings from native closed bars."""
    inventory = {}
    for tf in ('W1', 'D1', 'H4', 'H1'):
        duration = STRUCTURE_DURATIONS[tf]
        native = _closed(tf_map.get(tf) or [], duration, cutoff, native_alignment=True)
        if not native:
            inventory[tf] = {'status': 'NO_CONTIGUOUS_CLOSED_DATA', 'high': None, 'low': None}
            continue
        snapshot = structure_snapshot(native, duration, cutoff, include_levels=True)
        positions = {c['t']: idx for idx, c in enumerate(native)}
        candidates = {'high': {}, 'low': {}}
        for level in reversed(snapshot.get('levels', [])):
            side = level['side'].lower()
            price = level['level']
            idx = positions[level['origin_ts']]
            if price in candidates[side] or not _confirmed_pivot(native, idx, level['side']):
                continue
            confirmed = max(level['known_ts'], native[idx + 1]['t'] + duration)
            crossed = next((
                candle for candle in native[idx + 1:]
                if (candle['h'] > price if side == 'high' else candle['l'] < price)
            ), None)
            reclaimed = next((
                candle for candle in native[positions[crossed['t']]:]
                if (candle['c'] < price if side == 'high' else candle['c'] > price)
            ), None) if crossed else None
            candidates[side][price] = {
                'price': price,
                'origin_ts': level['origin_ts'],
                'confirmed_ts': confirmed,
                'first_cross_closed_ts': crossed['t'] + duration if crossed else None,
                'reclaimed_close_ts': reclaimed['t'] + duration if reclaimed else None,
            }
        swings = {'status': snapshot['status']}
        for side, levels in candidates.items():
            ordered = list(levels.values())
            open_levels = [level for level in ordered if level['first_cross_closed_ts'] is None]
            crossed = [level for level in ordered if level['first_cross_closed_ts'] is not None]
            rank = sorted(open_levels, key=lambda level: level['price'], reverse=side == 'low')
            swings[side] = {
                'latest_confirmed': max(ordered, key=lambda level: level['confirmed_ts'], default=None),
                'nearest_unbroken': rank[0] if rank else None,
                'outermost_unbroken': rank[-1] if len(rank) > 1 else None,
                'last_crossed': max(crossed, key=lambda level: level['first_cross_closed_ts'], default=None),
            }
        inventory[tf] = swings
    return inventory


def period_inventory(tf_map, cutoff, previous_levels):
    """Add the second and third closed daily ranges for observation."""
    levels = {level['type']: level for level in previous_levels}
    duration = STRUCTURE_DURATIONS['D1']
    daily = _closed(tf_map.get('D1') or [], duration, cutoff, native_alignment=True)
    m15 = _closed(tf_map.get('M15') or [], M15, cutoff)
    for days_ago in (2, 3):
        if len(daily) < days_ago:
            continue
        origin = daily[-days_ago]
        confirmed = origin['t'] + duration
        for side, field, suffix in (('HIGH', 'h', 'HIGH'), ('LOW', 'l', 'LOW')):
            kind = f'DAY_MINUS_{days_ago}_{suffix}'
            price = origin[field]
            if side == 'HIGH':
                def crossed(candle):
                    return candle['h'] > price
            else:
                def crossed(candle):
                    return candle['l'] < price
            older = next((candle for candle in daily[-days_ago + 1:]
                          if (not m15 or candle['t'] < m15[0]['t']) and crossed(candle)), None)
            intraday = next((candle for candle in m15
                             if candle['t'] >= confirmed and crossed(candle)), None)
            capture = older or intraday
            source = 'D1' if older else 'M15' if intraday else None
            state = 'CAPTURED' if capture else 'ACTIVE' if m15 and m15[0]['t'] <= confirmed else 'UNKNOWN'
            levels[kind] = {
                'tf': 'D1', 'type': kind, 'level': price, 'origin_ts': origin['t'],
                'confirmed_ts': confirmed, 'state': state,
                'captured_ts': capture['t'] if capture else None, 'captured_tf': source,
                'capture_confirm_ts': capture['t'] + (duration if older else M15) if capture else None,
            }
    return levels


def captures(tf_map, cutoff):
    """Return immutable first captures with availability preceding the raid.

    Formation, intactness and crossing are verified on contiguous closed data.
    Full M15 coverage starts at the native origin; otherwise fail closed. The
    first crossing is frozen even when a later excursion is more attractive.
    """
    m15=_closed(tf_map.get('M15') or [],M15,cutoff)
    if not m15:return []
    result=[];seen=set()
    for tf,duration in DURATIONS.items():
        native=_closed(tf_map.get(tf) or [],duration,cutoff)
        if not native:continue
        snapshot=structure_snapshot(native,duration,cutoff,include_levels=True)
        if snapshot['status']!='OK':continue
        positions={c['t']:i for i,c in enumerate(native)}
        for level in snapshot['levels']:
            origin=level['origin_ts'];idx=positions[origin];side=level['side'];price=level['level']
            identity=(tf,side,origin,price)
            if identity in seen:continue
            seen.add(identity)
            if m15[0]['t']>origin or not _confirmed_pivot(native, idx, side):continue
            known=max(level['known_ts'],native[idx+1]['t']+duration)
            # Search from the origin, not from confirmation: a level raided
            # before it was available must never be resurrected as intact.
            cross=next((c for c in m15 if c['t']>=origin+duration and
                        (c['h']>price if side=='HIGH' else c['l']<price)),None)
            if cross is None or cross['t']<known:continue
            closed=cross['t']+M15
            if level['active_until_ts'] is not None and closed>level['active_until_ts']:continue
            result.append(dict(origin_kind='LUDO_SWING_CAPTURE',structural_source='LUDO',
                liquidity_tf=tf,liquidity_type='LUDO_SWING_HIGH' if side=='HIGH' else 'LUDO_SWING_LOW',
                nivel=price,liquidity_side=side,liquidity_origin_ts=origin,
                liquidity_confirm_ts=known,native_capture_confirm_ts=closed,
                capture_confirm_ts=closed,capture_evidence_tf='M15',capture_tf='M15',
                first_capture_ts=cross['t'],sweep_ts=cross['t'],
                extremo=cross['h'] if side=='HIGH' else cross['l'],
                capture_confirmation_basis='CLOSED_M15_CROSS_OF_CONFIRMED_LUDO_EXTREME'))
    return sorted(result,key=lambda c:(c['native_capture_confirm_ts'],c['liquidity_tf'],c['nivel']))
