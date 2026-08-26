"""The two daily jobs, and the cron dispatch that runs them on Workers.

These matter more than their size suggests. The jobs are the only writer the
Guru does not control: settlement is what turns the scoreboard from a list of
opinions into a record. On Workers they fire from a Cron Trigger, dispatched
purely by the cron expression that fired - so a mismatch between wrangler.jsonc
and app/jobs.py would stop settlement with nothing on screen to say so. The last
test in this file is that mismatch check.

No network: market and earnings are stubbed, as everywhere else in this suite.
"""

import asyncio
import datetime as dt
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import auth, backend, db, earnings, jobs, market  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


class JobsTestCase(unittest.TestCase):
    """A temp database with one Guru, and market data that never leaves the process."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("DB_PATH")
        os.environ["DB_PATH"] = str(Path(self._tmp.name) / "jobs.db")
        backend.reset_backend()
        run(db.init_db())
        self.guru_id = run(
            db.create_user("theguru", auth.hash_password("guru-password"), "guru")
        )
        self._real_close = market.close_on_or_before

    def tearDown(self):
        market.close_on_or_before = self._real_close
        backend.reset_backend()
        if self._prev is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._prev
        self._tmp.cleanup()

    def stub_close(self, price):
        async def _close_on_or_before(symbol, target):
            return float(price)

        market.close_on_or_before = _close_on_or_before

    def stub_close_failing(self, message="no bars"):
        async def _close_on_or_before(symbol, target):
            raise market.MarketError(message)

        market.close_on_or_before = _close_on_or_before

    def a_call(self, *, strike=300.0, premium=6.0, contracts=1, days_ago=3):
        return run(
            db.create_recommendation(
                guru_id=self.guru_id,
                symbol="AAPL",
                strike=strike,
                premium=premium,
                expiry=dt.date.today() - dt.timedelta(days=days_ago),
                contracts=contracts,
                spot_at_post=320.0,
                rationale="Support has held here twice.",
            )
        )


class TestSettleDue(JobsTestCase):
    def test_close_above_strike_expires_worthless(self):
        rec_id = self.a_call(strike=300.0, premium=6.0)
        self.stub_close(310.0)

        summary = run(jobs.settle_due())

        self.assertEqual(summary["settled"], 1)
        row = run(db.get_recommendation(rec_id))
        self.assertEqual(row["status"], "expired_otm")
        self.assertAlmostEqual(row["settle_price"], 310.0)

    def test_close_below_strike_is_assigned(self):
        rec_id = self.a_call(strike=300.0, premium=6.0)
        self.stub_close(290.0)

        run(jobs.settle_due())

        row = run(db.get_recommendation(rec_id))
        self.assertEqual(row["status"], "assigned")
        self.assertAlmostEqual(row["settle_price"], 290.0)

    def test_close_exactly_at_strike_expires_worthless(self):
        """A put finishing *at* the strike is not assigned - the boundary is >=."""
        rec_id = self.a_call(strike=300.0)
        self.stub_close(300.0)

        run(jobs.settle_due())

        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "expired_otm")

    def test_reported_net_is_measured_from_breakeven(self):
        """One contract, strike 300, premium 6, settling at 290.

        Breakeven is 294, so the net is (290 - 294) * 100 = -400. Reporting
        premium_kept - paper_loss would say 600 - 1000 = -400 here by luck, so
        the figure is checked against the line the job actually printed.
        """
        self.a_call(strike=300.0, premium=6.0, contracts=1)
        self.stub_close(290.0)

        summary = run(jobs.settle_due())

        body = " ".join(summary["lines"])
        self.assertIn("assigned", body)
        self.assertIn("-400.00", body)

    def test_dry_run_writes_nothing(self):
        rec_id = self.a_call(strike=300.0)
        self.stub_close(290.0)

        summary = run(jobs.settle_due(dry_run=True))

        self.assertTrue(summary["dry_run"])
        self.assertIn("Dry run - nothing was written.", summary["lines"])
        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "open")

    def test_an_unexpired_call_is_left_alone(self):
        rec_id = self.a_call(days_ago=-30)  # expires a month from now
        self.stub_close(100.0)

        summary = run(jobs.settle_due())

        self.assertEqual(summary["settled"], 0)
        self.assertEqual(summary["lines"], [f"Nothing to settle as of {dt.date.today().isoformat()}."])
        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "open")

    def test_expiring_today_waits_for_the_close(self):
        """Settlement is `expiry < asof`, so today's expiry is not settled today -
        the daily bar is not final while the session is still open."""
        rec_id = self.a_call(days_ago=0)
        self.stub_close(1.0)

        run(jobs.settle_due())

        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "open")

    def test_a_price_failure_skips_the_row_rather_than_guessing(self):
        rec_id = self.a_call()
        self.stub_close_failing("No close on or before 2026-08-20 for AAPL.")

        summary = run(jobs.settle_due())

        self.assertIn("SKIPPED", " ".join(summary["lines"]))
        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "open")

    def test_settling_twice_does_not_rewrite_the_outcome(self):
        rec_id = self.a_call(strike=300.0)
        self.stub_close(310.0)
        run(jobs.settle_due())

        # A second run at a different price must not overwrite the first outcome:
        # the row is no longer open, so it is not even a candidate.
        self.stub_close(200.0)
        summary = run(jobs.settle_due())

        self.assertEqual(summary["settled"], 0)
        row = run(db.get_recommendation(rec_id))
        self.assertEqual(row["status"], "expired_otm")
        self.assertAlmostEqual(row["settle_price"], 310.0)

    def test_asof_settles_against_an_earlier_date(self):
        rec_id = self.a_call(days_ago=3)
        self.stub_close(310.0)

        # As of four days ago the contract had not expired yet.
        summary = run(jobs.settle_due(dt.date.today() - dt.timedelta(days=4)))

        self.assertEqual(summary["settled"], 0)
        self.assertEqual(run(db.get_recommendation(rec_id))["status"], "open")


class TestRefreshEarnings(JobsTestCase):
    def setUp(self):
        super().setUp()
        self._real_backfill = earnings.backfill

    def tearDown(self):
        earnings.backfill = self._real_backfill
        super().tearDown()

    def stub_backfill(self, **summary):
        captured = {}

        async def _backfill(asof=None, horizon_days=earnings.BACKFILL_HORIZON_DAYS):
            captured["asof"] = asof
            captured["horizon_days"] = horizon_days
            return {
                "days_fetched": 0,
                "rows_stored": 0,
                "days_unavailable": 0,
                "errors": [],
                **summary,
            }

        earnings.backfill = _backfill
        return captured

    def test_the_summary_is_reported_verbatim(self):
        self.stub_backfill(days_fetched=31, rows_stored=402, days_unavailable=2)

        summary = run(jobs.refresh_earnings())

        self.assertEqual(summary["rows_stored"], 402)
        body = " ".join(summary["lines"])
        self.assertIn("days fetched      : 31", body)
        self.assertIn("company rows      : 402", body)
        self.assertIn("days unavailable  : 2", body)

    def test_errors_are_reported_not_swallowed(self):
        self.stub_backfill(errors=["2026-09-01: HTTP 503"])

        summary = run(jobs.refresh_earnings())

        self.assertIn("error: 2026-09-01: HTTP 503", " ".join(summary["lines"]))

    def test_the_horizon_reaches_the_backfill(self):
        captured = self.stub_backfill()

        run(jobs.refresh_earnings(dt.date(2026, 8, 26), 20))

        self.assertEqual(captured["asof"], dt.date(2026, 8, 26))
        self.assertEqual(captured["horizon_days"], 20)


class TestCronDispatch(unittest.TestCase):
    """The Worker's scheduled handler knows nothing but the expression that fired."""

    def setUp(self):
        self._real = (jobs.refresh_earnings, jobs.settle_due)
        self.ran = []

        async def _earnings(*args, **kwargs):
            self.ran.append("earnings")
            return {"lines": []}

        async def _settle(*args, **kwargs):
            self.ran.append("settle")
            return {"lines": []}

        jobs.refresh_earnings, jobs.settle_due = _earnings, _settle

    def tearDown(self):
        jobs.refresh_earnings, jobs.settle_due = self._real

    def test_the_earnings_cron_refreshes_earnings(self):
        run(jobs.run_cron(jobs.EARNINGS_CRON))
        self.assertEqual(self.ran, ["earnings"])

    def test_the_settle_cron_settles(self):
        run(jobs.run_cron(jobs.SETTLE_CRON))
        self.assertEqual(self.ran, ["settle"])

    def test_the_two_crons_are_distinct(self):
        self.assertNotEqual(jobs.EARNINGS_CRON, jobs.SETTLE_CRON)

    def test_an_unknown_cron_raises_rather_than_doing_nothing(self):
        with self.assertRaises(ValueError):
            run(jobs.run_cron("*/5 * * * *"))
        self.assertEqual(self.ran, [], "an unknown cron must not run a job by accident")


class TestCronsMatchWranglerConfig(unittest.TestCase):
    """wrangler.jsonc declares the schedule; app/jobs.py dispatches on it.

    Cloudflare passes the handler the expression that fired and nothing else, so
    the two files agreeing is load-bearing. The config is JSONC, so the crons
    array is read with a regex rather than json.loads - a comment-stripping
    parser here would be more code than the thing it is checking.
    """

    def test_every_declared_cron_has_a_job(self):
        text = (REPO_ROOT / "wrangler.jsonc").read_text(encoding="utf-8")
        block = re.search(r'"crons"\s*:\s*\[(.*?)\]', text, re.S)
        self.assertIsNotNone(block, "wrangler.jsonc declares no triggers.crons")

        declared = re.findall(r'"([^"]+)"', block.group(1))
        self.assertEqual(
            sorted(declared),
            sorted([jobs.EARNINGS_CRON, jobs.SETTLE_CRON]),
            "wrangler.jsonc and app/jobs.py disagree about the schedule",
        )


if __name__ == "__main__":
    unittest.main()
