from pathlib import Path

SCALP_MARK = '# KAIROS_HTF_FVG_ALERTS_V1'
APP_MARK = '# KAIROS_HTF_FVG_TELEGRAM_V1'


def patch_scalp_source(source):
    if SCALP_MARK in source:
        return source
    anchor = "    signals=[value['signal_snapshot'] for value in phase_state.values() if value.get('signal_snapshot')]\n"
    if anchor not in source:
        raise RuntimeError('FVG scan anchor missing')
    block = """    # KAIROS_HTF_FVG_ALERTS_V1\n    # Presentation-only event export. Reuses the exact native Lux FVG detector\n    # on already-fetched CLOSED candles; no new detector, fetch, gate or signal math.\n    from kairos_htf_fvg_alerts import build_touch_events\n    _fvg_maps={}\n    _fvg_detector=globals().get('_kairos_fvg_states')\n    for _tf in ('MN','W1','D1','H4','H1'):\n        _fvg_maps[_tf]={'zones':_fvg_detector(tf_map.get(_tf) or []) if callable(_fvg_detector) else []}\n    _m5_touch=(tf_map.get('M5') or [])[-1] if (tf_map.get('M5') or []) else None\n    _m5_touch_close=_kairos_candle_close_ts(_m5_touch['t'],'5') if _m5_touch else None\n    htf_fvg_touch_events=(build_touch_events(_fvg_maps,_m5_touch,_m5_touch_close,m5_candles=tf_map.get('M5') or [])\n                          if _m5_touch and _m5_touch_close is not None else [])\n\n"""
    source = source.replace(anchor, block + anchor, 1)
    ret_anchor = "            'radar_captures':_kairos_capture_radar_events(r,tf_map,cutoff),\n"
    if ret_anchor not in source:
        raise RuntimeError('FVG return anchor missing')
    source = source.replace(ret_anchor, ret_anchor + "            'htf_fvg_touch_events':htf_fvg_touch_events,\n", 1)
    compile(source, 'scalp_engine.py', 'exec')
    return source


