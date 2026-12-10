from unittest import TestCase
from unittest.mock import patch

from kairos_fast_flow_watch import MINUTE, build_events, matching_origin


class FastFlowWatchTest(TestCase):
    def events(self, tf, origin, cutoff, *, aligned=True, h1_against=False):
        duration = MINUTE if tf == "M1" else 5 * MINUTE
        rows = [dict(t=0, h=62, l=61, c=61.5),
                dict(t=duration, h=61, l=60, c=60),
                dict(t=2*duration, h=60.5, l=59, c=60),
                dict(t=3*duration, h=61.1, l=60, c=60.5)]
        minute = rows if tf == "M1" else [
            dict(t=t, h=62 if t < duration else 60.5, l=60, c=60)
            for t in range(0, cutoff, MINUTE)
        ]
        break_event = dict(open_ts=duration, close_ts=2*duration, kind="CHoCH",
                           side="DOWN", level=61, close=60, opposite_level=62,
                           index=1)
        bars = {"M1": minute, tf: rows,
                **{name: [{"higher": name}] for name in ("W1", "D1", "H4", "H1")}}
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

    def test_no_fvg_until_closed_and_no_fresh_notice_after_retest(self):
        first = self.events("M1", "H4", 2*MINUTE)
        self.assertEqual(len(first), 1)
        self.assertNotIn("fvg_bottom", first[0])
        self.assertEqual(self.events("M1", "H4", 4*MINUTE), first)

    def test_conflicting_flow_blocks_notice(self):
        self.assertEqual(self.events("M1", "H4", 3*MINUTE, aligned=False), [])

    def test_h1_conflict_can_be_reported_from_a_higher_zone(self):
        for origin in ("H4", "D1", "W1"):
            with self.subTest(origin=origin):
                events = self.events("M1", origin, 3*MINUTE, h1_against=True)
                self.assertEqual(len(events), 2)
                self.assertTrue(events[0]["h1_conflict"])
        self.assertEqual(self.events("M1", "H1", 3*MINUTE, h1_against=True), [])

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
