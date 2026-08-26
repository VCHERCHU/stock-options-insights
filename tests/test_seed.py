"""The remote-D1 seed path.

`scripts/seed.py --sql` is the only way a freshly published Worker gets its first
Guru: the app has no signup route, and D1 is only reachable through wrangler. If
this emits SQL that D1 rejects - or a hash the login route will not accept -
the deployment is locked out of itself, so it is checked against the real schema
rather than eyeballed.
"""

import importlib.util
import sqlite3
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from app import auth  # noqa: E402


def _load_seed_module():
    """Import scripts/seed.py, which is a script rather than an installed module."""
    spec = importlib.util.spec_from_file_location("seed_script", REPO_ROOT / "scripts" / "seed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _load_seed_module()


class TestSeedSql(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript((REPO_ROOT / "migrations" / "0001_init.sql").read_text(encoding="utf-8"))

    def tearDown(self):
        self.conn.close()

    def test_the_generated_sql_applies_to_the_real_schema(self):
        self.conn.executescript(seed.seed_sql([("guru", "guru-password", "guru")]))

        rows = self.conn.execute("SELECT username, role FROM users").fetchall()
        self.assertEqual(rows, [("guru", "guru")])

    def test_re_running_is_a_no_op(self):
        sql = seed.seed_sql([("guru", "guru-password", "guru")])
        self.conn.executescript(sql)
        self.conn.executescript(sql)

        self.assertEqual(self.conn.execute("SELECT count(*) FROM users").fetchone()[0], 1)

    def test_the_seeded_hash_is_the_one_login_checks(self):
        self.conn.executescript(seed.seed_sql([("guru", "guru-password", "guru")]))

        stored = self.conn.execute("SELECT pw_hash FROM users").fetchone()[0]
        self.assertTrue(auth.verify_password("guru-password", stored))
        self.assertFalse(auth.verify_password("not-the-password", stored))

    def test_the_password_itself_is_never_written_to_the_sql(self):
        sql = seed.seed_sql([("guru", "hunter2-hunter2", "guru")])

        self.assertNotIn("hunter2-hunter2", sql)

    def test_an_apostrophe_in_a_password_does_not_break_the_file(self):
        """Doubling the quote is the whole fix, and it is easy to lose in an edit."""
        self.conn.executescript(seed.seed_sql([("guru", "it's-a-password", "guru")]))

        stored = self.conn.execute("SELECT pw_hash FROM users").fetchone()[0]
        self.assertTrue(auth.verify_password("it's-a-password", stored))

    def test_the_username_is_normalised_the_way_the_app_does_it(self):
        """db.create_user lower-cases and strips; login looks the username up the
        same way, so a seeded 'Guru' would otherwise be unreachable."""
        self.conn.executescript(seed.seed_sql([("  Guru  ", "guru-password", "guru")]))

        self.assertEqual(self.conn.execute("SELECT username FROM users").fetchone()[0], "guru")

    def test_a_bad_role_is_refused_before_it_reaches_sql(self):
        """OR IGNORE hides a CHECK violation as thoroughly as a duplicate, so the
        schema alone would let a typo'd role apply cleanly and seed nobody."""
        with self.assertRaises(ValueError):
            seed.seed_sql([("someone", "a-password", "wizard")])


if __name__ == "__main__":
    unittest.main()
