"""Tests for the template filters.

Small, but both of these render on every page, and a negative net is exactly the
case a reader most needs to read correctly.
"""

import os
import sys
import unittest
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

os.environ.setdefault("SESSION_SECRET", "test-secret-not-used-in-production")

from app import main  # noqa: E402


class TestMoney(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(main._money(1234.5), "$1,234.50")

    def test_zero(self):
        self.assertEqual(main._money(0), "$0.00")

    def test_negative_puts_the_sign_outside_the_symbol(self):
        # Not "$-15,314.00" - that reads as a currency called "-15,314".
        self.assertEqual(main._money(-15314), "-$15,314.00")

    def test_small_negative(self):
        self.assertEqual(main._money(-0.5), "-$0.50")

    def test_none_is_not_a_number(self):
        self.assertEqual(main._money(None), "n/a")


class TestPct(unittest.TestCase):
    def test_default_one_decimal(self):
        self.assertEqual(main._pct(0.2433333), "24.3%")

    def test_zero_places(self):
        self.assertEqual(main._pct(0.2433333, 0), "24%")

    def test_two_places(self):
        self.assertEqual(main._pct(0.02, 2), "2.00%")

    def test_negative_buffer(self):
        # An in-the-money strike has a negative buffer and must show as such.
        self.assertEqual(main._pct(-0.0345), "-3.5%")

    def test_none_is_not_a_number(self):
        self.assertEqual(main._pct(None), "n/a")


if __name__ == "__main__":
    unittest.main()
