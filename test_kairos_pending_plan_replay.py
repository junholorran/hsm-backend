"""Regression tests for the offline pending-plan assessment."""

import unittest
from datetime import datetime

from kairos_pending_plan_replay import pending_plan_pause


def milliseconds(iso_time):
    return int(datetime.fromisoformat(iso_time).timestamp() * 1000)


class PendingPlanReplayTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(pair="ETHUSD", tf="M1", direction="UP", tipo="UNIFIED_ZONE")
        self.delivered = milliseconds("2026-12-28T20:59:16.067+00:00")
        closed = milliseconds("2026-12-28T21:51:00+00:00")
        self.break_event = dict(
            pair="ETHUSD", tf="M1", direction="DOWN",
            tipo="UNIFIED_STRUCTURE_OBSERVED", sequence_id="64cb54e4890ef3dc",
            break_ts=closed, confirmation_close_ts=closed, break_level=1556.32,
        )

    def assess(self, events, state="pending", cutoff=None):
        return pending_plan_pause(
            self.plan, events, execution_state=state, delivered_ts=self.delivered,
            cutoff_ts=self.break_event["break_ts"] if cutoff is None else cutoff,
        )

    def test_eth_pending_plan_pauses_on_opposing_close(self):
        result = self.assess([self.break_event])
        self.assertEqual(result.break_level, 1556.32)
        self.assertEqual(result.sequence_id, "64cb54e4890ef3dc")

    def test_preserves_filled_closed_and_unverified_plans(self):
        for state in ("filled", "closed", "unknown"):
            with self.subTest(state=state):
                self.assertIsNone(self.assess([self.break_event], state))

    def test_ignores_unrelated_breaks_and_zone_notices(self):
        for mismatched in (
            dict(pair="BTCUSD"), dict(tf="M15"), dict(direction="UP"),
            dict(tipo="UNIFIED_ZONE"),
        ):
            with self.subTest(mismatched=mismatched):
                self.assertIsNone(self.assess([{**self.break_event, **mismatched}]))

    def test_excludes_future_confirmation_and_pre_delivery_break(self):
        closed = self.break_event["break_ts"]
        self.assertIsNone(self.assess([self.break_event], cutoff=closed - 1))
        self.assertIsNone(self.assess([
            {**self.break_event, "confirmation_close_ts": closed + 1}
        ]))
        self.assertIsNone(self.assess([
            {**self.break_event, "break_ts": self.delivered}
        ]))

    def test_first_break_is_stable_under_reorder_and_duplicates(self):
        earlier_ts = self.break_event["break_ts"] - 60_000
        earlier = {
            **self.break_event, "break_ts": earlier_ts,
            "confirmation_close_ts": earlier_ts, "break_level": 1557.0,
        }
        baseline = self.assess([earlier, self.break_event])
        self.assertEqual(baseline.break_level, 1557.0)
        self.assertEqual(self.assess([self.break_event, earlier, earlier]), baseline)


if __name__ == "__main__":
    unittest.main()
