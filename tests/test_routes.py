"""Route-level tests: the role guard, immutability, and the insight cache.

Network calls are stubbed. These assert the guarantees the plan calls out as
must-verify, rather than being eyeballed in a browser:

  * a Fellow POSTing to /recommendations gets 403
  * no route exists that edits or deletes a posted recommendation
  * a second page load of the same recommendation makes zero API calls
"""

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("SESSION_SECRET", "test-secret-not-used-in-production")

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, db, insight, main, market  # noqa: E402


def fake_payload(spot=320.0, bars=90):
    """A deterministic price series, so tests never touch the network."""
    start = dt.date(2026, 5, 1)
    return {
        "symbol": "AAPL",
        "currency": "USD",
        "exchange": "NasdaqGS",
        "spot": spot,
        "previous_close": spot,
        "bars": [
            {
                "date": (start + dt.timedelta(days=i)).isoformat(),
                "close": 300.0 + (i % 7) * 2.0,
            }
            for i in range(bars)
        ],
        "fetched_at": "2026-08-26T00:00:00+00:00",
        "age_seconds": 30,
        "age_label": "moments ago",
        "stale": False,
        "delay_note": market.QUOTE_DELAY_NOTE,
    }


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("DB_PATH")
        os.environ["DB_PATH"] = str(Path(self._tmp.name) / "routes.db")
        db.init_db()

        self.guru_id = db.create_user("theguru", auth.hash_password("guru-password"), "guru")
        self.fellow_id = db.create_user("thefellow", auth.hash_password("fellow-password"), "fellow")

        # Stub the network for every test in this class.
        self._real_get_chart = market.get_chart
        market.get_chart = lambda symbol, range_key=market.DEFAULT_RANGE, force=False: fake_payload()

        self.client = TestClient(main.app)

    def tearDown(self):
        market.get_chart = self._real_get_chart
        if self._prev is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._prev
        self._tmp.cleanup()

    def login(self, username, password):
        response = self.client.post(
            "/login", data={"username": username, "password": password}, follow_redirects=False
        )
        self.assertIn(response.status_code, (302, 303), "login should redirect")
        return response

    def a_call(self, **overrides):
        payload = {
            "symbol": "AAPL",
            "strike": 300.0,
            "premium": 6.0,
            "expiry": (dt.date.today() + dt.timedelta(days=30)).isoformat(),
            "contracts": 1,
            "rationale": "Support has held here twice.",
            "earnings_flag": "no",
        }
        payload.update(overrides)
        return payload


