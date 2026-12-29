"""Durable Ludo observations qualified by closed reaction episodes.

Ludo supplies structure; existing engine functions supply causal FVG/OBs.
State/outbox is separate from legacy setup watermarks. Never submits orders.
"""
import copy
import hashlib
import html
import json
import math
import os
import sqlite3
import threading
import time
import traceback
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from kairos_ludo_structure import structure_snapshot
import kairos_m15_primary as primary
from kairos_reaction_episode import reaction_timeline, evidence_at, touch_episode, entry_direction_allowed, entry_reaction_allowed, entry_origin_allowed

M5 = 300000
M15 = 900000
H1 = 3600000
CAUSAL_POLICY_VERSION = 3
LIQUIDITY_ENTRY_POLICY = 'RELEVANT_HTF_SWEEP_FVG_V1'
PAIRS = ('BTCUSD', 'ETHUSD', 'SOLUSD', 'BNBUSD')
DEFAULT_PATH = '/data/kairos_capture_chains.db'
_LOCK = threading.RLock()
_QUEUE_LOCK = threading.Lock()
_PENDING = set()
_WORKER = None


def enabled():
    return (os.environ.get('KAIROS_ENTRY_STRUCTURE', '').strip().upper() == 'LUDO'
            or os.environ.get('KAIROS_CAPTURE_CHAINS_ENABLED', 'false').strip().lower() == 'true')


def capture_id(pair, capture):
    if capture.get('origin_kind') == 'HTF_FVG_TOUCH':
        return hashlib.sha256(json.dumps([pair, 'HTF_FVG_TOUCH', capture['origin_key'],
            capture['first_capture_ts']], separators=(',', ':')).encode()).hexdigest()[:20]
    fields = [pair, capture.get('liquidity_tf'), capture.get('liquidity_type'),
              capture.get('liquidity_origin_ts'), capture.get('nivel'),
              capture.get('first_capture_ts')]
    return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()[:20]


def _closed(rows, duration, cutoff):
    cs = [c for c in rows if c['t']+duration <= cutoff]
    if not cs or cs[-1]['t']+duration != cutoff//duration*duration:
        return None
    if any(b['t']-a['t'] != duration for a, b in zip(cs, cs[1:])):
        return None
    if any(not all(isinstance(c.get(k), (int, float)) and math.isfinite(c[k])
                   for k in ('t', 'o', 'h', 'l', 'c')) for c in cs):
        return None
    return cs


def _entry_fvg(zone):
    return bool(zone and zone.get('tipo') in ('FVG_bullish','FVG_bearish') and (zone.get('ludo_fvg') is True or zone.get('lux_fvg') is True))


def _zone_ok(zone):
    return bool(zone and all(isinstance(zone.get(k), (int, float))
                            and math.isfinite(zone[k]) and zone[k] > 0
                            for k in ('top', 'bottom')) and zone['top'] > zone['bottom'])


def _structure(event, candles):
    index = next((i for i, c in enumerate(candles) if c['t'] == event['open_ts']), None)
    return dict(t=event['open_ts'], full_idx=index,
                leg_start_ts=event['opposite_origin_ts'],
                protected_swing_origin_ts=event['opposite_origin_ts'],
                broken_swing_origin_ts=event['origin_ts'])


def _parent_zone(engine, candles, capture, event):
    prefix = [c for c in candles if c['t']+M15 <= event['close_ts']]
    direction = 'alta' if event['side'] == 'UP' else 'baixa'
    return engine._kairos_select_entry_zone(
        prefix, {**capture, 'direcao': direction}, _structure(event, prefix), {})


def _removed_at(zone, candles, duration, engine):
    """Return native removal CLOSE time, never approximate FVG/IFVG rules."""
    if not zone:
        return None
    born = (zone.get('flip_ts') or zone.get('created_ts') or zone.get('break_ts') or 0)+duration
    if zone.get('tipo', '').startswith(('FVG_', 'IFVG_')):
        native = next((z for z in engine._kairos_fvg_states(candles, lookback=len(candles))
                       if z.get('id') == zone.get('id') and zone.get('id')), None)
        if native is None:
            return born  # Missing lifecycle evidence cannot authorize a zone.
        removed = native.get('invalidated_ts')
        return removed+duration if removed is not None else None
    from kairos_lux_ob import ob_invalidated
    removals = [zone[k]+duration for k in ('capacity_removed_ts', 'invalidated_ts')
                if zone.get(k) is not None]
    removals += [c['t']+duration for c in candles
                 if c['t']+duration >= born and ob_invalidated(zone, c)]
    return min(removals) if removals else None


def _plan_removal(zone, candles, duration, engine, *, armed=True):
    """Plan-only failure evidence; native Ludo drawings keep their wick rules.

    A saved, proven Ludo FVG may remain an armed plan after full wick fill or
    drawing-history eviction. Its own timeframe must CLOSE beyond the far
    boundary. Structural protection and contrary breaks remain independent.
    Missing evidence never authorizes continued monitoring as a valid plan.
    """
    if not zone:
        return None
    if not armed or zone.get('ludo_fvg') is not True or zone.get('tipo') not in ('FVG_bullish','FVG_bearish'):
        removed = _removed_at(zone, candles, duration, engine)
        return dict(confirmed_ts=removed) if removed is not None else None
    keys = ('t','o','h','l','c')
    def valid(c):
        return (isinstance(c,dict) and all(isinstance(c.get(k),(int,float))
                and not isinstance(c[k],bool) and math.isfinite(c[k]) for k in keys)
                and c['l'] <= min(c['o'],c['c']) <= max(c['o'],c['c']) <= c['h'])
    # Unknown saved evidence is unusable at every replayed step. Do not date
    # its failure at the batch tail and emit positive retests in the meantime.
    missing = dict(basis='FVG_EVIDENCE_MISSING',confirmed_ts=None)
    sources = [zone.get(k) for k in ('source_a','source_mid','source_c')]
    if not _zone_ok(zone) or not all(valid(c) for c in sources):
        return missing
    a,b,c = sources
    if b['t']-a['t'] != duration or c['t']-b['t'] != duration or zone.get('created_ts') != c['t']:
        return missing
    bull = zone['tipo']=='FVG_bullish'
    top,bottom = (c['l'],a['h']) if bull else (a['l'],c['h'])
    if (top <= bottom or zone['top'] != top or zone['bottom'] != bottom
            or zone.get('direcao') != ('alta' if bull else 'baixa')):
        return missing
    start = next((i for i,r in enumerate(candles) if isinstance(r,dict) and r.get('t')==a['t']),None)
    rows = candles[start:] if start is not None else []
    if (len(rows)<3 or not all(valid(r) for r in rows[:3])
            or any(any(saved[k]!=actual[k] for k in keys) for saved,actual in zip(sources,rows[:3]))):
        return missing
    level = bottom if bull else top
    previous = c['t']
    for r in rows[3:]:
        if not valid(r) or r['t']-previous != duration:
            return missing
        if (r['c'] < level if bull else r['c'] > level):
            return dict(basis='FVG_CLOSE_THROUGH',confirmed_ts=r['t']+duration,
                        candle_ts=r['t'],close=r['c'],level=level,bottom=bottom,top=top)
        previous = r['t']
    return None



