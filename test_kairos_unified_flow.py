import unittest
from unittest.mock import patch

import kairos_unified_flow as flow


def candle(t, low=54.7, high=56, close=55):
    return {'t': t, 'o': close, 'h': high, 'l': low, 'c': close}


class UnifiedFlowTest(unittest.TestCase):
    def test_one_h4_origin_can_confirm_first_on_m1_then_m5_and_m15(self):
        minute = flow.MINUTE
        breakout_indices = {minute: 5, 5 * minute: 2, 15 * minute: 2}
        candles = {}
        for tf, duration in flow.BREAK_PERIODS.items():
            rows = [candle(i * duration) for i in range(60 * minute // duration)]
            i = breakout_indices[duration]
            rows[i - 1] = candle((i - 1) * duration, low=53.6, high=54, close=53.9)
            candles[tf] = rows
        candles['M1'][2] = candle(2 * minute, low=52.95, high=54, close=53.5)
        level = {'tf': 'H4', 'type': 'LUDO_SWING_LOW', 'confirmed_ts': 0, 'level': 53.02}

        def snapshot(rows, duration, cutoff, *, include_protected=False):
            self.assertTrue(include_protected)
            index = breakout_indices[duration]
            if len(rows) <= index:
                return {'events': []}
            return {'events': [{
                'kind': 'CHoCH', 'side': 'UP', 'level': 54, 'close': 55,
                'open_ts': index * duration, 'close_ts': (index + 1) * duration,
                'index': index, 'opposite_level': 52.9,
                'protected_level': 53.1, 'protected_origin_ts': (index - 1) * duration,
            }]}

        with patch.object(flow, 'structure_snapshot', side_effect=snapshot), patch.object(
            flow, '_metrics', return_value={'experimental_balanced': True},
        ), patch('kairos_fast_flow_watch._metrics', return_value={'experimental_balanced': True}):
            results = [flow.build_events({}, candles, cutoff * minute, [level])
                       for cutoff in (7, 20, 60)]
            hourly = dict(level, tf='H1', type='H1_LOW')
            self.assertEqual(flow.build_events({}, candles, 7 * minute, [hourly]), [])
        zones = []
        for tf, notices in zip(('M1', 'M5', 'M15'), results):
            zone = next(event for event in notices
                        if event['tf'] == tf and event['tipo'] == 'UNIFIED_ZONE')
            self.assertFalse(zone['entry_authorized'])
            self.assertEqual(zone['origin']['price'], 53.02)
            self.assertEqual(zone['protection'], 53.1)
            self.assertIsNotNone(zone['protection_origin_ts'])
            zones.append(zone)
        self.assertEqual(len({zone['sequence_id'] for zone in zones}), 1)
        self.assertEqual([zone['break_ts'] for zone in zones], [6 * minute, 15 * minute, 45 * minute])
        self.assertIn('Stop estrutural', flow.format_notice('SOLUSD', zones[0]))

    def test_poi_without_a_directional_break_is_context(self):
        origin = {'ts': 10, 'top': 54, 'bottom': 52, 'kind': 'FVG_bearish'}
        event = {'close_ts': 20, 'side': 'UP', 'close': 53}
        self.assertFalse(flow._qualifies(origin, event))
        self.assertTrue(flow._qualifies(origin, dict(event, close=55)))
        self.assertFalse(flow._qualifies(origin, dict(event, close=55, close_ts=10)))

    def test_acceptance_needs_a_retest_that_holds(self):
        minute = flow.MINUTE
        level = {'tf': 'H4', 'type': 'SWING_LOW', 'confirmed_ts': 0, 'level': 53.02}
        rows = [candle(0), candle(minute, low=52.5, high=54, close=52.9),
                candle(2 * minute, low=52.5, high=52.95, close=52.8)]
        self.assertEqual(list(flow._accepted_origins(rows, [level], 3 * minute)), [])
        rows.append(candle(3 * minute, low=52.7, high=53.03, close=52.95))
        origin, = flow._accepted_origins(rows, [level], 4 * minute)
        self.assertTrue(origin['accepted'])
        self.assertEqual(origin['side'], 'DOWN')

    def test_failed_acceptance_expires_and_new_break_requires_its_own_retest(self):
        minute = flow.MINUTE
        level = {'tf': 'H1', 'type': 'LUDO_SWING_HIGH', 'confirmed_ts': 0, 'level': 53.02}
        rows = [candle(0, low=52, high=53, close=52.9),
                candle(minute, low=52.9, high=55, close=54),
                candle(2 * minute, low=53, high=55, close=54),
                candle(3 * minute, low=52.5, high=54, close=52.9),
                candle(4 * minute, low=52.9, high=55, close=54)]
        stale, = flow._accepted_origins(rows, [level], 5 * minute)
        self.assertEqual(stale['expires_ts'], 4 * minute)
        self.assertFalse(flow._qualifies(stale, {'close_ts': 5 * minute, 'side': 'UP', 'close': 54}))
        rows.append(candle(5 * minute, low=53.01, high=54.1, close=53.8))
        _, latest = flow._accepted_origins(rows, [level], 6 * minute)
        self.assertNotEqual(stale['id'], latest['id'])
        self.assertTrue(flow._qualifies(latest, {'close_ts': 7 * minute, 'side': 'UP', 'close': 54}))

    def test_delivery_age_uses_native_confirmation_not_original_capture(self):
        notice = {'confirmation_close_ts': 100000, 'break_ts': 0}
        self.assertLessEqual(flow.delivery_age_ms(notice, 130000), flow.MAX_SEND_AGE_MS)
        self.assertGreater(flow.delivery_age_ms(notice, 760000), flow.MAX_SEND_AGE_MS)

    def test_old_fvg_touch_cannot_hide_recent_interaction(self):
        minute = flow.MINUTE
        cutoff = 500 * minute
        maps = {'H1': {'zones': [{
            'tipo': 'FVG_bearish', 'state': 'ATIVA', 'ludo_fvg': True,
            'created_ts': 120 * minute, 'bottom': 52, 'top': 53,
        }]}}
        rows = [candle(i * minute, low=50, high=51, close=50.5)
                for i in range(500)]
        rows[249] = candle(249 * minute, low=50, high=52.5, close=51)
        rows[489] = candle(489 * minute, low=50, high=52.5, close=51)
        rows[490] = candle(490 * minute, low=50, high=52.5, close=51)
        event = {'side': 'DOWN', 'close': 51, 'close_ts': cutoff}
        hourly = {'H1': [candle(0, low=53), candle(60 * minute),
                         candle(120 * minute, low=50, high=52, close=51)]}
        origins = list(flow._poi_origins(maps, rows, cutoff, hourly))
        self.assertEqual(origins[0]['formation_ts'], (0, 60 * minute, 120 * minute))
        self.assertEqual(list(flow._poi_origins(maps, rows, cutoff, {})), [])
        self.assertEqual(list(flow._poi_origins(maps, rows, cutoff, {'H1': hourly['H1'][::2]})), [])
        consumed = list(rows)
        consumed[300] = candle(300 * minute, low=50, high=53, close=51)
        expired, = flow._poi_origins(maps, consumed, cutoff, hourly)
        self.assertEqual(expired['id'], origins[0]['id'])
        self.assertEqual(expired['expires_ts'], 301 * minute)
        self.assertFalse(flow._qualifies(expired, event))
        hourly['H1'][-1] = dict(hourly['H1'][-1], h=53.1)
        self.assertEqual(list(flow._poi_origins(maps, rows, cutoff, hourly)), [])
        self.assertEqual([o['ts'] for o in origins], [250 * minute, 490 * minute])
        self.assertEqual([o['ts'] for o in origins if flow._qualifies(o, event)], [490 * minute])

    def test_monthly_order_block_only_touches_after_native_close(self):
        import datetime
        utc = datetime.timezone.utc
        minute = flow.MINUTE
        origin = int(datetime.datetime(2026, 11, 1, tzinfo=utc).timestamp() * 1000)
        closed = int(datetime.datetime(2026, 12, 1, tzinfo=utc).timestamp() * 1000)
        maps = {'MN': {'order_blocks': [
            {'tipo': 'OB_bullish', 'state': 'ATIVA', 'bottom': 53, 'top': 54, 'break_ts': origin}
        ]}}
        candles = [candle(closed - minute, low=53),
                   candle(closed, low=53), candle(closed + minute)]
        found, = flow._poi_origins(maps, candles, closed + 2 * minute)
        self.assertEqual(found['tf'], 'MN')
        self.assertEqual(found['ts'], closed + minute)


if __name__ == '__main__':
    unittest.main()

