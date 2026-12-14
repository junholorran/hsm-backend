from unittest import TestCase
from unittest.mock import patch

from kairos_fast_flow_watch import (
    MINUTE, build_events, format_watch, liquidity_notices, live_rejections,
    matching_origin, reaction_liquidity,
)


class FastFlowWatchTest(TestCase):
    def events(self, tf, origin, cutoff, *, aligned=True, h1_against=False):
        duration = MINUTE if tf == "M1" else 5 * MINUTE
        rows = [dict(t=0, o=61, h=62, l=61, c=61.5),
                dict(t=duration, o=61, h=61, l=60, c=60),
                dict(t=2*duration, o=60, h=60.5, l=59, c=60),
                dict(t=3*duration, o=60, h=61.1, l=60, c=60.5)]
        minute = rows if tf == "M1" else [
            dict(t=t, h=62 if t < duration else 60.5, l=60, c=60)
            for t in range(0, cutoff, MINUTE)
        ]
        break_event = dict(open_ts=duration, close_ts=2*duration, kind="CHoCH",
                           side="DOWN", level=61, close=60, opposite_level=62,
                           index=1)
        bars = {"M1": minute, tf: rows,
                **{name: [{"higher": name, "t": 0}] for name in ("W1", "D1", "H4", "H1")}}
        zone = dict(tipo="FVG_bearish", state="TOCADA", ludo_fvg=True,
                    bottom=61, top=63, created_ts=-604800000)
        with patch("kairos_fast_flow_watch.structure_snapshot") as snapshot:
            def snapshot_for(series, period, ts):
                events = [break_event] if series and period == duration and ts >= 2*duration else []
                return {"status": "OK", "events":events,
                        "state": {"direction": "UP" if not aligned or (
                            h1_against and series[0].get("higher") == "H1") else "DOWN"}}
            snapshot.side_effect = snapshot_for
            return build_events({origin: {"zones": [zone]}}, bars, cutoff)

    def test_all_origins_and_both_execution_timeframes(self):
        for origin in ("H1", "H4", "D1", "W1"):
            for tf, duration in (("M1", MINUTE), ("M5", 5 * MINUTE)):
                with self.subTest(origin=origin, tf=tf):
                    events = self.events(tf, origin, 3*duration)
                    self.assertEqual(len(events), 2)
                    self.assertEqual(events[0]["origin"]["tf"], origin)
                    self.assertEqual(events[0]["confirmation_close_ts"], 2*duration)
                    self.assertEqual(events[1]["confirmation_close_ts"], 3*duration)
                    notice = format_watch("BTCUSD", events[0])
                    self.assertIn("Varredura nesta reação por confirmar", notice)
                    self.assertIn("histórico insuficiente", notice)

    def test_no_fvg_until_closed_and_no_fresh_notice_after_retest(self):
        first = self.events("M1", "H4", 2*MINUTE)
        self.assertEqual(len(first), 1)
        self.assertNotIn("fvg_bottom", first[0])
        self.assertEqual(self.events("M1", "H4", 4*MINUTE), first)

    def test_visible_scalp_plan_requires_structural_liquidity_and_causal_displacement(self):
        _, zone = self.events("M1", "H4", 3*MINUTE)
        liquidity = dict(tf="H1", tipo="EQH", level=62, extreme=63, reclaim_ts=MINUTE)
        event = dict(zone, liquidity=liquidity, displacement=False, fvg_displacement=True)
        notice = format_watch("SOLUSD", event)
        self.assertIn("PLANO SCALP M1", notice)
        self.assertIn("Entrada limite de referência 60,5 · stop estrutural 62 · alvo 1R 59", notice)
        self.assertIn("AGUARDAR RETESTE", notice)
        for override in (
            dict(liquidity=dict(liquidity, tf="M15"), origin=None),
            dict(fvg_displacement=False),
        ):
            with self.subTest(override=override):
                context = format_watch("SOLUSD", dict(event, **override))
                self.assertIn("Falta para plano scalp", context)
                self.assertIn("SEM ORDEM", context)
                self.assertNotIn("PLANO SCALP", context)

    def test_htf_origin_qualifies_without_sweep_or_flow_agreement(self):
        for origin in ("H1", "H4", "D1", "W1"):
            with self.subTest(origin=origin):
                _, zone = self.events("M1", origin, 3*MINUTE, aligned=False)
                plan = format_watch("SOLUSD", dict(zone, fvg_displacement=True))
                self.assertIn("PLANO SCALP M1", plan)
                self.assertIn("estrutura H1 em sentido contrário", plan)

    def test_h1_conflict_can_be_reported_from_a_higher_zone(self):
        for origin in ("H4", "D1", "W1"):
            with self.subTest(origin=origin):
                events = self.events("M1", origin, 3*MINUTE, h1_against=True)
                self.assertEqual(len(events), 2)
                self.assertTrue(events[0]["h1_conflict"])
        self.assertEqual(len(self.events("M1", "H1", 3*MINUTE, h1_against=True)), 2)

    def test_later_choch_cannot_reuse_touch_after_a_bos(self):
        zone = dict(tipo="IFVG_bearish", state="IFVG", lux_ifvg=True,
                    bottom=61, top=63, flip_ts=-604800000)
        maps = {"W1": {"zones":[zone]}}
        rows = [dict(t=0, h=64, l=62, c=64), dict(t=MINUTE, h=62, l=61, c=61)]
        reversal = dict(open_ts=4*MINUTE, side="DOWN")
        self.assertIsNotNone(matching_origin(maps, rows, reversal, []))
        bos = dict(open_ts=2*MINUTE, close_ts=3*MINUTE, kind="BOS", side="DOWN")
        self.assertIsNone(matching_origin(maps, rows, reversal, [bos]))
        zone["state"] = "INVALIDADA"
        self.assertIsNone(matching_origin(maps, rows, reversal, []))

    def test_sweep_must_belong_to_this_reaction_and_reclaim_by_the_break(self):
        origin = {"touch_close_ts": 2*MINUTE}
        level = dict(tf="H1", type="EQH", level=62, confirmed_ts=-2*1440*MINUTE)
        event = dict(side="DOWN", close=61, close_ts=3*MINUTE)
        rows = [dict(t=0, h=62, c=61), dict(t=MINUTE, h=63, c=62.5),
                dict(t=2*MINUTE, h=63, c=61), dict(t=3*MINUTE, h=70, c=60)]
        hit = reaction_liquidity(rows, [level], origin, event)
        self.assertEqual(hit["sweep_ts"], 2*MINUTE)
        self.assertEqual(hit["reclaim_ts"], 3*MINUTE)
        self.assertEqual(hit["extreme"], 63)
        self.assertIsNone(reaction_liquidity(rows, [dict(level, captured_ts=-1440*MINUTE)], origin, event))
        self.assertIsNone(reaction_liquidity([dict(rows[0], h=63), *rows[1:]], [level], origin, event))
        self.assertIsNone(reaction_liquidity(rows, [dict(level, confirmed_ts=3*MINUTE)], origin, event))
        self.assertIsNone(reaction_liquidity(rows, [level], origin, dict(event, close=62.5)))

    def test_buy_side_uses_a_swept_low_and_close_back_above(self):
        origin = {"touch_close_ts": 2*MINUTE}
        level = dict(tf="D1", type="PDL", level=62, confirmed_ts=0)
        event = dict(side="UP", close=63, close_ts=2*MINUTE)
        rows = [dict(t=0, l=62, c=63), dict(t=MINUTE, l=61, c=63)]
        hit = reaction_liquidity(rows, [level], origin, event)
        self.assertEqual(hit["sweep_ts"], hit["reclaim_ts"])
        self.assertEqual(hit["extreme"], 61)

    def test_rejection_uses_first_closed_reclaim_and_excludes_consumed_levels(self):
        minute = [
            dict(t=0, o=60, h=63, l=60, c=62.5),
            dict(t=MINUTE, o=62.5, h=64, l=60, c=61),
        ]
        level = dict(tf="H4", type="EQH", level=62, confirmed_ts=0)
        self.assertEqual(list(live_rejections({}, {}, minute[:1], [level], MINUTE)), [])
        outcomes = list(live_rejections({}, {}, minute, [level], 2*MINUTE))
        notice = outcomes[0]["liquidity"]
        self.assertEqual(notice["reclaim_ts"], 2*MINUTE)
        self.assertEqual(notice["reclaim_close"], 61)
        self.assertEqual(notice["sweep_ts"], MINUTE)
        self.assertEqual(notice["extreme"], 64)
        stale = dict(level, confirmed_ts=-10*MINUTE, captured_ts=-10*MINUTE,
                     capture_confirm_ts=-9*MINUTE)
        future = dict(level, confirmed_ts=2*MINUTE)
        self.assertEqual(list(live_rejections({}, {}, minute, [stale, future], 2*MINUTE)), [])

    def test_shift_and_strong_continuation_share_rejection_episode(self):
        minute = [
            dict(t=i*MINUTE, o=60, h=63 if i == 0 else 61, l=59, c=60)
            for i in range(5)
        ]
        events = [
            dict(kind="BOS", side="DOWN", index=1, close_ts=2*MINUTE, level=60, close=59),
            dict(kind="CHoCH", side="DOWN", index=2, close_ts=3*MINUTE, level=59, close=58),
            dict(kind="BOS", side="DOWN", index=3, close_ts=4*MINUTE, level=58, close=57),
            dict(kind="BOS", side="DOWN", index=4, close_ts=5*MINUTE, level=57, close=56),
        ]
        level = dict(tf="H4", type="EQH", level=62, confirmed_ts=0)
        with patch("kairos_fast_flow_watch._metrics", side_effect=lambda rows, i, side, period: {
            "experimental_balanced": i == 4,
        }):
            notices = liquidity_notices({}, {}, minute, [level], {"M1": (minute, events)}, 5*MINUTE)
        self.assertEqual([e["stage"] for e in notices], ["REJECTION", "SHIFT", "CONTINUATION"])
        self.assertEqual([e["confirmation_close_ts"] for e in notices], [MINUTE, 3*MINUTE, 5*MINUTE])
        self.assertEqual(len({e["episode_id"] for e in notices}), 1)
        self.assertEqual(len({e["key"] for e in notices}), 3)
        self.assertIn("CONTINUAÇÃO COM DESLOCAMENTO", format_watch("BTCUSD", notices[-1]))