def _mode2_armed(plan):
    """Only armed primary native Ludo FVG plans use contextual warnings.

    Waiting/legacy plans keep the existing lifecycle. This changes no zone,
    capture qualification, protected price, or actual exchange position.
    """
    if not plan or plan.get('invalidated') or not plan.get('primary_policy') or plan.get('armed_ts') is None:
        return False
    return all(isinstance(plan.get(k),dict) and plan[k].get('ludo_fvg') is True
               and plan[k].get('tipo') in ('FVG_bullish','FVG_bearish')
               for k in ('parent_zone','m15_zone'))


def _causal_m5(zone, start, ready):
    if zone.get('tipo', '').startswith(('FVG_', 'IFVG_')):
        sources = [zone.get(k) or {} for k in ('source_a', 'source_mid', 'source_c')]
        return all(s.get('t') is not None and start <= s['t'] and s['t']+M5 <= ready
                   for s in sources)
    origin = zone.get('t')
    return origin is not None and start <= origin < ready


def _refinement(engine, m5, capture, event, parent, snapshots):
    # Freeze initial refinement on the exact closed M15 confirmation prefix.
    prefix = [c for c in m5 if c['t']+M5 <= event['close_ts']]
    direction = 'alta' if event['side'] == 'UP' else 'baixa'
    zone = engine._kairos_m5_refine_zone(
        prefix, parent, capture['first_capture_ts'], event['close_ts'], direction,
        structure_level=event['level'], structure_origin_ts=event['origin_ts'])
    causal_start=max(capture['first_capture_ts'],event['opposite_origin_ts'])
    def eligible(z,start=causal_start,ready=event['close_ts']):
        return (_entry_fvg(z) and _zone_ok(z) and z.get('direcao')==direction
                and z['top']>=parent['bottom'] and z['bottom']<=parent['top']
                and _causal_m5(z,start,ready)
                and _removed_at(z,m5,M5,engine) is None)
    if not eligible(zone):
        candidates=[z for z in engine._kairos_fvg_states(prefix) if eligible(z)]
        zone=max(candidates,key=lambda z:z.get('created_ts') or 0) if candidates else None
    if eligible(zone):
        return zone, event['close_ts']
    # Later M5 structure may produce a new causal refinement, never an old POI.
    for e in reversed(snapshots):
        if e['open_ts'] < event['close_ts'] or e['side'] != event['side']:
            continue
        if e['level_known_ts'] > e['open_ts']:
            continue
        prefix = [c for c in m5 if c['t']+M5 <= e['close_ts']]
        z = engine._kairos_select_entry_zone(
            prefix, {**capture, 'sweep_ts': event['close_ts'], 'direcao': direction},
            _structure(e, prefix), {})
        start=max(event['close_ts'],e['opposite_origin_ts'])
        if not eligible(z,start,e['close_ts']):
            candidates=[candidate for candidate in engine._kairos_fvg_states(prefix)
                        if eligible(candidate,start,e['close_ts'])]
            z=max(candidates,key=lambda candidate:candidate.get('created_ts') or 0) if candidates else None
        if eligible(z,start,e['close_ts']):
            return z, e['close_ts']
    return None, None


def _continuation_break(sequence, event):
    return (sequence and event['kind'] == 'BOS'
            and event['side'] == sequence['side']
            and event['close_ts'] > sequence['close_ts']
            and (event['level'] < sequence['level'] if event['side'] == 'DOWN'
                 else event['level'] > sequence['level']))


def _h1_direction(h1, cutoff, cache):
    hour = cutoff // H1 * H1
    if hour in cache:
        return cache[hour]
    rows = _closed(h1, H1, hour)
    direction = changed_at = high = low = None
    if rows:
        rows = rows[-72:]
        for i, candle in enumerate(rows):
            if i >= 4:
                window = rows[i-4:i+1]
                pivot = window[2]
                neighbors = window[:2] + window[3:]
                if all(pivot['h'] > other['h'] for other in neighbors):
                    high = pivot['h']
                if all(pivot['l'] < other['l'] for other in neighbors):
                    low = pivot['l']
            side = ('UP' if high is not None and candle['c'] > high else
                    'DOWN' if low is not None and candle['c'] < low else direction)
            if side != direction:
                direction, changed_at = side, candle['t'] + H1
    cache[hour] = direction, changed_at
    return cache[hour]


