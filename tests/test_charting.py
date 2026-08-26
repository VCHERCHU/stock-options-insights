"""Tests for the SVG geometry.

The label spacing is the part worth guarding: strike and breakeven differ by only
the premium, so on a wide price range their labels land on the same pixel and
neither is readable. That was a real defect found by looking at the rendered page.
"""

import sys
import unittest
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import charting  # noqa: E402


def bars(closes):
    return [{"date": f"2026-01-{i + 1:02d}", "close": c} for i, c in enumerate(closes)]


class TestGeometry(unittest.TestCase):
    def test_short_series_reports_empty(self):
        self.assertTrue(charting.geometry([])["empty"])
        self.assertTrue(charting.geometry(bars([100.0]))["empty"])

    def test_basic_series(self):
        geo = charting.geometry(bars([100.0, 110.0, 105.0]))
        self.assertFalse(geo["empty"])
        self.assertEqual(len(geo["line"].split()), 3)
        self.assertEqual(geo["last_close"], 105.0)
        self.assertEqual(geo["min_close"], 100.0)
        self.assertEqual(geo["max_close"], 110.0)
        self.assertTrue(geo["rising"])

    def test_falling_series(self):
        self.assertFalse(charting.geometry(bars([110.0, 100.0]))["rising"])

    def test_flat_series_does_not_divide_by_zero(self):
        geo = charting.geometry(bars([100.0] * 5))
        self.assertFalse(geo["empty"])
        self.assertIn(",", geo["line"])

    def test_nulls_are_dropped(self):
        geo = charting.geometry(bars([100.0, None, 110.0, 105.0]))
        self.assertEqual(len(geo["line"].split()), 3)

    def test_strike_below_range_is_still_inside_the_plot(self):
        # A strike far under the price range must not be clipped out of view.
        geo = charting.geometry(bars([300.0, 320.0, 310.0]), strike=100.0)
        rule = geo["rules"][0]
        self.assertLessEqual(rule["y"], geo["view_h"])
        self.assertGreaterEqual(rule["y"], 0)

    def test_strike_above_range_is_still_inside_the_plot(self):
        geo = charting.geometry(bars([100.0, 110.0]), strike=500.0)
        rule = geo["rules"][0]
        self.assertGreaterEqual(rule["y"], 0)
        self.assertLessEqual(rule["y"], geo["view_h"])


class TestLabelSpacing(unittest.TestCase):
    def test_close_levels_get_separated_labels(self):
        # Strike 250 and breakeven 244.50 over a 227-340 range: the exact case
        # that rendered one label on top of the other.
        closes = [227.0, 340.0, 300.0, 310.0]
        geo = charting.geometry(bars(closes), strike=250.0, breakeven=244.50)
        ys = sorted(r["label_y"] for r in geo["rules"])
        self.assertGreaterEqual(
            ys[1] - ys[0],
            charting.MIN_LABEL_GAP - 0.001,
            "strike and breakeven labels must not overlap",
        )

    def test_lines_themselves_are_not_moved(self):
        # Only the text is nudged; the dashed rules stay where the price puts them.
        geo = charting.geometry(bars([227.0, 340.0, 300.0]), strike=250.0, breakeven=244.50)
        strike_rule = next(r for r in geo["rules"] if r["label"] == "strike")
        be_rule = next(r for r in geo["rules"] if r["label"] == "breakeven")
        self.assertLess(strike_rule["y"], be_rule["y"], "breakeven sits below the strike")
        self.assertNotEqual(strike_rule["y"], strike_rule["label_y"])

    def test_labels_stay_within_the_plot_area(self):
        geo = charting.geometry(bars([100.0, 101.0]), strike=100.5, breakeven=100.4)
        for rule in geo["rules"]:
            self.assertGreaterEqual(rule["label_y"], 0)
            self.assertLessEqual(rule["label_y"], geo["view_h"])

    def test_single_rule_needs_no_spacing(self):
        geo = charting.geometry(bars([100.0, 110.0]), strike=105.0)
        self.assertEqual(len(geo["rules"]), 1)
        self.assertAlmostEqual(
            geo["rules"][0]["label_y"], geo["rules"][0]["y"] - 5, places=6
        )

    def test_no_rules_is_fine(self):
        self.assertEqual(charting.geometry(bars([100.0, 110.0]))["rules"], [])


class TestViewBoxRatio(unittest.TestCase):
    def test_aspect_ratio_is_close_to_the_rendered_box(self):
        # The CSS renders the svg ~1000x300. preserveAspectRatio="none" scales the
        # axes independently, so a viewBox far from that ratio stretches the text.
        rendered = 1000 / 300
        viewbox = charting.VIEW_W / charting.VIEW_H
        self.assertLess(
            abs(rendered - viewbox), 0.4, "viewBox ratio drifted from the rendered box"
        )


if __name__ == "__main__":
    unittest.main()
