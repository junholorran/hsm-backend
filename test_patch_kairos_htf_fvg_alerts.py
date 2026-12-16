from patch_kairos_htf_fvg_alerts import patch_scalp_source, patch_app_source


def test_scalp_patch_exports_fvg_events_without_extra_fetch_or_signal_gate():
    source = """def _kairos_scan_latest_closed(pair, observed_ts, phase_state):\n    tf_map={}\n    signals=[value['signal_snapshot'] for value in phase_state.values() if value.get('signal_snapshot')]\n    return {\n            'radar_captures':_kairos_capture_radar_events(r,tf_map,cutoff),\n            'sinais_unicos_completos':signals}\n"""
    patched = patch_scalp_source(source)
    assert "globals().get('_kairos_fvg_states')" in patched
    assert "if callable(_fvg_detector) else []" in patched
    assert "_fetch_bybit" not in patched
    assert "'htf_fvg_touch_events':htf_fvg_touch_events" in patched


def test_app_patch_adds_separate_fvg_delivery_without_replacing_liquidity():
    source = """_KAIROS_LIVE_PAIRS=('BTCUSD',)\n_KAIROS_SETUP_SEEN={pair:set() for pair in _KAIROS_LIVE_PAIRS}\ndef loop():\n                    delivered = _kairos_send_capture_events(pair, r, cycle_started_ms)\n                    delivered = _kairos_send_setup_events(pair, r, cycle_started_ms) and delivered\n"""
    patched = patch_app_source(source)
    assert '_kairos_send_capture_events' in patched
    assert '_kairos_send_fvg_events' in patched
    assert 'kairos_fvg_delivery' in patched
    assert 'format_fvg_touch_message' in patched


def test_fast_observation_is_logged_without_sending_and_plan_is_delivered(tmp_path, capsys):
    import sqlite3

    sent = []
    scope = dict(sqlite3=sqlite3, DB_FILE=str(tmp_path / 'alerts.db'),
                 _KAIROS_LIVE_STARTED_TS=0, _KAIROS_LIVE_PAIRS=('BTCUSD',),
                 send_telegram=lambda message: sent.append(message) or True)
    source = (
        '_KAIROS_SETUP_SEEN={pair:set() for pair in _KAIROS_LIVE_PAIRS}\n'
        'def loop():\n'
        '                    delivered = _kairos_send_capture_events(pair, r, cycle_started_ms)\n'
    )
    exec(patch_app_source(source), scope)
    deliver = scope['_kairos_deliver_fvg_once']
    event = dict(key='observation', notice_kind='FAST_FLOW_FVG', tf='M1', direction='UP',
                 confirmation_close_ts=1000, flow={'H1': 'UP'}, fvg_bottom=99, fvg_top=100,
                 fvg_displacement=True, protection=98)
    assert deliver('BTCUSD', event, 'observation')
    assert deliver('BTCUSD', event, 'observation')
    assert sent == []
    assert 'CONTEXT_ONLY' in capsys.readouterr().out

    qualified = dict(event, key='qualified', liquidity={'tf': 'H1', 'tipo': 'SWING_LOW'})
    assert deliver('BTCUSD', qualified, 'plan')
    assert deliver('BTCUSD', qualified, 'plan')
    assert sent == ['plan']


def test_scalp_photo_is_retried_and_only_acknowledged_on_success(tmp_path):
    import sqlite3
    from unittest.mock import Mock

    photo = Mock(side_effect=[False, True])
    text = Mock(return_value=True)
    scope = dict(sqlite3=sqlite3, DB_FILE=str(tmp_path / 'alerts.db'),
                 _KAIROS_LIVE_STARTED_TS=0, _KAIROS_LIVE_PAIRS=('SOLUSD',),
                 send_telegram=text, send_telegram_photo=photo)
    source = (
        '_KAIROS_SETUP_SEEN={pair:set() for pair in _KAIROS_LIVE_PAIRS}\n'
        'def loop():\n'
        '                    delivered = _kairos_send_capture_events(pair, r, cycle_started_ms)\n'
    )
    exec(patch_app_source(source), scope)
    event = dict(key='photo', notice_kind='FAST_FLOW_FVG', tf='M1', direction='DOWN',
                 confirmation_close_ts=180_000, fvg_break_ts=120_000,
                 fvg_break_kind='CHoCH', fvg_break_level=55.68,
                 liquidity={'tf': 'H1', 'tipo': 'SWING_HIGH', 'level': 55.76, 'reclaim_ts': 60_000},
                 fvg_bottom=55.67, fvg_top=55.74, fvg_displacement=True, protection=55.8,
                 _chart_candles=[{'t': 120_000, 'o': 55.67, 'h': 55.67, 'l': 55.61, 'c': 55.63}])
    deliver = scope['_kairos_deliver_fvg_once']
    assert not deliver('SOLUSD', event, 'original')
    assert deliver('SOLUSD', event, 'original')
    assert deliver('SOLUSD', event, 'original')
    assert photo.call_count == 2
    assert photo.call_args.args[1].startswith(b'\x89PNG')
    text.assert_not_called()


def test_first_break_is_delivered_before_fvg_and_deduped_across_paths(tmp_path):
    import sqlite3
    from unittest.mock import Mock

    sender = Mock(return_value=True)
    scope = dict(sqlite3=sqlite3, DB_FILE=str(tmp_path / 'alerts.db'),
                 _KAIROS_LIVE_STARTED_TS=0, _KAIROS_LIVE_PAIRS=('SOLUSD',),
                 send_telegram=sender)
    source = (
        '_KAIROS_SETUP_SEEN={pair:set() for pair in _KAIROS_LIVE_PAIRS}\n'
        'def loop():\n'
        '                    delivered = _kairos_send_capture_events(pair, r, cycle_started_ms)\n'
    )
    exec(patch_app_source(source), scope)
    event = dict(key='shift', notice_kind='FAST_FLOW_FVG', tf='M1', direction='DOWN',
                 confirmation_close_ts=180_000, break_ts=180_000, level=55.68, close=55.67,
                 break_kind='CHoCH', origin=dict(tipo='FVG_bearish', tf='H1', bottom=55.77, top=55.80,
                                                touch_close_ts=120_000))
    deliver = scope['_kairos_send_fvg_events']
    fallback = dict(event, key='same-break-from-other-source', stage='SHIFT')
    assert deliver('SOLUSD', {'htf_fvg_structure_events': [event, fallback]}, 181_000)
    assert sender.call_count == 1
    assert 'PRIMEIRA QUEBRA M1' in sender.call_args.args[0]
    assert 'Aguardar plano e reteste' in sender.call_args.args[0]

    m15 = dict(event, tf='M15')
    assert deliver('SOLUSD', {'htf_fvg_structure_events': [m15]}, 181_000)
    assert sender.call_count == 2 and 'PRIMEIRA QUEBRA M15' in sender.call_args.args[0]
