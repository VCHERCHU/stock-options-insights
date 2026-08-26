"""Tests for app.metrics.

Every expected value here is hand-computed and written out in the comment above
the assertion. Do not "fix" a failing test by pasting in whatever the code
returned - that turns the test into a record of the bug.
"""

import datetime as dt
import math
import sys
import unittest
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import metrics  # noqa: E402


class TestGoldenCase(unittest.TestCase):
    """The plan's golden case: strike 300, premium 6, 30 DTE."""

    def test_premium_yield(self):
        # 6 / 300 = 0.02
        self.assertAlmostEqual(metrics.premium_yield(6.0, 300.0), 0.02, places=10)

    def test_annualised_yield(self):
        # 0.02 * 365 / 30 = 0.2433333...
        self.assertAlmostEqual(
            metrics.annualised_yield(6.0, 300.0, 30), 0.24333333333, places=9
        )

    def test_breakeven(self):
        # 300 - 6 = 294
        self.assertAlmostEqual(metrics.breakeven(300.0, 6.0), 294.0, places=10)

    def test_collateral_and_premium_total(self):
        # 300 * 100 * 2 = 60000 ; 6 * 100 * 2 = 1200
        self.assertAlmostEqual(metrics.collateral(300.0, 2), 60_000.0, places=10)
        self.assertAlmostEqual(metrics.premium_total(6.0, 2), 1_200.0, places=10)


class TestDownsideBuffer(unittest.TestCase):
    def test_out_of_the_money(self):
        # (320 - 300) / 320 = 0.0625
        self.assertAlmostEqual(metrics.downside_buffer(320.0, 300.0), 0.0625, places=10)

    def test_at_the_money_is_zero(self):
        self.assertAlmostEqual(metrics.downside_buffer(300.0, 300.0), 0.0, places=10)

    def test_in_the_money_is_negative(self):
        # (290 - 300) / 290 = -0.034482758...
        self.assertLess(metrics.downside_buffer(290.0, 300.0), 0.0)


class TestDaysToExpiry(unittest.TestCase):
    def test_forward(self):
        self.assertEqual(
            metrics.days_to_expiry(dt.date(2026, 9, 25), dt.date(2026, 8, 26)), 30
        )

    def test_past_expiry_clamps_to_zero(self):
        self.assertEqual(
            metrics.days_to_expiry(dt.date(2026, 8, 1), dt.date(2026, 8, 26)), 0
        )


class TestRealisedVol(unittest.TestCase):
    def test_flat_series_has_zero_vol(self):
        self.assertAlmostEqual(metrics.realised_vol([100.0] * 30), 0.0, places=12)

    def test_insufficient_history_returns_none(self):
        self.assertIsNone(metrics.realised_vol([]))
        self.assertIsNone(metrics.realised_vol([100.0]))
        self.assertIsNone(metrics.realised_vol([100.0, 101.0]))

    def test_known_two_return_series(self):
        # closes 100, 110, 121 -> log returns are both ln(1.1), so stdev = 0
        self.assertAlmostEqual(
            metrics.realised_vol([100.0, 110.0, 121.0]), 0.0, places=12
        )

    def test_alternating_series_is_hand_computable(self):
        # closes 100, 110, 100 -> returns +ln(1.1), -ln(1.1)
        # sample stdev = sqrt(((r-0)^2 + (-r-0)^2)/(2-1)) = r*sqrt(2)
        r = math.log(1.1)
        expected = r * math.sqrt(2) * math.sqrt(252)
        self.assertAlmostEqual(
            metrics.realised_vol([100.0, 110.0, 100.0]), expected, places=10
        )

    def test_drops_non_positive_closes(self):
        self.assertAlmostEqual(
            metrics.realised_vol([None, 0.0, 100.0, 110.0, 100.0]),
            metrics.realised_vol([100.0, 110.0, 100.0]),
            places=12,
        )


