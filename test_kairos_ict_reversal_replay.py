"""Causal replay checks for the same long/short ICT sequence."""

import unittest

from kairos_ict_reversal_replay import DURATIONS, replay_episode


def example(tf, direction):
    duration = DURATIONS[tf]
    prices = [(101, 102, 100, 101.4)] * 22 + [
        (101, 101.2, 98, 100),       # Raid and reclaim.
        (100.5, 105, 100.4, 104.9), # Structure break.
        (105, 106, 103, 105.5),     # FVG confirmation.
        (104, 104.5, 102, 103),     # First prospective retest.
    ]
    if direction == "SHORT":
        prices = [(200-o, 200-l, 200-h, 200-c) for o, h, l, c in prices]
    candles = [dict(t=i * duration, o=o, h=h, l=l, c=c)
               for i, (o, h, l, c) in enumerate(prices)]
    zone = (dict(tf="H1", bottom=97, top=101, known_ts=0) if direction == "LONG"
            else dict(tf="H4", bottom=99, top=103, known_ts=0))
    liquidity = (dict(side="LOW", price=99, known_ts=0) if direction == "LONG"
                 else dict(side="HIGH", price=101, known_ts=0))
    return candles, duration, dict(zone=zone, liquidity=liquidity, direction=direction)


class ReversalReplayTest(unittest.TestCase):
    def test_long_and_short_on_each_timeframe(self):
        for tf in DURATIONS:
            for direction in ("LONG", "SHORT"):
                with self.subTest(tf=tf, direction=direction):
                    candles, d, context = example(tf, direction)
                    result = replay_episode({tf: candles}, 26*d, **context)["first"]
                    self.assertEqual(result["tf"], tf)
                    self.assertEqual(result["direction"], direction)
                    self.assertEqual(result["break_ts"], 24*d)
                    self.assertEqual(result["ready_ts"], 25*d)
                    self.assertEqual(result["retest_ts"], 26*d)

    def test_fvg_requires_third_close_and_later_retest(self):
        candles, d, context = example("M5", "LONG")
        replay = lambda cutoff: replay_episode({"M5": candles}, cutoff, **context)["first"]
        self.assertIsNone(replay(24*d))
        self.assertEqual(replay(25*d)["status"], "AWAITING_RETEST")
        self.assertEqual(replay(26*d)["status"], "RETEST_OBSERVED")

    def test_touch_and_break_without_liquidity_raid(self):
        candles, d, context = example("M5", "LONG")
        context["liquidity"]["price"] = 97
        self.assertIsNone(replay_episode({"M5": candles}, 26*d, **context)["first"])

    def test_broken_protection_on_retest_bar(self):
        candles, d, context = example("M5", "LONG")
        candles[-1]["l"] = 97
        result = replay_episode({"M5": candles}, 26*d, **context)["first"]
        self.assertEqual(result["status"], "INVALIDATED")
        self.assertNotIn("retest_ts", result)

    def test_earlier_retest_versus_m15(self):
        m5, _, context = example("M5", "LONG")
        m15, d, _ = example("M15", "LONG")
        result = replay_episode({"M5": m5, "M15": m15}, 26*d, **context)
        self.assertEqual(result["first"]["tf"], "M5")
        self.assertTrue(result["retested_before_m15"])


if __name__ == "__main__":
    unittest.main()
