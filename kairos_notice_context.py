"""Unified notification context; no trading decisions or signal suppression."""
import copy
import hashlib
import html
import json
import math
import time

from kairos_alert_presentation import price,stamp,_pages,format_chain_events

REACTIONS={'REJECTION_RECLAIM':'rejeição / recuperação',
           'ACCEPTANCE_CONTINUATION':'aceitação / continuação',
           'UNRESOLVED_REACTION':'ainda indefinida'}


D1_MS = 86_400_000


def daily_bias_context(rows, cutoff):
    """Read closed daily candles and keep exact feed prices in the audit."""
    from decimal import Decimal, InvalidOperation

    closed = {r['t']: r for r in rows if r['t'] + D1_MS <= cutoff}
    times = sorted(closed)
    if len(times) < 3 or times[-1] + 2 * D1_MS <= cutoff:
        return None
    if times[-3:] != [times[-1] - 2 * D1_MS, times[-1] - D1_MS, times[-1]]:
        return None
    try:
        bars = [(t, *(Decimal(str(closed[t][k])) for k in ('o', 'h', 'l', 'c')))
                for t in times]
    except (InvalidOperation, KeyError, ValueError):
        return None
    if any(not all(p.is_finite() for p in values) for _, *values in bars):
        return None
    if any(not (0 < lo <= min(op, close) <= max(op, close) <= hi)
           for _, op, hi, lo, close in bars):
        return None
    older, prior, current = bars[-3:]
    ts, _, high, low, close = current
    previous_high, previous_low = prior[2:4]

    def untouched(index, price_index, lower):
        level = bars[index][price_index]
        subsequent = bars[index + 1:]
        return all((row[price_index] >= level if lower else row[price_index] <= level)
                   for row in subsequent)

    lows = sorted({row[3] for i, row in enumerate(bars)
                   if row[3] <= close and untouched(i, 3, True)}, reverse=True)
    highs = sorted({row[2] for i, row in enumerate(bars)
                    if row[2] >= close and untouched(i, 2, False)})
    sweep_high, sweep_low = high > previous_high, low < previous_low
    if close < previous_low:
        evidence, bias, reference = 'FECHOU ABAIXO DA MÍNIMA ANTERIOR', 'VENDEDOR', previous_low
    elif close > previous_high:
        evidence, bias, reference = 'FECHOU ACIMA DA MÁXIMA ANTERIOR', 'COMPRADOR', previous_high
    elif close in (previous_low, previous_high):
        evidence, bias, reference = 'FECHOU NO EXTREMO ANTERIOR', 'INDEFINIDO', close
    elif sweep_high and sweep_low:
        evidence, bias, reference = 'VARREU OS DOIS EXTREMOS E FECHOU DENTRO', 'INDEFINIDO', None
    elif sweep_high or sweep_low:
        evidence, bias, reference = ('VARREU A MÁXIMA' if sweep_high else 'VARREU A MÍNIMA'), 'INDEFINIDO', None
    else:
        evidence, bias, reference = 'FECHOU DENTRO DA FAIXA ANTERIOR', 'INDEFINIDO', None
    return dict(bias=bias, evidence=evidence, close_ts=ts + D1_MS, close=str(close),
                reference=str(reference) if reference is not None else None,
                distance=str(abs(close - reference)) if reference is not None else None,
                bars=[[t, *map(str, values)] for t, *values in (older, prior, current)],
                lows=list(map(str, lows[:2])), highs=list(map(str, highs[:2])))


def _closed_zone_changes(zones, candle_open):
    changes = []
    for zone in zones:
        if zone.get('flip_ts') == candle_open and zone.get('mother_fvg_id'):
            action = 'inversão confirmada'
        elif (zone.get('invalidated_ts') == candle_open
              and zone.get('state') == 'INVALIDADA'
              and 'EVICTION' not in (zone.get('invalidation_basis') or '')):
            action = 'invalidado'
        else:
            continue
        changes.append(dict(kind=zone['tipo'], bottom=zone['bottom'],
                            top=zone['top'], action=action))
    return changes