def _first_plan_intention(plan, capture, tf_map, snapshots):
    """Select the earliest surviving displacement in the plan's structural leg."""
    from kairos_fvg_force_shadow import _metrics

    breaking = plan['break']
    end = breaking['close_ts']
    start = max(plan['causal_start_ts'], capture['native_capture_confirm_ts'],
                breaking['opposite_origin_ts'])
    side = breaking['side']
    candidates = []
    for tf, duration in (('M1', 60000), ('M5', M5), ('M15', M15)):
        rows = _closed(tf_map.get(tf) or [], duration, end)
        first_open = ((start + duration - 1) // duration) * duration
        if first_open >= end:
            continue
        if not rows or rows[0]['t'] > first_open or rows[-1]['t'] + duration != end:
            return None
        leg_rows = [row for row in rows if row['t'] >= first_open]
        if len(leg_rows) != (end - first_open) // duration:
            return None
        snapshot = snapshots.get(tf)
        if snapshot is None:
            snapshot = structure_snapshot(rows, duration, end)
        if snapshot['status'] != 'OK':
            return None

        # A contrary structural shift ends earlier intentions on its timeframe.
        events = [event for event in snapshot['events']
                  if start <= event['open_ts'] and event['close_ts'] <= end]
        last_shift = max((event['close_ts'] for event in events
                          if event['side'] != side and event['kind'] == 'CHoCH'), default=start)
        indices = {row['t']: index for index, row in enumerate(rows)}
        for event in events:
            if event['side'] != side or event['open_ts'] < last_shift:
                continue
            index = indices.get(event['open_ts'])
            if index is None or _metrics(rows, index, side, duration)['experimental_balanced'] is not True:
                continue
            candidates.append((event['close_ts'], -duration,
                               dict(tf=tf, close_ts=event['close_ts'], level=event['level'])))
            break
    return min(candidates, key=lambda row: row[:2])[2] if candidates else None


def _entry_session_ranges(candles, cutoff):
    """Last complete Lisbon Asia, London and NY AM ranges before the trigger."""
    windows = {'ASIA': (23, 8), 'LONDON': (8, 3), 'NY_AM': (13, 3)}
    timezone = ZoneInfo('Europe/Lisbon')
    groups = {}
    for candle in candles:
        ts = candle['t']
        if ts + M15 > cutoff:
            break
        local = datetime.fromtimestamp(ts / 1000, timezone)
        for label, (start_hour, hours) in windows.items():
            elapsed = (local.hour - start_hour) % 24
            if elapsed >= hours:
                continue
            start_ts = ts - (elapsed * 60 + local.minute) * 60_000
            groups.setdefault((label, start_ts), []).append(candle)
            break
    result = {}
    for (label, start), bars in sorted(groups.items(), key=lambda item: item[0][1]):
        expected = windows[label][1] * 4
        if [bar['t'] for bar in bars] != [start + i * M15 for i in range(expected)]:
            continue
        result[label] = dict(start_ts=start, end_ts=start + expected * M15,
                             high=max(bar['h'] for bar in bars),
                             low=min(bar['l'] for bar in bars))
    return result


def _macro_entry_context(side, context):
    expected = {'UP': 'alta', 'DOWN': 'baixa'}[side]
    readings = tuple(context.get(tf) for tf in ('W1', 'D1'))
    directional = tuple(reading for reading in readings if reading in ('alta', 'baixa'))
    if not directional:
        return 'W1_D1_UNVERIFIED'
    if any(reading != expected for reading in directional):
        return 'W1_D1_CONFLICT'
    return 'W1_D1_ALIGNED'


def advance(state, pair, captures, tf_map, cutoff, engine, observed_ts=None,
            macro_entry_context=None):
    """Pure causal transition, returning copied state and immutable alert facts.

    First activation establishes a baseline. New captures are admitted using
    their first known confirmation, independent of the selected legacy setup.
    A late-observed plan is armed NOW; no earlier touch becomes a live entry.
    """
    original = copy.deepcopy(state)
    observed_ts = max(cutoff, observed_ts or cutoff)
    if state and (cutoff < state['asof_ts'] or (cutoff == state['asof_ts']
            and state.get('causal_policy_version') == CAUSAL_POLICY_VERSION)):
        return original, []
    m15 = _closed(tf_map.get('M15', []), M15, cutoff)
    m5 = _closed(tf_map.get('M5', []), M5, cutoff)
    if not m15 or not m5:
        return original, []
    snapshots = {tf: structure_snapshot(cs, d, cutoff)
                 for tf, cs, d in (('M15', m15, M15), ('M5', m5, M5))}
    if any(s['status'] != 'OK' for s in snapshots.values()):
        return original, []
    if state and state.get('causal_policy_version') != CAUSAL_POLICY_VERSION:
        # Existing plans were not reaction-qualified. Rebase only on validated
        # closed data; never adopt their old plans or historical retests.
        return dict(start_ts=cutoff, asof_ts=cutoff, captures={},
                    causal_policy_version=CAUSAL_POLICY_VERSION,
                    migrated_from_unqualified_state=True,
                    ludo_only_since=cutoff), []
    if not state:
        return dict(start_ts=cutoff, asof_ts=cutoff, captures={},
                    causal_policy_version=CAUSAL_POLICY_VERSION,
                    **({'m15_primary_since':cutoff} if primary.enabled() else {})), []
    state = original
    if primary.enabled():state.setdefault('m15_primary_since',cutoff)
    previous = state['asof_ts']
    alerts = []
    h1 = tf_map.get('H1') or []
    h1_cache = {}

    def emit(cid, rec, stage, **facts):
        event = dict(pair=pair, capture_id=cid, stage=stage, observed_ts=observed_ts,
                     causal_policy_version=CAUSAL_POLICY_VERSION,
                     capture=copy.deepcopy(rec['capture']), fill_assumed=False,
                     reaction=copy.deepcopy(rec.get('reaction')),
                     episode_key=(rec.get('episode') or {}).get('key'),
                     entry_authorized=False, **facts)
        # Presentation facts only: record the existing plan before any reset.
        plan=rec.get('plan')
        if plan and not facts.get('continuation_of') and (stage!='M15_QUEBRA' or facts.get('break_ts')==plan['break']['close_ts']):
            def zone_view(z):
                return {k:z.get(k) for k in ('id','tipo','bottom','top','created_ts','flip_ts','t','break_ts')} if z else None
            if plan.get('primary_policy'):
                event['primary_policy']=plan['primary_policy']
                event['break_strong']=primary.notice_is_strong(plan)
            event['plan_details']=dict(m15_break=copy.deepcopy(plan['break']),
                parent_zone=zone_view(plan.get('parent_zone')),m5_zone=zone_view(plan.get('m5_zone')),
                invalidation=plan.get('invalidation'),had_retest=bool(plan.get('touched')))
        event['key'] = hashlib.sha256(json.dumps(
            [cid, stage, facts.get('break_ts'), facts.get('candle_ts'), cutoff],
            separators=(',', ':')).encode()).hexdigest()
        alerts.append(event)

    for capture in captures:
        known = capture.get('native_capture_confirm_ts')
        poi_origin = capture.get('origin_kind') == 'HTF_FVG_TOUCH'
        ludo_origin = (capture.get('origin_kind') == 'LUDO_SWING_CAPTURE'
                       and capture.get('structural_source') == 'LUDO'
                       and capture.get('liquidity_tf') in ('H4','H1','M15')
                       and capture.get('liquidity_type') in ('LUDO_SWING_HIGH','LUDO_SWING_LOW')
                       and capture.get('liquidity_confirm_ts') is not None
                       and capture['liquidity_confirm_ts'] <= capture.get('first_capture_ts',-1)
                       and capture.get('liquidity_side') in ('HIGH','LOW'))
        valid_origin = (bool(capture.get('origin_key') and capture.get('htf_location')) if poi_origin
                        else ludo_origin if capture.get('origin_kind') == 'LUDO_SWING_CAPTURE'
                        else capture.get('liquidity_tf') in ('MN', 'W1', 'D1', 'H4', 'H1')
                        and capture.get('liquidity_side') in ('HIGH', 'LOW'))
        if not valid_origin or not entry_origin_allowed(capture) or known is None or not state['start_ts'] < known <= cutoff:
            continue
        cid = capture_id(pair, capture)
        if cid not in state['captures']:
            state['captures'][cid] = dict(capture=copy.deepcopy(capture), plan=None)
            emit(cid, state['captures'][cid], 'POI_HTF_TOCADO' if poi_origin else 'CAPTURA', known_ts=known)

    m15events = snapshots['M15']['events']
    m5events = snapshots['M5']['events']
    for cid, rec in state['captures'].items():
        capture = rec['capture']
        old_plan = rec.get('plan')
        if old_plan and not old_plan.get('invalidated') and bool(old_plan.get('primary_policy')) != primary.enabled():
            old_plan['invalidated'] = True
            emit(cid,rec,'PLANO_INVALIDADO',break_ts=old_plan['break']['close_ts'],
                 direction='LONG' if old_plan['break']['side']=='UP' else 'SHORT',
                 reason='ENTRY_POLICY_CHANGED',invalidation_reasons=[dict(code='ENTRY_POLICY_CHANGED',confirmed_ts=cutoff)])
        if old_plan and not old_plan.get('invalidated'):
            old_direction = 'LONG' if old_plan['break']['side'] == 'UP' else 'SHORT'
            if not entry_direction_allowed(capture, old_direction) or (not old_plan.get('primary_policy') and old_plan.get('m5_zone') and not _entry_fvg(old_plan['m5_zone'])):
                old_plan['invalidated'] = True
                emit(cid, rec, 'PLANO_INVALIDADO', break_ts=old_plan['break']['close_ts'],
                     candle_ts=cutoff-M5, direction=old_direction, reason='ENTRY_POLICY_CHANGED',
                     invalidation_reasons=[dict(code='ENTRY_POLICY_CHANGED', confirmed_ts=cutoff)])
        if rec.get('history_lost') or rec.get('origin_invalidated'):
            continue
        origin_zone = capture.get('origin_zone')
        origin_removed = None
        if origin_zone:
            tf = capture['htf_location']['tf']
            duration = {'H1': 3600000, 'H4': 14400000, 'D1': 86400000, 'W1': 604800000}[tf]
            origin_removed = _removed_at(origin_zone, tf_map.get(tf) or [], duration, engine)
        required_start = (capture['native_capture_confirm_ts'] if capture.get('origin_kind') == 'HTF_FVG_TOUCH'
                          else capture['first_capture_ts'])
        if m15[0]['t'] > min(previous, required_start):
            rec['history_lost'] = True
            emit(cid, rec, 'HISTORICO_INSUFICIENTE')
            continue
        fresh = [e for e in m15events if previous < e['close_ts'] <= cutoff
                 and e['open_ts'] >= capture['native_capture_confirm_ts']
                 and e['level_known_ts'] <= e['open_ts']]
        timeline = reaction_timeline(m15, capture)
        origin_reaction = touch_episode(capture) if capture.get('origin_kind') == 'HTF_FVG_TOUCH' else None
        removals = {}
        # Time-ordered closes: old-plan M5 observation, then native M15 break.
        # Plans discovered late are checked through the remaining closed bars
        # but cannot count historical contacts before actual arming at cutoff.
        for c in m5:
            if c['t'] < previous:
                continue
            closed = c['t']+M5
            reaction = (origin_reaction if origin_reaction and origin_reaction['confirmed_ts'] <= closed
                        else evidence_at(timeline, closed))
            context_reasons=[]
            warning_keys={}
            if reaction and reaction['key'] != (rec.get('episode') or {}).get('key'):
                old_plan = rec.get('plan')
                if _mode2_armed(old_plan):
                    # Preserve the original causal episode and identity. A new
                    # reaction is context, not a replacement of this armed plan.
                    if old_plan.get('last_context_reaction_key') != reaction['key']:
                        context_reasons.append(dict(code='CONFIRMED_REACTION_CHANGED',
                            level=capture.get('nivel'),confirmed_ts=reaction['confirmed_ts'],
                            reaction_state=reaction['state'],reaction_direction=reaction.get('direction')))
                        warning_keys['last_context_reaction_key']=reaction['key']
                else:
                    if old_plan and not old_plan.get('invalidated'):
                        old_plan['invalidated'] = True
                        zone = old_plan.get('m15_zone') or old_plan.get('m5_zone')
                        ambiguous = bool(_zone_ok(zone) and not old_plan.get('touched') and c['t'] >= old_plan['armed_ts']
                                         and c['h'] >= zone['bottom'] and c['l'] <= zone['top'])
                        emit(cid, rec, 'TOQUE_E_INVALIDACAO' if ambiguous else 'PLANO_INVALIDADO',
                             break_ts=old_plan['break']['close_ts'], candle_ts=c['t'],
                             direction='LONG' if old_plan['break']['side'] == 'UP' else 'SHORT',
                             reason='CONFIRMED_REACTION_CHANGED',new_reaction=copy.deepcopy(reaction),
                             invalidation_reasons=[dict(code='CONFIRMED_REACTION_CHANGED',
                                 level=capture.get('nivel'),confirmed_ts=reaction['confirmed_ts'])])
                    rec['reaction'] = copy.deepcopy(reaction)
                    rec['episode'] = dict(key=reaction['key'], consumed=False)
                    rec['plan'] = None
            plan = rec.get('plan')
            if plan and not plan.get('invalidated'):
                zone = plan.get('m15_zone') or plan.get('m5_zone')
                up = plan['break']['side'] == 'UP'
                touch_zone_valid = _zone_ok(zone)
                if plan.get('m15_zone'):
                    parent = plan.get('parent_zone') or {}
                    touch_zone_valid = touch_zone_valid and all(zone.get(k)==parent.get(k) for k in ('id','tipo','bottom','top','created_ts'))
                touch = bool(touch_zone_valid and plan.get('armed_ts') is not None and c['t'] >= plan['armed_ts']
                             and c['h'] >= zone['bottom'] and c['l'] <= zone['top'])
                invalid = c['l'] < plan['invalidation'] if up else c['h'] > plan['invalidation']
                reasons=[]
                if zone and not touch_zone_valid:
                    invalid = True
                    reasons.append(dict(code='PARENT_POI_INVALIDATED' if plan.get('m15_zone') else 'M5_POI_INVALIDATED',
                        basis='FVG_EVIDENCE_MISSING',confirmed_ts=closed))
                if invalid and (c['l'] < plan['invalidation'] if up else c['h'] > plan['invalidation']):reasons.append(dict(code='STRUCTURAL_EXTREME_BREACHED',
                    level=plan['invalidation'],confirmed_ts=closed))
                for name, rows, duration in (('parent_zone', m15, M15), ('m5_zone', m5, M5)):
                    if plan.get('primary_policy') and name=='m5_zone':continue
                    key = (plan['break']['close_ts'], name)
                    if key not in removals:
                        removals[key] = _plan_removal(plan.get(name), rows, duration, engine, armed=plan.get('armed_ts') is not None)
                    removal = removals[key]
                    invalid |= removal is not None and (removal['confirmed_ts'] is None or removal['confirmed_ts'] <= closed)
                    if removal is not None and (removal['confirmed_ts'] is None or removal['confirmed_ts'] <= closed):
                        reasons.append(dict(code='PARENT_POI_INVALIDATED' if name=='parent_zone' else 'M5_POI_INVALIDATED',
                                            zone_tf='M15' if name=='parent_zone' else 'M5', **removal))
                contrary = next((e for e in fresh if e['close_ts'] == closed
                                 and e['side'] != plan['break']['side']), None)
                if contrary is not None and _mode2_armed(plan):
                    if plan.get('last_context_opposite_ts') != contrary['close_ts']:
                        context_reasons.append(dict(code='OPPOSITE_M15_BREAK',kind=contrary['kind'],
                            level=contrary['level'],close=contrary.get('close'),confirmed_ts=contrary['close_ts']))
                        warning_keys['last_context_opposite_ts']=contrary['close_ts']
                    contrary=None
                invalid |= contrary is not None
                invalid |= origin_removed is not None and origin_removed <= closed
                if contrary is not None:reasons.insert(0,dict(code='OPPOSITE_M15_BREAK',
                    kind=contrary['kind'],level=contrary['level'],close=contrary.get('close'),
                    confirmed_ts=contrary['close_ts']))
                if origin_removed is not None and origin_removed <= closed:
                    reasons.append(dict(code='HTF_ORIGIN_INVALIDATED',confirmed_ts=origin_removed))
                if invalid:
                    plan['invalidated'] = True
                    emit(cid, rec, 'TOQUE_E_INVALIDACAO' if touch and not plan.get('touched')
                         else 'PLANO_INVALIDADO', break_ts=plan['break']['close_ts'],
                         candle_ts=c['t'], direction='LONG' if up else 'SHORT',
                         reason=reasons[0]['code'],invalidation_reasons=reasons)
                else:
                    if context_reasons:
                        plan.update(warning_keys)
                        emit(cid,rec,'PLANO_EM_ATENCAO',break_ts=plan['break']['close_ts'],
                             candle_ts=c['t'],direction='LONG' if up else 'SHORT',
                             context_reasons=context_reasons,plan_maintained=True,
                             plan_invalidation_policy='MODE2_LUDO_FVG_EXTREME')
                    if touch and not plan.get('touched'):
                        plan['touched'] = True
                        plan['retest'] = dict(c)
                        emit(cid, rec, 'RETESTE_OBSERVADO', break_ts=plan['break']['close_ts'],
                             candle_ts=c['t'], zone=zone, zone_tf='M15' if plan.get('primary_policy') else 'M5',
                             direction='LONG' if up else 'SHORT')
            sequence = rec.get('m15_sequence')
            if sequence and (c['h'] > sequence['extreme'] if sequence['side'] == 'DOWN'
                             else c['l'] < sequence['extreme']):
                rec.pop('m15_sequence', None)
                sequence = None
            for event in (e for e in fresh if e['close_ts'] == closed):
                if sequence and event['side'] != sequence['side']:
                    rec.pop('m15_sequence', None)
                    sequence = None
                if origin_removed is not None and origin_removed <= closed:
                    continue
                direction = 'LONG' if event['side'] == 'UP' else 'SHORT'
                episode = rec.get('episode')
                reaction = rec.get('reaction')
                if not episode or not reaction:
                    continue
                if reaction['confirmed_ts'] > closed or not entry_reaction_allowed(capture, reaction, direction):
                    continue
                candle = next(row for row in m15 if row['t'] == event['open_ts'])
                if capture.get('origin_kind') != 'HTF_FVG_TOUCH':
                    if not (candle['c'] > capture['nivel'] if direction == 'LONG' else candle['c'] < capture['nivel']):
                        continue
                causal_capture = {**capture, 'first_capture_ts':reaction['leg_start_ts'],
                                  'sweep_ts':reaction['leg_start_ts']}
                if primary.enabled() and (event['open_ts']<state['m15_primary_since'] or not primary.strong_break(m15,event)):
                    continue
                if episode.get('consumed'):
                    if (primary.enabled() and _continuation_break(sequence, event)
                            and sequence['episode_key'] == episode['key']):
                        emit(cid, rec, 'M15_QUEBRA', break_ts=event['close_ts'],
                             direction=direction, kind='BOS', level=event['level'],
                             close_price=candle['c'], continuation_of=sequence['choch_ts'],
                             primary_policy=primary.POLICY)
                        sequence.update(close_ts=event['close_ts'], level=event['level'])
                    continue
                if primary.enabled() and event['kind'] == 'CHoCH':
                    sequence = dict(side=event['side'], close_ts=event['close_ts'],
                                    choch_ts=event['close_ts'], level=event['level'],
                                    extreme=event['opposite_level'], episode_key=episode['key'])
                    rec['m15_sequence'] = sequence
                zone = None if primary.enabled() else _parent_zone(engine, m15, causal_capture, event)
                episode.update(consumed=True, break_ts=event['close_ts'])
                emit(cid, rec, 'M15_QUEBRA', break_ts=event['close_ts'], direction=direction,
                     kind=event['kind'], level=event['level'],
                     primary_policy=primary.POLICY if primary.enabled() else None,
                     break_strong=primary.enabled(),
                     parent_zone=zone if _zone_ok(zone) else None,invalidation=event['opposite_level'])
                plan = dict(break_ts=event['close_ts'], observed_ts=observed_ts, invalidated=False,
                            invalidation=event['opposite_level'],
                            episode_key=episode['key'], causal_start_ts=reaction['leg_start_ts'],
                            parent_zone=zone if _zone_ok(zone) else None)
                if primary.enabled():
                    plan['primary_policy']=primary.POLICY
                    plan['break_strong']=True
                    if macro_entry_context is not None:
                        plan['session_ranges'] = _entry_session_ranges(m15, event['close_ts'])
                plan['break'] = copy.deepcopy(event)
                rec['plan'] = plan
        if origin_removed is not None and origin_removed <= cutoff:
            rec['origin_invalidated'] = True
            emit(cid, rec, 'ORIGEM_INVALIDADA', candle_ts=origin_removed)
        plan = rec.get('plan')
        if rec.get('origin_invalidated'):
            if plan:
                plan['invalidated'] = True
            continue
        if not plan or plan.get('invalidated') or plan.get('m5_zone'):
            continue
        if plan.get('primary_policy') and not plan.get('m15_zone'):
            if macro_entry_context is not None:
                plan['macro_entry_context'] = _macro_entry_context(
                    plan['break']['side'], macro_entry_context)
            if not primary.strong_break(m15,plan['break']):
                plan['invalidated']=True
                if rec.get('episode'):rec['episode']['consumed']=False
                continue
            zone=primary.direct_zone(m15,plan['break'],cutoff,engine,leg_start=plan['causal_start_ts'],touch_candles=m5)
            if zone and _removed_at(zone,m15,M15,engine) is None:
                plan.update(parent_zone=copy.deepcopy(zone),m15_zone=copy.deepcopy(zone),
                            m15_armed_ts=observed_ts,armed_ts=observed_ts)
                plan['first_intention'] = _first_plan_intention(plan, capture, tf_map, snapshots)
                emit(cid,rec,'M15_ARMADO',break_ts=plan['break']['close_ts'],
                     direction='LONG' if plan['break']['side']=='UP' else 'SHORT',
                     zone=zone,zone_tf='M15',parent_zone=zone,invalidation=plan['invalidation'],
                     h1_context=_h1_direction(h1, cutoff, h1_cache)[0],
                     first_intention=plan['first_intention'],
                     macro_entry_context=plan.get('macro_entry_context'),
                     **({'session_ranges': plan['session_ranges']}
                        if 'session_ranges' in plan else {}))
            elif cutoff>=plan['break']['close_ts']+M15:
                plan['invalidated']=True
                if rec.get('episode'):rec['episode']['consumed']=False
                emit(cid,rec,'PLANO_INVALIDADO',break_ts=plan['break']['close_ts'],
                     direction='LONG' if plan['break']['side']=='UP' else 'SHORT',
                     reason='NO_DIRECT_M15_FVG',invalidation_reasons=[dict(code='NO_DIRECT_M15_FVG',confirmed_ts=cutoff)])
            if not plan.get('m15_zone'):continue
        parent = plan.get('parent_zone')
        if not parent:
            continue
        parent_removal = _plan_removal(parent, m15, M15, engine, armed=plan.get('armed_ts') is not None)
        if parent_removal is not None:
            plan['invalidated'] = True
            emit(cid, rec, 'PLANO_INVALIDADO', break_ts=plan['break']['close_ts'],
                 direction='LONG' if plan['break']['side'] == 'UP' else 'SHORT',
                 reason='PARENT_POI_INVALIDATED',invalidation_reasons=[dict(code='PARENT_POI_INVALIDATED',
                     zone_tf='M15',**parent_removal)])
            continue
        causal_capture = {**capture, 'first_capture_ts':plan['causal_start_ts'],
                          'sweep_ts':plan['causal_start_ts']}
        try:
            zone, ready = _refinement(engine, m5, causal_capture, plan['break'], parent, m5events)
        except Exception as exc:
            if not plan.get('primary_policy'):raise
            print(f'[KAIROS_M15_PRIMARY] optional_m5_error pair={pair} type={type(exc).__name__}',flush=True)
            zone, ready = None, None
        if _zone_ok(zone):
            up = plan['break']['side'] == 'UP'
            plan.update(m5_zone=copy.deepcopy(zone), zone_known_ts=ready)
            if not plan.get('primary_policy'):plan['armed_ts']=observed_ts
            emit(cid, rec, 'M5_ARMADO', break_ts=plan['break']['close_ts'],
                 direction='LONG' if up else 'SHORT', zone=zone,
                 parent_zone=parent, invalidation=plan['invalidation'])
    state['asof_ts'] = cutoff
    return state, alerts


def _db(path):
    db = sqlite3.connect(path, timeout=2)
    db.execute('CREATE TABLE IF NOT EXISTS chain_state (pair TEXT PRIMARY KEY, payload TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS chain_outbox '
               '(seq INTEGER PRIMARY KEY, key TEXT UNIQUE, pair TEXT, payload TEXT, ack INTEGER DEFAULT 0)')
    db.execute('CREATE TABLE IF NOT EXISTS chain_notice_context (pair TEXT PRIMARY KEY,payload TEXT)')
    return db


def _delivery_db(path):
    with _LOCK:
        return _db(path)


def scan(pair, tf_map, cutoff, decision, engine, path=DEFAULT_PATH):
    if not enabled() or pair not in PAIRS:
        return None
    with _LOCK, closing(_db(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM chain_state WHERE pair=?', (pair,)).fetchone()
        state = json.loads(row[0]) if row else {}
        captures = list((decision.get('structural_sweep_audit') or {}).get('candidates') or [])
        captures.extend(decision.get('period_entry_origins') or [])
        recent_since = state.get('ludo_liquidity_since',cutoff)
        if os.environ.get('KAIROS_ENTRY_STRUCTURE', '').strip().upper() == 'LUDO':
            if state and 'ludo_only_since' not in state:
                state['ludo_only_since'] = cutoff
            baseline = state.get('ludo_only_since', cutoff)
            captures.extend(c for c in decision.get('htf_entry_origins', [])
                            if c['native_capture_confirm_ts'] > baseline)
            captures.extend(c for c in decision.get('ludo_liquidity_origins', [])
                            if c['native_capture_confirm_ts'] > recent_since)
        observed_now=int(time.time()*1000)
        macro_entry_context = None
        if os.environ.get('KAIROS_M15_MACRO_ENTRY_CONTEXT', '').strip().lower() == 'true':
            macro_entry_context = decision.get('context_bias') or {}
        updated, events = advance(state, pair, captures, tf_map, cutoff, engine,
                                  observed_ts=observed_now, macro_entry_context=macro_entry_context)
        if updated and updated.get('asof_ts')==cutoff:
            from kairos_early_m5 import observe
            updated,early_events=observe(updated,pair,tf_map,cutoff,observed_now)
            events.extend(early_events)
        if updated and os.environ.get('KAIROS_ENTRY_STRUCTURE', '').strip().upper() == 'LUDO':
            updated.setdefault('ludo_only_since', cutoff)
            # Detector rollout is prospective. Persist independently of the
            # older chain baseline; restarts must not resurrect old captures.
            updated.setdefault('ludo_liquidity_since', recent_since)
        if updated:
            if state.get('liquidity_entry_policy') != LIQUIDITY_ENTRY_POLICY:
                print(f'[KAIROS_CAPTURE_CHAIN] entry_policy pair={pair} policy={LIQUIDITY_ENTRY_POLICY} acceptance_context_only=true',flush=True)
            updated['liquidity_entry_policy'] = LIQUIDITY_ENTRY_POLICY
            db.execute('INSERT OR REPLACE INTO chain_state VALUES (?,?)', (pair, json.dumps(updated)))
        if updated and updated.get('asof_ts')==cutoff:
            from kairos_notice_context import context_snapshot,daily_bias_context,radar_notice,_valid_radar
            prior=db.execute('SELECT payload FROM chain_notice_context WHERE pair=?',(pair,)).fetchone()
            previous_context=json.loads(prior[0]) if prior else {}
            notice_since=previous_context.get('notice_since',cutoff)
            radars=decision.get('radar_context') or []
            context=context_snapshot(previous_context,updated,radars,cutoff)
            context['daily_bias'] = daily_bias_context(tf_map.get('D1') or [], cutoff)
            from kairos_range_models import model_events
            for model in model_events(tf_map, previous_context.get('range_model_asof'), cutoff):
                key = f"RANGE_MODEL:{pair}:{model['model']}:{model['tf']}:{model['window']}"
                if db.execute('SELECT 1 FROM chain_outbox WHERE key=?', (key,)).fetchone() is None:
                    events.append(dict(key=key, capture_id=key, pair=pair, stage='RANGE_MODEL',
                                       observed_ts=observed_now, direction=model['direction'],
                                       causal_policy_version=CAUSAL_POLICY_VERSION, model=model,
                                       entry_authorized=False))
            context['m15_chart'] = [bar for bar in (tf_map.get('M15') or [])
                                    if bar['t'] + M15 <= cutoff][-42:]
            context['range_model_asof'] = cutoff
            from kairos_unified_flow import fresh_start_ms, mode
            start = fresh_start_ms()
            if mode() == 'LIVE' and start is not None:
                from kairos_notice_context import closed_market_updates
                since = max(start, previous_context.get('market_close_asof', start))
                closes = closed_market_updates(tf_map, since, cutoff, engine=engine)
                if closes:
                    key = f'MARKET_CLOSE:{pair}:' + ':'.join(
                        f"{row['tf']}={row['close_ts']}" for row in closes)
                    events.append(dict(key=key, capture_id=key, pair=pair, stage='MARKET_CLOSE',
                                       observed_ts=observed_now, updates=closes,
                                       causal_policy_version=CAUSAL_POLICY_VERSION,
                                       entry_authorized=False))
                context['market_close_asof'] = cutoff
            context.setdefault('notice_since',notice_since)
            db.execute('INSERT OR REPLACE INTO chain_notice_context VALUES(?,?)',(pair,json.dumps(context)))
            if os.environ.get('KAIROS_ENTRY_STRUCTURE','').strip().upper()=='LUDO':
                for r in radars:
                    if not (_valid_radar(r,cutoff) and r.get('key') and r['timestamp']>notice_since):continue
                    notice=radar_notice(pair,r,observed_now,CAUSAL_POLICY_VERSION)
                    if db.execute('SELECT 1 FROM chain_outbox WHERE key=?',(notice['key'],)).fetchone() is None:
                        events.append(notice)
        from kairos_notice_context import is_h4_swing_capture
        if updated and updated.get('asof_ts') == cutoff and state.get('asof_ts') != cutoff:
            for candidate in decision.get('ludo_liquidity_origins', []):
                known = candidate.get('native_capture_confirm_ts')
                previous = state.get('asof_ts', cutoff - M15)
                if candidate.get('liquidity_tf') != 'H4' or known is None or not previous < known <= cutoff:
                    continue
                cid = capture_id(pair, candidate)
                admitted = cid in updated['captures']
                print(f'[KAIROS_H4_SWING_CANDIDATE] pair={pair} '
                      f'type={candidate["liquidity_type"]} level={candidate["nivel"]} '
                      f'confirmed_ts={known} admitted={admitted} capture_id={cid}', flush=True)
        for event in events:
            inserted = db.execute(
                'INSERT OR IGNORE INTO chain_outbox (key,pair,payload) VALUES (?,?,?)',
                (event['key'], pair, json.dumps(event)),
            )
            if inserted.rowcount and is_h4_swing_capture(event):
                capture = event['capture']
                print(f'[KAIROS_H4_SWING_CAPTURE] pair={pair} '
                      f'type={capture["liquidity_type"]} level={capture["nivel"]} '
                      f'confirmed_ts={capture.get("native_capture_confirm_ts")} '
                      f'capture_id={event["capture_id"]}', flush=True)
        if updated and (not state or events):
            print(f'[KAIROS_CAPTURE_CHAIN] {"baseline" if not state else "advanced"} '
                  f'pair={pair} cutoff={cutoff} captures={len(updated["captures"])} events={len(events)}', flush=True)
        if state and state.get('causal_policy_version') != CAUSAL_POLICY_VERSION:
            print(f'[KAIROS_CAUSAL_POLICY] rebase pair={pair} version={CAUSAL_POLICY_VERSION} '
                  f'cutoff={cutoff} previous_unqualified_plans_not_adopted=true', flush=True)
        if not updated or updated.get('asof_ts') != cutoff:
            return None
        summary={}
        try:
            from kairos_notice_brief import state_summary
            recent=[]
            for row in db.execute('SELECT payload FROM chain_outbox WHERE pair=? ORDER BY seq',(pair,)):
                notice=json.loads(row[0])
                if cutoff-14400000 < notice.get('observed_ts',0) <= observed_now:recent.append(notice)
            summary=state_summary(dict(updated,pair=pair),recent,cutoff)
        except Exception as exc:
            print(f'[KAIROS_NOTICE_SUMMARY] unavailable pair={pair} type={type(exc).__name__}',flush=True)
        return dict(pair=pair, events=len(events), asof_ts=updated['asof_ts'], view=state_view(updated),notice_summary=summary)


def state_view(state):
    """Current Ludo provider stage for presentation; never claims an exchange fill."""
    base = dict(model='LUDO', code='AGUARDANDO_ZONA_OU_CAPTURA', direction=None,
                entry_authorized=False, setup=None, capture=None, break_=None)
    if state and state.get('causal_policy_version') != CAUSAL_POLICY_VERSION:
        base['code'] = 'AGUARDANDO_REINICIALIZACAO_CAUSAL'
        return base
    records = [(cid, rec) for cid, rec in (state.get('captures') or {}).items()
               if not rec.get('history_lost') and entry_origin_allowed(rec['capture'])]
    if not records:
        return base
    def relevance(item):
        rec = item[1]
        plan = rec.get('plan') or {}
        active = not (rec.get('origin_invalidated') or plan.get('invalidated'))
        if plan and bool(plan.get('primary_policy')) != primary.enabled():active=False
        if plan and (not entry_direction_allowed(rec['capture'], 'LONG' if plan['break']['side']=='UP' else 'SHORT') or (not plan.get('primary_policy') and plan.get('m5_zone') and not _entry_fvg(plan['m5_zone']))):
            active = False
        rank = (4 if active and (plan.get('m15_zone') or plan.get('m5_zone')) and not plan.get('touched') else
                3 if active and plan and not plan.get('touched') else
                2 if active and plan else 1 if active else 0)
        return rank, plan.get('break_ts', 0), rec['capture']['native_capture_confirm_ts']
    cid, rec = max(records, key=relevance)
    base['capture'] = copy.deepcopy(rec['capture'])
    if rec.get('origin_invalidated'):
        base['code'] = 'SETUP_ANTERIOR_INVALIDADO'
        return base
    plan = rec.get('plan')
    if not plan:
        base['code'] = ('AGUARDANDO_CONFIRMACAO_M15' if rec.get('reaction')
                        else 'AGUARDANDO_REACAO_CONFIRMADA')
        return base
    if bool(plan.get('primary_policy')) != primary.enabled():
        base['code']='SETUP_ANTERIOR_INVALIDADO'
        return base
    base['m15_break'] = copy.deepcopy(plan['break'])
    if plan.get('invalidated') or not entry_direction_allowed(rec['capture'], 'LONG' if plan['break']['side']=='UP' else 'SHORT') or (not plan.get('primary_policy') and plan.get('m5_zone') and not _entry_fvg(plan['m5_zone'])):
        base['code'] = 'SETUP_ANTERIOR_INVALIDADO'
        return base
    base['direction'] = 'LONG' if plan['break']['side'] == 'UP' else 'SHORT'
    zone = plan.get('m15_zone') or plan.get('m5_zone')
    if not zone:
        base['code'] = 'AGUARDANDO_FVG_M15_CONFIRMADO' if plan.get('primary_policy') else 'AGUARDANDO_POI_CAUSAL_OU_REFINAMENTO_M5'
        return base
    base['code'] = ('RETESTE_M15_OBSERVADO' if plan.get('touched') else 'AGUARDANDO_RETESTE_M15') if plan.get('primary_policy') else ('RETESTE_M5_OBSERVADO' if plan.get('touched') else 'AGUARDANDO_RETESTE_M5')
    if plan.get('touched') and (not plan.get('retest')
            or plan['retest']['t']+M5 < state['asof_ts']):
        base.update(code='RETESTE_HISTORICO_SEM_NOVA_ENTRADA', direction=None)
        return base
    base['setup'] = dict(key=f'LUDO:{cid}:{plan["break"]["close_ts"]}',
        tf='M15' if plan.get('primary_policy') else 'M5', direction=base['direction'], ready_ts=plan['armed_ts'],
        bottom=zone['bottom'], top=zone['top'], zone_type=zone['tipo'],
        level=zone['top'] if base['direction'] == 'LONG' else zone['bottom'],
        poi=copy.deepcopy(zone), retest=copy.deepcopy(plan.get('retest')))
    return base


def message(event):
    from kairos_alert_presentation import format_chain_events
    return '\n\n'.join(format_chain_events([event]))


def _entry_notice_allowed(event, *, emit_legacy_plans=True):
    stage = event.get('stage')
    if not emit_legacy_plans:
        if stage in ('M15_ARMADO', 'M5_ARMADO', 'RETESTE_OBSERVADO'):
            return False
        from kairos_unified_flow import fresh_start_ms
        if fresh_start_ms() is not None and stage in (
                'PLANO_EM_ATENCAO', 'PLANO_INVALIDADO', 'M5_POI_INVALIDATED'):
            return False
    if stage in ('M15_QUEBRA', 'M5_ANTECIPADO', 'M5_ANTECIPADO_INVALIDADO'):
        return False
    if stage not in ('M15_ARMADO', 'M5_ARMADO', 'RETESTE_OBSERVADO'):
        return True
    if bool(event.get('primary_policy')) != primary.enabled():
        return False
    if not entry_direction_allowed(event.get('capture') or {}, event.get('direction')):
        return False
    return event.get('stage') not in ('M15_ARMADO','M5_ARMADO','RETESTE_OBSERVADO') or _entry_fvg(event.get('zone'))


def deliver(pair, sender, path=DEFAULT_PATH, *, photo_sender=None, emit_legacy_plans=True):
    if not enabled() or pair not in PAIRS:
        return False
    from kairos_alert_presentation import bundle_events
    from kairos_notice_context import update_groups,format_pair_update
    # Freeze pages before sending. Original events remain the audit record.
    # Receipts are per page; source events are acknowledged only at completion.
    with closing(_delivery_db(path)) as db:
        with _LOCK:
            db.execute('CREATE TABLE IF NOT EXISTS chain_delivery_batches '
                       '(key TEXT PRIMARY KEY,pair TEXT,pages TEXT,seqs TEXT,acknowledged INTEGER DEFAULT 0,complete INTEGER DEFAULT 0,observed_ts INTEGER,policy_version INTEGER)')
            db.execute('BEGIN IMMEDIATE')
            # A frozen page can mix origins. Stop its remaining pages if any source
            # is forbidden; keep receipts and audit, never replay delivered pages.
            for key, source in db.execute('SELECT key,seqs FROM chain_delivery_batches WHERE pair=? AND complete=0', (pair,)).fetchall():
                seqs=json.loads(source)
                sources=[db.execute('SELECT payload FROM chain_outbox WHERE seq=?',(seq,)).fetchone() for seq in seqs]
                if any(row and not _entry_notice_allowed(
                    json.loads(row[0]), emit_legacy_plans=emit_legacy_plans) for row in sources):
                    db.executemany('UPDATE chain_outbox SET ack=2 WHERE seq=? AND ack=0',[(seq,) for seq in seqs])
                    db.execute('UPDATE chain_delivery_batches SET complete=1 WHERE key=?',(key,))
                    print(f'[KAIROS_CAPTURE_CHAIN] suppressed_entry_policy pair={pair} batch={key[:8]}',flush=True)
            existing=db.execute('SELECT seqs FROM chain_delivery_batches WHERE pair=? AND complete=0',(pair,)).fetchall()
            assigned={seq for row in existing for seq in json.loads(row[0])}
            pending=[]
            for seq,payload in db.execute('SELECT seq,payload FROM chain_outbox WHERE pair=? AND ack=0 ORDER BY seq',(pair,)).fetchall():
                event=json.loads(payload)
                if event.get('causal_policy_version') != CAUSAL_POLICY_VERSION or not _entry_notice_allowed(
                        event, emit_legacy_plans=emit_legacy_plans):
                    db.execute('UPDATE chain_outbox SET ack=2 WHERE seq=?',(seq,))
                    print(f'[KAIROS_CAPTURE_CHAIN] suppressed_unqualified pair={pair} seq={seq}',flush=True)
                elif seq not in assigned:
                    if event.get('stage') in ('RADAR_CONTEXT', 'POI_HTF_TOCADO'):
                        # The observation is already in the context snapshot and outbox.
                        db.execute('UPDATE chain_outbox SET ack=2 WHERE seq=?', (seq,))
                        print(f'[KAIROS_CAPTURE_CHAIN] context_only pair={pair} seq={seq}', flush=True)
                    else:
                        pending.append((seq,event))
            context_row=db.execute('SELECT payload FROM chain_notice_context WHERE pair=?',(pair,)).fetchone()
            context=json.loads(context_row[0]) if context_row else {}
            for group in update_groups(bundle_events(pending)):
                key=hashlib.sha256(json.dumps([pair,group['seqs']],separators=(',',':')).encode()).hexdigest()
                db.execute('INSERT OR IGNORE INTO chain_delivery_batches(key,pair,pages,seqs,observed_ts,policy_version) VALUES(?,?,?,?,?,?)',
                           (key,pair,json.dumps(format_pair_update(pair,group['groups'],context,with_cards=photo_sender is not None),ensure_ascii=False),
                            json.dumps(group['seqs']),max(e['observed_ts'] for g in group['groups'] for e in g['events']),CAUSAL_POLICY_VERSION))
            db.commit()
            batches=db.execute('SELECT key,pages,seqs,acknowledged,observed_ts,policy_version FROM chain_delivery_batches WHERE pair=? AND complete=0 ORDER BY rowid',(pair,)).fetchall()
        for key,payload,source,acknowledged,observed,policy in batches:
            pages=json.loads(payload);seqs=json.loads(source)
            if policy!=CAUSAL_POLICY_VERSION:
                with _LOCK, db:
                    db.executemany('UPDATE chain_outbox SET ack=2 WHERE seq=?',[(seq,) for seq in seqs])
                    db.execute('UPDATE chain_delivery_batches SET complete=1 WHERE key=?',(key,))
                print(f'[KAIROS_CAPTURE_CHAIN] suppressed_unqualified pair={pair} batch={key[:8]}',flush=True)
                continue
            while acknowledged < len(pages):
                page=pages[acknowledged]
                late = observed is not None and int(time.time()*1000)-observed > M15
                prefix = '⚠️ Entrega atrasada — evento histórico; confirme o estado atual antes de agir.\n'
                if isinstance(page, dict):
                    from kairos_trade_card import render
                    try:
                        png = render(pair, page['card'], page['candles']) if photo_sender else None
                    except Exception as exc:
                        print(f'[KAIROS_CARD] M15 render error: {type(exc).__name__}', flush=True)
                        png = None
                    if png:
                        if photo_sender((prefix if late else '') + page['caption'], png) is not True:
                            return False
                    else:
                        pages[acknowledged:acknowledged+1] = page['fallback']
                        with _LOCK, db:
                            db.execute('UPDATE chain_delivery_batches SET pages=? WHERE key=?',
                                       (json.dumps(pages, ensure_ascii=False), key))
                        continue
                else:
                    if late and 'Aviso histórico' not in page:
                        page = prefix + page
                    if sender(page) is not True:
                        return False
                acknowledged+=1
                with _LOCK, db:
                    db.execute('UPDATE chain_delivery_batches SET acknowledged=? WHERE key=?',(acknowledged,key))
                    if acknowledged==len(pages):
                        db.executemany('UPDATE chain_outbox SET ack=1 WHERE seq=?',[(seq,) for seq in seqs])
                        db.execute('UPDATE chain_delivery_batches SET complete=1 WHERE key=?',(key,))
                print(f'[KAIROS_CAPTURE_CHAIN] delivered pair={pair} batch={key[:8]} page={acknowledged}/{len(pages)} events={len(seqs)}',flush=True)
    return True



def _drain(sender, path, photo_sender):
    global _WORKER
    while True:
        with _QUEUE_LOCK:
            if not _PENDING:
                _WORKER = None
                return
            pair = _PENDING.pop()
        try:
            from kairos_unified_flow import mode
            deliver(pair, sender, path, photo_sender=photo_sender,
                    emit_legacy_plans=mode() != 'LIVE')
        except Exception as exc:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            error_code = getattr(exc, 'sqlite_errorname', 'unknown')
            print(f'[KAIROS_CAPTURE_CHAIN] delivery error pair={pair} '
                  f'type={type(exc).__name__} sqlite={error_code} '
                  f'location={os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}', flush=True)


def submit(pair, sender, path=DEFAULT_PATH, *, photo_sender=None):
    global _WORKER
    if not enabled() or pair not in PAIRS:
        return
    with _QUEUE_LOCK:
        _PENDING.add(pair)
        if _WORKER is None:
            _WORKER = threading.Thread(target=_drain, args=(sender, path, photo_sender), daemon=True)
            _WORKER.start()

print('[KAIROS_PLAN_LIFECYCLE] mode=2 scope=ARMED_PRIMARY_LUDO_FVG context_changes=WARN price_and_data_safeguards=UNCHANGED',flush=True)