class TestProbAssignment(unittest.TestCase):
    def test_at_the_money_is_near_half(self):
        # spot == strike, r = 0: d2 = -0.5*sigma*sqrt(t), so N(-d2) is just above 0.5
        p = metrics.prob_assignment(100.0, 100.0, 30, 0.30)
        self.assertGreater(p, 0.50)
        self.assertLess(p, 0.56)

    def test_further_otm_is_less_likely(self):
        near = metrics.prob_assignment(100.0, 98.0, 30, 0.30)
        far = metrics.prob_assignment(100.0, 80.0, 30, 0.30)
        self.assertLess(far, near)

    def test_higher_vol_raises_probability(self):
        calm = metrics.prob_assignment(100.0, 90.0, 30, 0.20)
        wild = metrics.prob_assignment(100.0, 90.0, 30, 0.80)
        self.assertLess(calm, wild)

    def test_hand_computed_value(self):
        # spot 100, strike 90, dte 365 (t=1), sigma 0.25
        # d2 = (ln(100/90) - 0.5*0.0625) / 0.25 = (0.1053605157 - 0.03125) / 0.25
        #    = 0.0741105157 / 0.25 = 0.2964420626
        # N(-0.2964420626) = 0.3834462534, cross-checked against stdlib NormalDist
        # (a different implementation from our erf-based one) - they agree to 15 places.
        p = metrics.prob_assignment(100.0, 90.0, 365, 0.25)
        self.assertAlmostEqual(p, 0.3834462534, places=9)

    def test_cdf_agrees_with_stdlib_normaldist(self):
        # Guards our erf-based normal_cdf against an independent implementation,
        # so a future "optimisation" of it cannot silently skew every probability.
        from statistics import NormalDist

        nd = NormalDist()
        for x in (-2.5, -1.0, -0.2964420626, 0.0, 0.5, 1.96, 3.0):
            self.assertAlmostEqual(metrics.normal_cdf(x), nd.cdf(x), places=12)

    def test_unusable_inputs_return_none(self):
        self.assertIsNone(metrics.prob_assignment(100.0, 90.0, 30, None))
        self.assertIsNone(metrics.prob_assignment(100.0, 90.0, 30, 0.0))
        self.assertIsNone(metrics.prob_assignment(100.0, 90.0, 0, 0.25))


class TestNormalCdf(unittest.TestCase):
    def test_known_values(self):
        self.assertAlmostEqual(metrics.normal_cdf(0.0), 0.5, places=12)
        self.assertAlmostEqual(metrics.normal_cdf(1.96), 0.975002, places=6)
        self.assertAlmostEqual(metrics.normal_cdf(-1.96), 0.024998, places=6)


class TestRuleVerdict(unittest.TestCase):
    def test_all_three_good_is_attractive(self):
        verdict, _ = metrics.rule_verdict(0.25, 0.08, 0.20, "no")
        self.assertEqual(verdict, "attractive")

    def test_thin_yield_is_unattractive(self):
        verdict, _ = metrics.rule_verdict(0.05, 0.08, 0.20, "no")
        self.assertEqual(verdict, "unattractive")

    def test_at_the_money_strike_is_unattractive(self):
        verdict, _ = metrics.rule_verdict(0.25, 0.01, 0.20, "no")
        self.assertEqual(verdict, "unattractive")

    def test_likely_assignment_is_unattractive(self):
        verdict, _ = metrics.rule_verdict(0.25, 0.08, 0.65, "no")
        self.assertEqual(verdict, "unattractive")

    def test_earnings_before_expiry_forces_unattractive(self):
        # Same numbers that scored "attractive" above, only earnings differ.
        verdict, reasons = metrics.rule_verdict(0.25, 0.08, 0.20, "yes")
        self.assertEqual(verdict, "unattractive")
        self.assertTrue(any("Earnings" in r for r in reasons))

    def test_unknown_earnings_is_surfaced_but_not_fatal(self):
        verdict, reasons = metrics.rule_verdict(0.25, 0.08, 0.20, "unknown")
        self.assertEqual(verdict, "attractive")
        self.assertTrue(any("Could not confirm" in r for r in reasons))

    def test_middling_numbers_are_fair(self):
        verdict, _ = metrics.rule_verdict(0.15, 0.03, 0.40, "no")
        self.assertEqual(verdict, "fair")

    def test_missing_probability_cannot_score_three_good(self):
        # Two good pillars plus an unknown one must not be reported as attractive.
        verdict, reasons = metrics.rule_verdict(0.25, 0.08, None, "no")
        self.assertEqual(verdict, "fair")
        self.assertTrue(any("Not enough price history" in r for r in reasons))


class TestEvaluate(unittest.TestCase):
    def setUp(self):
        self.asof = dt.date(2026, 8, 26)
        self.expiry = dt.date(2026, 9, 25)  # 30 days out
        self.closes = [100.0 + (i % 5) for i in range(70)]

    def test_bundle_matches_golden_case(self):
        m = metrics.evaluate(
            spot=320.0,
            strike=300.0,
            premium=6.0,
            expiry=self.expiry,
            contracts=2,
            closes=self.closes,
            asof=self.asof,
            earnings_status="no",
        )
        self.assertEqual(m.dte, 30)
        self.assertAlmostEqual(m.premium_yield, 0.02, places=10)
        self.assertAlmostEqual(m.annualised_yield, 0.24333333333, places=9)
        self.assertAlmostEqual(m.breakeven, 294.0, places=10)
        self.assertAlmostEqual(m.collateral, 60_000.0, places=10)
        self.assertAlmostEqual(m.premium_total, 1_200.0, places=10)
        self.assertAlmostEqual(m.downside_buffer, 0.0625, places=10)
        self.assertIn(m.verdict, {"attractive", "fair", "unattractive"})

    def test_expired_contract_is_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.evaluate(
                spot=320.0,
                strike=300.0,
                premium=6.0,
                expiry=dt.date(2026, 8, 1),
                closes=self.closes,
                asof=self.asof,
            )

    def test_as_dict_is_json_shaped(self):
        m = metrics.evaluate(
            spot=320.0,
            strike=300.0,
            premium=6.0,
            expiry=self.expiry,
            closes=self.closes,
            asof=self.asof,
        )
        d = m.as_dict()
        self.assertEqual(d["dte"], 30)
        self.assertIn("verdict_reasons", d)
        self.assertIsInstance(d["verdict_reasons"], list)