def closed_market_updates(tf_map, since, cutoff, engine=None):
    """Report one new native close per timeframe."""
    from kairos_htf_fvg_alerts import formation_close

    if since >= cutoff:
        return []
    updates = []
    for tf in ('W1', 'D1', 'H4', 'H1'):
        rows = sorted((row for row in tf_map.get(tf, [])
                       if formation_close({'created_ts': row['t']}, tf) <= cutoff),
                      key=lambda row: row['t'])
        if len(rows) < 2:
            continue
        previous, current = rows[-2:]
        closed = formation_close({'created_ts': current['t']}, tf)
        if closed <= since or formation_close({'created_ts': previous['t']}, tf) != current['t']:
            continue
        changes = []
        if engine is not None:
            zones = engine._kairos_fvg_states(rows) + engine._kairos_order_blocks_map(rows)
            changes = _closed_zone_changes(zones, current['t'])
        updates.append(dict(tf=tf, close_ts=closed, close=current['c'],
                            previous_high=previous['h'], previous_low=previous['l'],
                            took_high=current['h'] > previous['h'],
                            took_low=current['l'] < previous['l'], zones=changes))
    return updates


def _market_close_page(pair, event):
    lines = [f'KAIROS | {pair} · FECHO DE VELA']
    for row in event['updates']:
        close, high, low = row['close'], row['previous_high'], row['previous_low']
        position = ('fechou acima da máxima anterior' if close > high else
                    'fechou abaixo da mínima anterior' if close < low else
                    'fechou dentro da faixa anterior')
        touches = []
        if row['took_high']:
            touches.append(f'máxima {price(high)} ultrapassada')
        if row['took_low']:
            touches.append(f'mínima {price(low)} ultrapassada')
        evidence = ' · ' + ' · '.join(touches) if touches else ''
        lines.append(f'{row["tf"]} {stamp(row["close_ts"])} Portugal · {price(close)} · {position}{evidence}')
        for zone in row.get('zones', []):
            lines.append(f'{zone["kind"]} {price(zone["bottom"])}–{price(zone["top"])} · {zone["action"]}')
    return html.escape('\n'.join(lines))


def _valid_radar(r,cutoff):
    ts=r.get('timestamp')
    return (isinstance(ts,(int,float)) and math.isfinite(ts) and ts<=cutoff
            and isinstance(r.get('level'),(int,float)) and math.isfinite(r['level']))


def context_snapshot(previous,state,radars,cutoff):
    if cutoff<(previous or {}).get('asof_ts',0):return copy.deepcopy(previous)
    result=copy.deepcopy(previous or {})
    result['asof_ts']=cutoff
    liquidity=result.setdefault('liquidity',{})
    for tf in ('M15','M5'):liquidity.pop(tf,None)
    candidates=[copy.deepcopy(r) for r in radars if _valid_radar(r,cutoff)]
    for rec in state.get('captures',{}).values():
        c=rec['capture'];rx=rec.get('reaction') or {}
        if c.get('origin_kind')=='HTF_FVG_TOUCH' or c.get('liquidity_tf') in ('M15','M5') or rec.get('history_lost'):continue
        candidates.append(dict(timestamp=rx.get('confirmed_ts') or c.get('native_capture_confirm_ts'),
            capture_confirm_ts=c.get('native_capture_confirm_ts'),liquidity_tf=c.get('liquidity_tf'),
            liquidity_type=c.get('liquidity_type'),level=c.get('nivel'),
            reaction=rx.get('state','UNRESOLVED_REACTION')))
    for r in candidates:
        if not _valid_radar(r,cutoff):continue
        tf=r.get('liquidity_tf') or 'HTF'
        if r['timestamp']>liquidity.get(tf,{}).get('timestamp',-1):liquidity[tf]=r
    if 'captures' in state:
        pois={}
        for cid,rec in state['captures'].items():
            c=rec['capture']
            if (c.get('origin_kind')!='HTF_FVG_TOUCH' or rec.get('origin_invalidated')
                    or rec.get('history_lost')):continue
            loc=c.get('htf_location') or {};known=c.get('native_capture_confirm_ts')
            if known is None or known>cutoff:continue
            key=(loc.get('tf'),loc.get('zone_id') or (loc.get('bottom'),loc.get('top')))
            if key not in pois or known>pois[key]['touch_confirm_ts']:
                pois[key]=dict(tf=loc.get('tf'),bottom=loc.get('bottom'),top=loc.get('top'),
                    zone_id=loc.get('zone_id'),touch_confirm_ts=known,capture_id=cid)
        result['pois']=list(pois.values())
    result.setdefault('pois',[])
    return result


