"""Regression for a zone notification that looked like an entry in production."""

from kairos_unified_flow import _confirmed_entries, format_notice


MINUTE = 60_000
SEQUENCE = 'db632ef7e2f7bce8'


def test_eth_zone_notice_requires_m15_before_showing_limit(monkeypatch):
    candle_close = 22 * 60 * MINUTE + 20 * MINUTE
    monkeypatch.setattr('kairos_unified_flow._next_liquidity', lambda *args, **kwargs: None)
    zone = {
        'sequence_id': SEQUENCE, 'tipo': 'UNIFIED_ZONE', 'tf': 'M5',
        'direction': 'UP', 'origin': {'tf': 'H1', 'kind': 'FVG_bullish',
                                      'bottom': 1560, 'top': 1565},
        'break_kind': 'BOS', 'break_level': 1576.38, 'break_ts': candle_close - 5 * MINUTE,
        'fvg_bottom': 1575.66, 'fvg_top': 1588.32, 'protection': 1564.69,
        'confirmation_close_ts': candle_close, 'entry_authorized': False,
    }
    text = format_notice('ETHUSD', zone)
    assert 'FVG EM OBSERVAÇÃO' in text
    assert 'Limite' not in text and 'Stop estrutural' not in text
    progress = {
        (SEQUENCE, 'M1'): {'break': candle_close - 9 * MINUTE},
        (SEQUENCE, 'M5'): {'break': zone['break_ts'], 'zone': zone},
    }
    assert not list(_confirmed_entries(progress, [], {}, candle_close, []))

    confirmed = candle_close + 10 * MINUTE
    progress[(SEQUENCE, 'M15')] = {'break': confirmed}
    above_gap = {'t': confirmed - MINUTE, 'h': 1595, 'l': 1590, 'c': 1593}
    entry, = _confirmed_entries(progress, [above_gap], {}, confirmed, [])
    assert entry['entry_authorized'] and entry['sequence_id'] == SEQUENCE
    assert 'Limite' in format_notice('ETHUSD', entry)

    early_retest = {'t': confirmed - MINUTE, 'h': 1595, 'l': 1587, 'c': 1593}
    assert not list(_confirmed_entries(progress, [early_retest], {}, confirmed, []))