class TestRealisedNet(unittest.TestCase):
    """The settled result. Every expected value is hand-computed.

    The bug these guard against: the premium sits inside breakeven, so counting
    it again on top of a breakeven-measured loss makes every assigned call look
    one premium better than it was.
    """

    # Strike 100, premium 2.00, one contract -> breakeven 98, 100 shares.
    K, P, N = 100.0, 2.0, 1

    def net(self, close, assigned=True, contracts=None):
        return metrics.realised_net(
            self.K,
            self.P,
            close,
            self.N if contracts is None else contracts,
            assigned=assigned,
        )

    def test_expired_worthless_keeps_the_whole_premium(self):
        # 2.00 * 100 = 200
        self.assertAlmostEqual(self.net(105.0, assigned=False), 200.0, places=10)

    def test_assigned_below_breakeven(self):
        # Bought 100 shares at 100 = 10,000, worth 9,500, kept 200 -> -300.
        # Equivalently (95 - 98) * 100 = -300.
        self.assertAlmostEqual(self.net(95.0), -300.0, places=10)

    def test_assigned_between_breakeven_and_strike_is_a_gain(self):
        # (99 - 98) * 100 = +100. Assigned, but still ahead: the premium more
        # than covered the 1.00 the stock fell below the strike.
        self.assertAlmostEqual(self.net(99.0), 100.0, places=10)

    def test_assigned_exactly_at_breakeven_is_flat(self):
        # (98 - 98) * 100 = 0
        self.assertAlmostEqual(self.net(98.0), 0.0, places=10)

    def test_assigned_scales_with_contracts(self):
        # (95 - 98) * 100 * 3 = -900
        self.assertAlmostEqual(self.net(95.0, contracts=3), -900.0, places=10)

    def test_settle_price_is_ignored_when_not_assigned(self):
        # An expired-worthless call keeps the premium whatever the close was.
        self.assertAlmostEqual(self.net(1.0, assigned=False), 200.0, places=10)

    def test_the_premium_is_not_counted_twice(self):
        # The old bug computed premium - max(breakeven - close, 0) * shares,
        # which is 2P + S - K: exactly one premium too favourable.
        shares = metrics.SHARES_PER_CONTRACT * self.N
        buggy = self.P * shares - max(
            metrics.breakeven(self.K, self.P) - 95.0, 0.0
        ) * shares
        self.assertAlmostEqual(buggy - self.net(95.0), self.P * shares, places=10)

    def test_assigned_without_a_settle_price_is_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            self.net(None)

    def test_zero_contracts_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            self.net(95.0, contracts=0)


class TestLossBelowBreakeven(unittest.TestCase):
    """A display figure only - never subtracted from the premium to reach a net."""

    def test_below_breakeven(self):
        # (98 - 95) * 100 = 300
        self.assertAlmostEqual(
            metrics.loss_below_breakeven(100.0, 2.0, 95.0), 300.0, places=10
        )

    def test_clamped_at_zero_above_breakeven(self):
        # Assigned at 99, above breakeven 98: a gain, so no loss to show.
        self.assertAlmostEqual(
            metrics.loss_below_breakeven(100.0, 2.0, 99.0), 0.0, places=10
        )

    def test_it_equals_the_negated_net_below_breakeven(self):
        # The two are the same quantity with opposite signs, which is precisely
        # why the loss must not be subtracted from the premium as well.
        loss = metrics.loss_below_breakeven(100.0, 2.0, 90.0)
        net = metrics.realised_net(100.0, 2.0, 90.0, 1, assigned=True)
        self.assertAlmostEqual(net, -loss, places=10)

    def test_no_settle_price_is_zero(self):
        self.assertAlmostEqual(
            metrics.loss_below_breakeven(100.0, 2.0, None), 0.0, places=10
        )


class TestInputValidation(unittest.TestCase):
    def test_zero_strike_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.premium_yield(6.0, 0.0)

    def test_negative_premium_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.premium_yield(-1.0, 300.0)

    def test_zero_contracts_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.collateral(300.0, 0)

    def test_annualising_at_expiry_rejected(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.annualised_yield(6.0, 300.0, 0)


if __name__ == "__main__":
    unittest.main()
