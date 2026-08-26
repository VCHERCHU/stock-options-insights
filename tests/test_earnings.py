"""Tests for the three-state earnings answer.

The branch that matters most is `unknown`. The calendar's coverage thins out
badly with distance, so a ticker being absent is not evidence it has no earnings
before expiry. If a refactor ever turns that absence into "no", Feature #3 will
start clearing trades that have earnings sitting inside them - which is the
failure the feature exists to prevent. These tests are the guard on that.
"""

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, earnings  # noqa: E402


class EarningsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("DB_PATH")
        os.environ["DB_PATH"] = str(Path(self._tmp.name) / "test.db")
        db.init_db()
        self.asof = dt.date(2026, 8, 26)  # a Wednesday

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._prev_db
        self._tmp.cleanup()

    def mark_window_fetched(self, start, end):
        """Pretend every business day in the window was successfully fetched."""
        for day in earnings.business_days(start, end):
            db.record_calendar_fetch(day.isoformat(), 0)


class TestBusinessDays(EarningsTestCase):
    def test_skips_weekend(self):
        # Fri 2026-08-28 -> Tue 2026-09-01 should yield Mon 31st and Tue 1st only.
        days = earnings.business_days(dt.date(2026, 8, 28), dt.date(2026, 9, 1))
        self.assertEqual(
            [d.isoformat() for d in days], ["2026-08-31", "2026-09-01"]
        )

    def test_excludes_start_includes_end(self):
        days = earnings.business_days(dt.date(2026, 8, 26), dt.date(2026, 8, 28))
        self.assertEqual([d.isoformat() for d in days], ["2026-08-27", "2026-08-28"])

    def test_empty_when_end_precedes_start(self):
        self.assertEqual(earnings.business_days(dt.date(2026, 8, 28), dt.date(2026, 8, 26)), [])


class TestFoundEarnings(EarningsTestCase):
    def test_report_before_expiry_is_yes(self):
        db.upsert_earnings("AAPL", "2026-09-03", "nasdaq")
        result = earnings.earnings_status("AAPL", dt.date(2026, 9, 18), self.asof)
        self.assertEqual(result["status"], earnings.YES)
        self.assertIn("2026-09-03", result["dates"])

    def test_report_after_expiry_is_not_yes(self):
        db.upsert_earnings("AAPL", "2026-10-30", "nasdaq")
        result = earnings.earnings_status("AAPL", dt.date(2026, 9, 4), self.asof)
        self.assertNotEqual(result["status"], earnings.YES)

    def test_report_on_asof_itself_is_not_counted(self):
        # Already reported today; it is not "before expiry" for a trade opened now.
        db.upsert_earnings("AAPL", self.asof.isoformat(), "nasdaq")
        result = earnings.earnings_status("AAPL", dt.date(2026, 9, 4), self.asof)
        self.assertNotEqual(result["status"], earnings.YES)

    def test_report_on_expiry_day_counts(self):
        db.upsert_earnings("AAPL", "2026-09-04", "nasdaq")
        result = earnings.earnings_status("AAPL", dt.date(2026, 9, 4), self.asof)
        self.assertEqual(result["status"], earnings.YES)


class TestUnknownBranch(EarningsTestCase):
    """The plan's required case, and the reason this file exists."""

    def test_absent_and_far_out_is_unknown_not_no(self):
        expiry = self.asof + dt.timedelta(days=40)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(
            result["status"],
            earnings.UNKNOWN,
            "40 days out with no calendar entry must be unknown, never 'no' - "
            "the calendar has almost no confirmed dates that far ahead.",
        )
        self.assertIn("does not mean no earnings", result["detail"])

    def test_just_past_dense_horizon_is_unknown(self):
        expiry = self.asof + dt.timedelta(days=earnings.DENSE_HORIZON_DAYS + 1)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.UNKNOWN)

    def test_unfetched_days_are_unknown_even_when_close(self):
        expiry = self.asof + dt.timedelta(days=5)
        # Deliberately do not mark the window as fetched.
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.UNKNOWN)
        self.assertIn("have not been checked", result["detail"])

    def test_partially_fetched_window_is_unknown(self):
        expiry = self.asof + dt.timedelta(days=10)
        days = earnings.business_days(self.asof, expiry)
        for day in days[:-1]:  # leave the last business day unchecked
            db.record_calendar_fetch(day.isoformat(), 0)
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.UNKNOWN)

    def test_expiry_in_the_past_is_unknown(self):
        result = earnings.earnings_status("NVDA", dt.date(2026, 8, 1), self.asof)
        self.assertEqual(result["status"], earnings.UNKNOWN)


class TestNoBranch(EarningsTestCase):
    def test_absent_fully_covered_and_close_is_no(self):
        expiry = self.asof + dt.timedelta(days=10)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.NO)

    def test_at_the_dense_horizon_boundary_is_no(self):
        expiry = self.asof + dt.timedelta(days=earnings.DENSE_HORIZON_DAYS)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.NO)

    def test_other_symbols_reporting_does_not_affect_ours(self):
        expiry = self.asof + dt.timedelta(days=10)
        self.mark_window_fetched(self.asof, expiry)
        db.upsert_earnings("TSLA", "2026-08-31", "nasdaq")
        result = earnings.earnings_status("NVDA", expiry, self.asof)
        self.assertEqual(result["status"], earnings.NO)


class TestManualOverride(EarningsTestCase):
    def test_guru_flag_yes_wins_over_empty_calendar(self):
        expiry = self.asof + dt.timedelta(days=10)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof, manual_override=1)
        self.assertEqual(result["status"], earnings.YES)
        self.assertEqual(result["source"], "guru")

    def test_guru_flag_no_wins_over_unknown(self):
        expiry = self.asof + dt.timedelta(days=40)
        result = earnings.earnings_status("NVDA", expiry, self.asof, manual_override=0)
        self.assertEqual(result["status"], earnings.NO)
        self.assertEqual(result["source"], "guru")

    def test_none_override_falls_through_to_calendar(self):
        expiry = self.asof + dt.timedelta(days=40)
        self.mark_window_fetched(self.asof, expiry)
        result = earnings.earnings_status("NVDA", expiry, self.asof, manual_override=None)
        self.assertEqual(result["source"], earnings.SOURCE)


class TestSymbolNormalisation(EarningsTestCase):
    def test_lookup_is_case_insensitive(self):
        db.upsert_earnings("aapl", "2026-09-03", "nasdaq")
        result = earnings.earnings_status("AaPl", dt.date(2026, 9, 18), self.asof)
        self.assertEqual(result["status"], earnings.YES)


if __name__ == "__main__":
    unittest.main()