def patch_app_source(source):
    if APP_MARK in source:
        return source
    anchor = "_KAIROS_SETUP_SEEN={pair:set() for pair in _KAIROS_LIVE_PAIRS}\n"
    if anchor not in source:
        raise RuntimeError('FVG Telegram anchor missing')
    block = r'''# KAIROS_HTF_FVG_TELEGRAM_V1

def _kairos_deliver_fvg_once(pair, event, message):
    """Persist one alert per real HTF FVG zone; never changes trading state."""
    missing = None
    if event.get('notice_kind') == 'FAST_FLOW_FVG':
        from kairos_fast_flow_watch import scalp_plan_requirements
        missing = (scalp_plan_requirements(event) if event.get('tf') in ('M1', 'M5')
                   else ['confirmação M15 já avaliada pelo motor principal'])
    try:
        with sqlite3.connect(DB_FILE, timeout=15) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS kairos_fvg_delivery (pair TEXT NOT NULL, event_key TEXT NOT NULL, touch_ts INTEGER NOT NULL, status TEXT NOT NULL, PRIMARY KEY (pair,event_key))")
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT status FROM kairos_fvg_delivery WHERE pair=? AND event_key=?', (pair,event['key'])).fetchone()
            if row and row[0] in ('DELIVERED','PRE_BOOT_BASELINE','CONTEXT_ONLY','STALE'):
                return True
            touch_ts=int(event.get('confirmation_close_ts') or event['touch_close_ts'])
            age = None
            if event.get('notice_kind') == 'UNIFIED_FLOW':
                from kairos_unified_flow import MAX_SEND_AGE_MS, delivery_age_ms
                age = delivery_age_ms(event, int(time.time() * 1000))
            if age is not None and age > MAX_SEND_AGE_MS:
                conn.execute(
                    "INSERT OR REPLACE INTO kairos_fvg_delivery VALUES (?,?,?,?)",
                    (pair, event['key'], touch_ts, 'STALE'),
                )
                status = 'STALE'
            elif not row and touch_ts < _KAIROS_LIVE_STARTED_TS:
                conn.execute('INSERT INTO kairos_fvg_delivery VALUES (?,?,?,?)', (pair,event['key'],touch_ts,'PRE_BOOT_BASELINE'))
                status='PRE_BOOT_BASELINE'
            else:
                if not row:
                    conn.execute('INSERT INTO kairos_fvg_delivery VALUES (?,?,?,?)', (pair,event['key'],touch_ts,'PENDING'))
                status = 'CONTEXT_ONLY' if missing else 'DELIVERED'
                if not missing:
                    chart = event.get('_chart_candles')
                    if chart:
                        import kairos_trade_card
                        message = kairos_trade_card.caption(pair, event)
                        try:
                            png = kairos_trade_card.render(pair, event, chart)
                        except Exception as exc:
                            print(f'[KAIROS_CARD] render error: {type(exc).__name__}', flush=True)
                            png = None
                        sent = send_telegram_photo(message, png) if png else send_telegram(message)
                    else:
                        sent = send_telegram(message)
                    if not sent:
                        return False
                conn.execute("UPDATE kairos_fvg_delivery SET status=? WHERE pair=? AND event_key=?",
                             (status, pair, event['key']))
        bottom = event.get('fvg_bottom', event.get('bottom'))
        top = event.get('fvg_top', event.get('top'))
        detail = ''
        if missing is not None:
            detail = (f" scalp_plan={not missing} missing={missing!r}"
                      f" break_level={event.get('fvg_break_level', event.get('level'))}"
                      f" ready_ts={event.get('confirmation_close_ts')} stop={event.get('protection')}")
        if event.get('notice_kind') == 'UNIFIED_FLOW':
            detail += (f" sequence={event['sequence_id']} break_level={event['break_level']}"
                       f" stop={event.get('protection')} stop_origin_ts={event.get('protection_origin_ts')}"
                       f" age_ms={age}")
        print(f"[KAIROS_FVG] {status} pair={pair} tf={event.get('tf')} type={event.get('tipo')} zone={bottom}-{top} touch_ts={event.get('touch_close_ts')}{detail}", flush=True)
        return True
    except Exception as exc:
        print(f"[KAIROS_FVG] delivery/storage error pair={pair}: {exc}", flush=True)
        return False


def _kairos_send_fvg_events(pair, result, cutoff):
    """Separate FVG context stream. FVG is never treated as liquidity or entry."""
    from kairos_htf_fvg_alerts import format_fvg_touch_message
    delivered=True
    for event in list(result.get('htf_fvg_touch_events') or [])+list(result.get('htf_fvg_structure_events') or []):
        ts=event.get('confirmation_close_ts') or event.get('touch_close_ts')
        if ts is None or ts > cutoff:
            continue
        candles = (result.get('_fast_chart_candles') or {}).get(event.get('tf'))
        if event.get('notice_kind') == 'FAST_FLOW_FVG' and 'fvg_bottom' in event and candles:
            event = dict(event, _chart_candles=candles)
        msg=format_fvg_touch_message(pair,event)
        if not _kairos_deliver_fvg_once(pair,event,msg):
            delivered=False
    return delivered

'''
    source = source.replace(anchor, block + anchor, 1)
    scan_anchor = "                    delivered = _kairos_send_capture_events(pair, r, cycle_started_ms)\n"
    if scan_anchor not in source:
        raise RuntimeError('FVG scanner delivery anchor missing')
    source = source.replace(scan_anchor, scan_anchor + "                    delivered = _kairos_send_fvg_events(pair, r, cycle_started_ms) and delivered\n", 1)
    compile(source, 'app.py', 'exec')
    return source


def main():
    scalp=Path('scalp_engine.py')
    app=Path('app.py')
    scalp_source=patch_scalp_source(scalp.read_text(encoding='utf-8'))
    app_source=patch_app_source(app.read_text(encoding='utf-8'))
    scalp.write_text(scalp_source,encoding='utf-8')
    app.write_text(app_source,encoding='utf-8')
    print('[KAIROS_HTF_FVG_ALERTS_V1] W1/D1/H4/H1 touch alerts wired; causal math unchanged')


if __name__ == '__main__':
    main()