def radar_notice(pair,r,cutoff,policy):
    key='UNIFIED_RADAR:'+pair+':'+str(r['key'])
    return dict(key=key,pair=pair,stage='RADAR_CONTEXT',observed_ts=cutoff,
        causal_policy_version=policy,capture_id=hashlib.sha256(key.encode()).hexdigest()[:20],
        radar_event=copy.deepcopy(r),fill_assumed=False,entry_authorized=False)


def update_groups(groups):
    """One envelope per pair/M5 update, with independent plan sections inside."""
    batches=[];index={}
    for group in groups:
        e=group['events'][0]
        key=(e['pair'],e['observed_ts']//300000)
        if key not in index:
            index[key]=dict(seqs=[],groups=[]);batches.append(index[key])
        index[key]['seqs'].extend(group['seqs']);index[key]['groups'].append(group)
    for batch in batches:batch['seqs'].sort()
    return batches


def _liquidity_lines(r):
    lines=[f"💧 {r.get('liquidity_tf')} {r.get('liquidity_type')}: {price(r.get('level'))}",
        f"Reação: {REACTIONS.get(r.get('reaction'),'a confirmar')} | confirmação {stamp(r.get('timestamp'))} Portugal.",
        f"Captura confirmada: {stamp(r.get('capture_confirm_ts'))} Portugal."]
    typ=str(r.get('liquidity_type') or '')
    high='HIGH' in typ or typ in ('PDH','PWH','PMH','EQH')
    low='LOW' in typ or typ in ('PDL','PWL','PML','EQL')
    if (high or low) and r.get('reaction') in ('REJECTION_RECLAIM','ACCEPTANCE_CONTINUATION'):
        up=low if r['reaction']=='REJECTION_RECLAIM' else high
        if r['reaction']=='ACCEPTANCE_CONTINUATION':
            lines.append('Contexto de continuação: '+('LONG' if up else 'SHORT')+'; não autoriza plano de entrada por esta captura.')
        else:
            lines.append('Hipótese da reação: '+('LONG' if up else 'SHORT')+'; aguardar autorização estrutural.')
    context=r.get('context') or {};arrow={'alta':'↑','baixa':'↓','neutro':'→'}
    if context:lines.append('Contexto na confirmação: '+' | '.join(f"{tf} {arrow.get(context[tf],'→')}" for tf in ('MN','W1','D1','H4','H1') if tf in context))
    if r.get('capture_evidence_tf')=='D1':lines.append('Evidência diária; instante intradiário da captura não determinado.')
    if r.get('context_only'):lines.append('Referência de contexto HTF; não autoriza entrada sozinha.')
    return lines


def _format_context_update(pair,groups,context,now_ts=None):
    events=[e for g in groups for e in g['events']]
    observed=max(e['observed_ts'] for e in events)
    lines=[f"Atualização registada: {stamp(observed)} Portugal.",
           'Referências e planos abaixo não constituem automaticamente uma única cadeia.']
    if context.get('liquidity'):
        lines+=['','CONTEXTO DE LIQUIDEZ — última confirmação por timeframe']
        for tf,r in sorted(context['liquidity'].items(),key=lambda p:(-p[1]['timestamp'],p[0])):
            lines+=_liquidity_lines(r)
    if context.get('pois'):
        lines+=['','POIs HTF EM ACOMPANHAMENTO — origens distintas da liquidez']
        for p in sorted(context['pois'],key=lambda p:(-p['touch_confirm_ts'],str(p['tf']))):
            lines.append(f"📦 FVG {p['tf']}: {price(p['bottom'])}–{price(p['top'])} | toque {stamp(p['touch_confirm_ts'])} Portugal; sem captura de liquidez presumida.")
    lines+=['','ATUALIZAÇÕES DESTE CICLO']
    operational=False
    for group in groups:
        contextual=[e for e in group['events'] if e['stage'] in ('RADAR_CONTEXT','CAPTURA','POI_HTF_TOCADO')]
        if contextual:
            for e in contextual:
                if e['stage']=='RADAR_CONTEXT':
                    r=e['radar_event'];lines+=_liquidity_lines(r)
                else:
                    c=e['capture'];loc=c.get('htf_location') or {}
                    if e['stage']=='POI_HTF_TOCADO':
                        lines.append(f"📦 Novo toque FVG {loc.get('tf')}: {price(loc.get('bottom'))}–{price(loc.get('top'))} | {stamp(c.get('native_capture_confirm_ts'))} Portugal | origem {e['capture_id'][:8]}.")
                    else:
                        lines.append(f"💧 Captura {c.get('liquidity_tf')} {c.get('liquidity_type')} @ {price(c.get('nivel'))} | {stamp(c.get('native_capture_confirm_ts'))} Portugal | origem {e['capture_id'][:8]}.")
        else:
            operational=True
            lines+=['','SEQUÊNCIA INDEPENDENTE']
            for page in format_chain_events(group['events'],now_ts=now_ts):
                plain=html.unescape(page.replace('<b>','').replace('</b>',''))
                lines += [line for line in plain.splitlines() if line!='DEMO / MANUAL · execução não comprovada.']
    if not operational:
        lines+=['','AGORA: verificar reação e primeira quebra M5 válida; a confirmação M15 e o plano causal continuam a ser acompanhados separadamente.',
                'SEM TRADE por captura ou toque isolado.']
    if context.get('asof_ts') is not None:
        lines.append(f"Contexto guardado até {stamp(context['asof_ts'])} Portugal; cada referência conserva a sua hora.")
    return _pages(lines,f'KAIROS | {pair} | ATUALIZAÇÃO')


_READY_STAGES = {'M15_ARMADO', 'M5_ARMADO'}


def _entry_key(e):
    p=e.get('plan_details') or {}
    parent=e.get('parent_zone') or p.get('parent_zone') or {}
    # Presentation grouping only: never join different structural plans.
    return json.dumps([e.get('pair'),e.get('direction'),e.get('break_ts'),e.get('observed_ts'),
        parent, e.get('invalidation',p.get('invalidation'))],sort_keys=True)



def format_entry_notice(events,now_ts=None):
    """Render existing ready events; never authorize or execute an order."""
    e=next((x for x in events if x['stage']=='M15_ARMADO'),events[-1])
    now_ts=int(time.time()*1000) if now_ts is None else now_ts
    side=e.get('direction')
    if side not in ('LONG','SHORT'):
        return format_chain_events(events,now_ts=now_ts)
    p=e.get('plan_details') or {};br=p.get('m15_break') or {}
    parent=e.get('parent_zone') or p.get('parent_zone')
    zone=parent or e.get('zone') or p.get('m5_zone')
    if not zone or zone.get('bottom') is None or zone.get('top') is None:
        return format_chain_events(events,now_ts=now_ts)
    trade='🟢 COMPRA' if side=='LONG' else '🔴 VENDA'
    # Strength is classification metadata, independent of plan authorization.
    from kairos_m15_primary import notice_is_strong
    fire=' 🔥' if notice_is_strong(e) else ''
    kind=br.get('kind') or e.get('kind') or 'Quebra'
    from kairos_notice_brief import break_reference, plan_ref
    new_plan=any(x['stage']=='M15_ARMADO' for x in events)
    role='🆕 NOVO PLANO' if new_plan else '🔍 REFINAMENTO DO MESMO PLANO'
    lines=[f"{trade} · {e['pair']} · M15",'🔖 Plano: '+plan_ref(e),role,f"{kind} LUDO{fire} · confirmado por fechamento",
           f"🕐 Quebra: {stamp(e.get('break_ts') or br.get('close_ts'))} Portugal"]
    if br.get("level") is not None:
        middle = (zone.get('source_mid') or {}).get('t')
        fvg_label = ('FVG formado na quebra' if middle is not None and middle == br.get('open_ts')
                     else 'FVG confirmado na perna do deslocamento')
        lines.append(f"Por que gerou? {kind} M15 além de {price(br['level'])}; {fvg_label}.")
    if first := e.get('first_intention'):
        lines.append(f"Primeira intenção: {first['tf']} · {stamp(first['close_ts'])} Portugal"
                     f" · nível {price(first['level'])}")
    h1_side = e.get('h1_context')
    if h1_side in ('UP', 'DOWN') and h1_side != ('UP' if side == 'LONG' else 'DOWN'):
        lines.append('⚠️ Contexto: estrutura H1 em sentido contrário.')
    if ref := break_reference(e):
        lines.append("🔗 Quebra de referência: "+ref)
    origins=set()
    for source in events:
        c=source.get('capture') or {};loc=c.get('htf_location') or {}
        if c.get('origin_kind')=='HTF_FVG_TOUCH':
            zone_label = 'IFVG' if loc.get('tipo') in ('IFVG_bullish', 'IFVG_bearish') else 'FVG'
            text=f"📦 Origem: toque {zone_label} {loc.get('tf')} {price(loc.get('bottom'))}–{price(loc.get('top'))}"
        else:
            typ=str(c.get('liquidity_type') or 'liquidez').replace('LUDO_SWING_LOW','fundo Ludo').replace('LUDO_SWING_HIGH','topo Ludo')
            text=f"💧 Captura: {c.get('liquidity_tf')} {typ} @ {price(c.get('nivel'))}"
        text+=f" · {stamp(c.get('native_capture_confirm_ts'))}"
        reaction = source.get('reaction') or {}
        reaction_ts = reaction.get('confirmed_ts')
        if reaction_ts is not None:
            label = REACTIONS.get(reaction.get('state'), 'confirmada')
            text += f" | Reação ({label}): {stamp(reaction_ts)} Portugal"
        if text not in origins:lines.append(text);origins.add(text)
    tf='M15' if parent else e.get('zone_tf','M5')
    lines.append(f"📍 Zona de entrada {tf}: {price(zone['bottom'])}–{price(zone['top'])}")
    refinements=set()
    for source in events:
        z=source.get('zone')
        if source['stage']=='M5_ARMADO' and source.get('zone_tf','M5')=='M5' and z:
            refinements.add(f"🔍 M5 opcional: {price(z['bottom'])}–{price(z['top'])}")
    lines.extend(sorted(refinements))
    extreme=e.get('invalidation',p.get('invalidation'))
    if extreme is not None:
        label='fundo' if side=='LONG' else 'topo'
        lines.append(f"🛑 Referência de proteção ({label}): {price(extreme)} · stop exato não calculado")
    else:lines.append('🛑 Proteção: não informada · stop não calculado')
    lines += [f"🕐 Plano disponível: {stamp(max(x['observed_ts'] for x in events))} Portugal",
              ('⏳ Aguardar retorno à zona para a ordem limite manual.' if new_plan else
               'Refinamento opcional do plano original; não é um novo sinal.'),
              'O Kairos não coloca ordens nem confirma execução na Bybit.']
    if now_ts is not None and now_ts-max(x['observed_ts'] for x in events)>900000:
        lines.append('⚠️ Aviso atrasado: confirmar validade atual antes de agir.')
    return _pages(lines,'🎯 KAIROS | PREPARAR ORDEM LIMITE' if new_plan else '🔍 KAIROS | REFINAMENTO DO MESMO PLANO')


_H4_SWING_SIDES = {
    'SWING_HIGH': ('Swing high', 'buy-side'),
    'LUDO_SWING_HIGH': ('Swing high', 'buy-side'),
    'SWING_LOW': ('Swing low', 'sell-side'),
    'LUDO_SWING_LOW': ('Swing low', 'sell-side'),
}


def is_h4_swing_capture(event):
    capture = event.get('capture') or {}
    return (event.get('stage') == 'CAPTURA' and capture.get('liquidity_tf') == 'H4'
            and capture.get('liquidity_type') in _H4_SWING_SIDES
            and capture.get('nivel') is not None)


def _h4_swing_capture_page(pair, event):
    capture = event['capture']
    swing, side = _H4_SWING_SIDES[capture['liquidity_type']]
    return '\n'.join((
        '💧 KAIROS | CAPTURA DE LIQUIDEZ H4',
        f'{pair} · {swing} · {side} @ {price(capture["nivel"])}',
        f'Confirmado: {stamp(capture.get("native_capture_confirm_ts"))} Portugal',
        f'Origem: {event["capture_id"][:8]} · aguardar reação e quebra M15',
        'CONTEXTO · SEM TRADE',
    ))


def _compact_brief_pages(groups, now_ts, daily):
    from kairos_alert_presentation import _facts
    from kairos_notice_brief import brief_groups, format_event_group

    attention = {}
    sections = []
    for events in brief_groups(groups):
        if all(e['stage'] == 'PLANO_EM_ATENCAO' and e.get('context_reasons') for e in events):
            for event in events:
                parent, zone, _ = _facts(event)
                zone = parent or zone or {}
                key = (event['pair'], event.get('direction'), event['observed_ts'] // 300000,
                       zone.get('bottom'), zone.get('top'),
                       json.dumps(event['context_reasons'], sort_keys=True))
                if key[3] is None or key[4] is None:
                    sections.append([event])
                else:
                    if key not in attention:
                        attention[key] = []
                        sections.append(attention[key])
                    attention[key].append(event)
        else:
            sections.append(events)

    contextual = {'CAPTURA', 'RADAR_CONTEXT', 'POI_HTF_TOCADO', 'RANGE_MODEL'}
    def is_context(events):
        return all(event['stage'] in contextual for event in events)

    if sum(is_context(events) for events in sections) <= 1:
        return [page for events in sections for page in format_event_group(events, now_ts, daily=daily)]

    pages, context_lines = [], []
    for events in sections:
        formatted = format_event_group(events, now_ts, daily=daily)
        if is_context(events):
            context_lines.append(formatted)
        else:
            pages.extend(formatted)
    if context_lines:
        lines = []
        for formatted in context_lines:
            if lines:
                lines.append('')
            for page in formatted:
                plain = html.unescape(page.replace('<b>', '').replace('</b>', ''))
                lines.extend(line for line in plain.splitlines()
                             if line != 'DEMO / MANUAL · execução não comprovada.'
                             and not line.startswith('Parte '))
        pages.extend(_pages(lines, f'👀 KAIROS | {groups[0]["events"][0]["pair"]} · CONTEXTO'))
    return pages


def format_pair_update(pair,groups,context,now_ts=None,*,with_cards=False):
    # Ready plans get their own short message, outside the context envelope.
    captures = {}
    closes = {}
    remaining = []
    for group in groups:
        rest = []
        for event in group['events']:
            if event['stage'] == 'MARKET_CLOSE':
                closes.setdefault(event['capture_id'], event)
            elif is_h4_swing_capture(event):
                captures.setdefault(event['capture_id'], event)
            else:
                rest.append(event)
        if rest:
            remaining.append(dict(group, events=rest))
    pages = [_market_close_page(pair, event) for event in closes.values()]
    pages.extend(_h4_swing_capture_page(pair, event) for event in captures.values())
    groups = remaining
    entries={};others=[]
    from kairos_notice_brief import plan_ref
    # A catch-up scan can contain an earlier context warning and a later
    # confirmed terminal for the same frozen plan. Keep both audit receipts,
    # but never present the already-closed plan as currently maintained.
    closed_refs={plan_ref(e) for g in groups for e in g['events']
                 if e['stage'] in ('PLANO_INVALIDADO','TOQUE_E_INVALIDACAO')}
    terminal={_entry_key(e)
              for g in groups for e in g['events']
              if e['stage'] in ('PLANO_INVALIDADO','TOQUE_E_INVALIDACAO','RETESTE_OBSERVADO')}
    for group in groups:
        ready=[e for e in group['events'] if e['stage'] in _READY_STAGES and e.get('primary_policy')]
        rest=[e for e in group['events'] if e not in ready
              and not (e['stage']=='PLANO_EM_ATENCAO' and plan_ref(e) in closed_refs)
              and not (e['stage']=='M15_QUEBRA' and any(
                  e.get('break_ts')==r.get('break_ts') and e.get('direction')==r.get('direction')
                  for r in ready))]
        for e in ready:
            if _entry_key(e) not in terminal:
                entries.setdefault(_entry_key(e),[]).append(e)
        if rest:others.append(dict(group,events=rest))
    daily = context.get('daily_bias')
    if not entries:
        pages.extend(_compact_brief_pages(others or groups, now_ts, daily))
        return pages
    for events in entries.values():
        text_pages = format_entry_notice(events, now_ts)
        card = None
        if with_cards:
            from kairos_trade_card import m15_page
            card = m15_page(events, context.get('m15_chart'), text_pages)
        pages.extend([card] if card else text_pages)
    if others:
        pages.extend(_compact_brief_pages(others, now_ts, daily))
    return pages