class TestHealth(RouteTestCase):
    def test_healthz(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")


class TestRoleGuard(RouteTestCase):
    def test_fellow_cannot_post_a_recommendation(self):
        self.login("thefellow", "fellow-password")
        response = self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        self.assertEqual(
            response.status_code,
            403,
            "A Fellow must not be able to post advice - that is the whole role split.",
        )

    def test_anonymous_cannot_post_a_recommendation(self):
        response = self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        self.assertEqual(response.status_code, 401)

    def test_fellow_cannot_open_the_post_form(self):
        self.login("thefellow", "fellow-password")
        self.assertEqual(self.client.get("/new").status_code, 403)

    def test_guru_can_post(self):
        self.login("theguru", "guru-password")
        response = self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        self.assertIn(response.status_code, (302, 303))
        self.assertEqual(len(db.list_open_recommendations()), 1)

    def test_fellow_can_comment(self):
        self.login("theguru", "guru-password")
        self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        rec_id = db.list_open_recommendations()[0]["id"]

        self.client.post("/logout", follow_redirects=False)
        self.login("thefellow", "fellow-password")
        response = self.client.post(
            f"/r/{rec_id}/comments", data={"body": "Why this strike?"}, follow_redirects=False
        )
        self.assertIn(response.status_code, (302, 303))
        self.assertEqual(len(db.list_comments(rec_id)), 1)

    def test_anonymous_cannot_comment(self):
        self.login("theguru", "guru-password")
        self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        rec_id = db.list_open_recommendations()[0]["id"]
        self.client.post("/logout", follow_redirects=False)
        response = self.client.post(
            f"/r/{rec_id}/comments", data={"body": "hello"}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 401)

    def test_bad_password_is_rejected(self):
        response = self.client.post(
            "/login", data={"username": "theguru", "password": "wrong"}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 401)


class TestImmutability(RouteTestCase):
    """A posted call cannot be rewritten. Without this the scoreboard is theatre."""

    def test_no_route_mutates_a_recommendation(self):
        mutating = []
        for route in main.app.routes:
            path = getattr(route, "path", "")
            methods = getattr(route, "methods", set()) or set()
            if not path.startswith("/r/"):
                continue
            if methods & {"PUT", "PATCH", "DELETE"}:
                mutating.append(f"{sorted(methods)} {path}")
        self.assertEqual(
            mutating, [], f"Found routes that could rewrite a posted call: {mutating}"
        )

    def test_db_module_exposes_no_update_or_delete(self):
        forbidden = [
            name
            for name in dir(db)
            if name.startswith(("update_recommendation", "delete_recommendation", "edit_"))
        ]
        self.assertEqual(forbidden, [], f"db exposes mutation helpers: {forbidden}")

    def test_settled_call_cannot_be_resettled(self):
        rec_id = db.create_recommendation(
            guru_id=self.guru_id,
            symbol="AAPL",
            strike=300.0,
            premium=6.0,
            expiry=dt.date.today() - dt.timedelta(days=1),
            contracts=1,
            spot_at_post=320.0,
            rationale="test",
        )
        db.settle_recommendation(rec_id, 310.0, "expired_otm")
        with self.assertRaises(ValueError):
            db.settle_recommendation(rec_id, 250.0, "assigned")

    def test_only_the_author_can_close_early(self):
        self.login("theguru", "guru-password")
        self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        rec_id = db.list_open_recommendations()[0]["id"]

        other = db.create_user("otherguru", auth.hash_password("other-password"), "guru")
        self.assertIsNotNone(other)
        self.client.post("/logout", follow_redirects=False)
        self.login("otherguru", "other-password")
        response = self.client.post(
            f"/r/{rec_id}/close-early", data={"note": "not mine"}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 403)


class TestValidation(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.login("theguru", "guru-password")

    def test_past_expiry_rejected(self):
        response = self.client.post(
            "/recommendations",
            data=self.a_call(expiry=(dt.date.today() - dt.timedelta(days=1)).isoformat()),
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)

    def test_zero_strike_rejected(self):
        response = self.client.post(
            "/recommendations", data=self.a_call(strike=0), follow_redirects=False
        )
        self.assertEqual(response.status_code, 400)

    def test_blank_rationale_rejected(self):
        response = self.client.post(
            "/recommendations", data=self.a_call(rationale="   "), follow_redirects=False
        )
        self.assertEqual(response.status_code, 400)

    def test_nonsense_ticker_rejected(self):
        response = self.client.post(
            "/recommendations", data=self.a_call(symbol="not a ticker!"), follow_redirects=False
        )
        self.assertEqual(response.status_code, 400)


class TestInsightCache(RouteTestCase):
    """The second view of a recommendation must not re-bill the API."""

    def setUp(self):
        super().setUp()
        self.login("theguru", "guru-password")
        self.client.post("/recommendations", data=self.a_call(), follow_redirects=False)
        self.rec_id = db.list_open_recommendations()[0]["id"]

        self._real_generate = insight.generate
        insight.API_CALL_COUNT = 0

        def counting_generate(bundle):
            insight.API_CALL_COUNT += 1
            return {
                "verdict": "fair",
                "headline": "Reasonable pay for the risk.",
                "reasoning": "Stubbed.",
                "risks": ["Stubbed risk."],
                "timing_note": "Stubbed timing.",
                "better_alternative": "",
                "disagrees_with_guru": False,
            }

        insight.generate = counting_generate

    def tearDown(self):
        insight.generate = self._real_generate
        super().tearDown()

    def test_second_load_makes_zero_api_calls(self):
        first = self.client.get(f"/r/{self.rec_id}")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(insight.API_CALL_COUNT, 1, "first load should generate a verdict")

        second = self.client.get(f"/r/{self.rec_id}")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            insight.API_CALL_COUNT,
            1,
            "second load must serve the cached verdict and call the API zero times",
        )

    def test_material_spot_move_regenerates(self):
        self.client.get(f"/r/{self.rec_id}")
        self.assertEqual(insight.API_CALL_COUNT, 1)

        # Move spot well past the drift tolerance.
        moved = 320.0 * (1 + insight.SPOT_DRIFT_TOLERANCE * 3)
        market.get_chart = lambda symbol, range_key=market.DEFAULT_RANGE, force=False: fake_payload(
            spot=moved
        )

        self.client.get(f"/r/{self.rec_id}")
        self.assertEqual(
            insight.API_CALL_COUNT, 2, "a large spot move should invalidate the cached verdict"
        )

    def test_refresh_query_forces_regeneration(self):
        self.client.get(f"/r/{self.rec_id}")
        self.client.get(f"/r/{self.rec_id}?refresh_insight=1")
        self.assertEqual(insight.API_CALL_COUNT, 2)

    def test_missing_api_key_does_not_break_the_page(self):
        insight.generate = self._real_generate
        prev = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            response = self.client.get(f"/r/{self.rec_id}")
            self.assertEqual(response.status_code, 200)
            self.assertIn("ANTHROPIC_API_KEY is not set", response.text)
            # The computed metrics must still render - they do not need the API.
            self.assertIn("Annualised yield", response.text)
        finally:
            if prev is not None:
                os.environ["ANTHROPIC_API_KEY"] = prev


class TestPages(RouteTestCase):
    def test_board_renders_empty(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("No open calls yet", response.text)

    def test_chart_page_shows_the_delay_note(self):
        response = self.client.get("/chart?symbol=AAPL")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Delayed quote", response.text)

    def test_disclaimer_on_every_page(self):
        for path in ("/", "/chart?symbol=AAPL", "/scoreboard", "/login", "/history/AAPL"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Not financial advice", response.text)

    def test_history_page_renders(self):
        response = self.client.get("/history/AAPL")
        self.assertEqual(response.status_code, 200)

    def test_scoreboard_renders(self):
        response = self.client.get("/scoreboard")
        self.assertEqual(response.status_code, 200)

    def test_missing_recommendation_is_404(self):
        self.assertEqual(self.client.get("/r/9999").status_code, 404)


if __name__ == "__main__":
    unittest.main()
