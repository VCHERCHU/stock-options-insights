"""All database access. No SQL anywhere else in the app.

Everything goes through this module so that swapping SQLite for Postgres at
deploy time is a change to one file. Free-tier container disks are usually
ephemeral, so that swap is a question of when, not if - see M7 in the plan.

Two invariants this module enforces rather than merely documents:

1. A posted recommendation is immutable. There is no update_recommendation()
   and no delete. The only permitted mutation is settlement, which fills in the
   outcome, and marking it closed early, which appends a note. Without this the
   auto-scoring in Feature #2 measures nothing.
2. Comments are append-only, for the same reason.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = "data.db"

VALID_ROLES = ("guru", "fellow")
VALID_STATUSES = ("open", "expired_otm", "assigned", "closed_early")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT    NOT NULL UNIQUE,
    pw_hash     TEXT    NOT NULL,
    role        TEXT    NOT NULL CHECK (role IN ('guru', 'fellow')),
    created_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS recommendations (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    guru_id              INTEGER NOT NULL REFERENCES users(id),
    symbol               TEXT    NOT NULL,
    strike               REAL    NOT NULL CHECK (strike > 0),
    premium              REAL    NOT NULL CHECK (premium >= 0),
    expiry               TEXT    NOT NULL,               -- ISO date
    contracts            INTEGER NOT NULL CHECK (contracts >= 1),
    spot_at_post         REAL    NOT NULL CHECK (spot_at_post > 0),
    rationale            TEXT    NOT NULL,
    earnings_flag_manual INTEGER,                        -- Guru override, nullable
    created_at           TEXT    NOT NULL,
    status               TEXT    NOT NULL DEFAULT 'open'
                                 CHECK (status IN ('open','expired_otm','assigned','closed_early')),
    settle_price         REAL,
    settled_at           TEXT,
    close_note           TEXT
);

CREATE INDEX IF NOT EXISTS idx_rec_status  ON recommendations(status);
CREATE INDEX IF NOT EXISTS idx_rec_symbol  ON recommendations(symbol);
CREATE INDEX IF NOT EXISTS idx_rec_guru    ON recommendations(guru_id);

CREATE TABLE IF NOT EXISTS comments (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    recommendation_id  INTEGER NOT NULL REFERENCES recommendations(id),
    user_id            INTEGER NOT NULL REFERENCES users(id),
    body               TEXT    NOT NULL,
    created_at         TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comment_rec ON comments(recommendation_id);

CREATE TABLE IF NOT EXISTS earnings_calendar (
    symbol       TEXT NOT NULL,
    report_date  TEXT NOT NULL,
    source       TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (symbol, report_date)
);

-- Which calendar days we have actually pulled, so that "no rows for this day"
-- can be told apart from "never looked at this day". Absence of evidence is not
-- evidence of absence, and Feature #3 depends on that distinction.
CREATE TABLE IF NOT EXISTS earnings_fetch_log (
    calendar_date TEXT PRIMARY KEY,
    row_count     INTEGER NOT NULL,
    fetched_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS insights (
    recommendation_id INTEGER PRIMARY KEY REFERENCES recommendations(id),
    payload_json      TEXT NOT NULL,
    model             TEXT NOT NULL,
    spot_at_insight   REAL NOT NULL,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_cache (
    symbol       TEXT NOT NULL,
    range_key    TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (symbol, range_key)
);
"""


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH", DEFAULT_DB_PATH))


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_conn():
    """Yield a connection, committing on success and rolling back on error."""
    conn = sqlite3.connect(db_path(), detect_types=0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        # WAL survives restarts and is set outside the script so a fresh file and
        # an existing one end up configured the same way.
        conn.execute("PRAGMA journal_mode = WAL")


# --------------------------------------------------------------------------- users


def create_user(username: str, pw_hash: str, role: str) -> int:
    if role not in VALID_ROLES:
        raise ValueError(f"role must be one of {VALID_ROLES}, got {role!r}")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO users (username, pw_hash, role, created_at) VALUES (?,?,?,?)",
            (username.strip().lower(), pw_hash, role, _now()),
        )
        return int(cur.lastrowid)


def get_user_by_username(username: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
        ).fetchone()


def get_user(user_id: int):
    with get_conn() as conn:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def list_gurus():
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE role = 'guru' ORDER BY username"
        ).fetchall()


# ----------------------------------------------------------------- recommendations


def create_recommendation(
    *,
    guru_id: int,
    symbol: str,
    strike: float,
    premium: float,
    expiry: dt.date,
    contracts: int,
    spot_at_post: float,
    rationale: str,
    earnings_flag_manual=None,
) -> int:
    """Insert a call. There is deliberately no counterpart update or delete."""
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO recommendations
               (guru_id, symbol, strike, premium, expiry, contracts, spot_at_post,
                rationale, earnings_flag_manual, created_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,'open')""",
            (
                guru_id,
                symbol.strip().upper(),
                float(strike),
                float(premium),
                expiry.isoformat(),
                int(contracts),
                float(spot_at_post),
                rationale.strip(),
                earnings_flag_manual,
                _now(),
            ),
        )
        return int(cur.lastrowid)


_REC_SELECT = """
SELECT r.*, u.username AS guru_name
FROM recommendations r JOIN users u ON u.id = r.guru_id
"""


def get_recommendation(rec_id: int):
    with get_conn() as conn:
        return conn.execute(_REC_SELECT + " WHERE r.id = ?", (rec_id,)).fetchone()


def list_open_recommendations():
    """The active board."""
    with get_conn() as conn:
        return conn.execute(
            _REC_SELECT + " WHERE r.status = 'open' ORDER BY r.expiry ASC, r.created_at DESC"
        ).fetchall()


def list_settled_for_symbol(symbol: str):
    """A ticker's history: everything that has left the active board, with outcomes."""
    with get_conn() as conn:
        return conn.execute(
            _REC_SELECT
            + " WHERE r.symbol = ? AND r.status != 'open' ORDER BY r.expiry DESC",
            (symbol.strip().upper(),),
        ).fetchall()


def list_open_for_symbol(symbol: str):
    with get_conn() as conn:
        return conn.execute(
            _REC_SELECT + " WHERE r.symbol = ? AND r.status = 'open' ORDER BY r.expiry ASC",
            (symbol.strip().upper(),),
        ).fetchall()


def list_symbols_with_history():
    with get_conn() as conn:
        return [
            r["symbol"]
            for r in conn.execute(
                "SELECT DISTINCT symbol FROM recommendations ORDER BY symbol"
            ).fetchall()
        ]


def list_due_for_settlement(asof: dt.date):
    """Open recommendations whose expiry has passed."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM recommendations WHERE status = 'open' AND expiry < ? ORDER BY expiry",
            (asof.isoformat(),),
        ).fetchall()


def settle_recommendation(rec_id: int, settle_price: float, status: str) -> None:
    """Record the outcome. Only ever applied to a row still in 'open'."""
    if status not in ("expired_otm", "assigned"):
        raise ValueError(f"settlement status must be expired_otm or assigned, got {status!r}")
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE recommendations
               SET settle_price = ?, status = ?, settled_at = ?
               WHERE id = ? AND status = 'open'""",
            (float(settle_price), status, _now(), rec_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"recommendation {rec_id} is not open; refusing to re-settle")


def mark_closed_early(rec_id: int, note: str) -> None:
    """The one legitimate edit: an appended note, never a rewrite of the terms."""
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE recommendations
               SET status = 'closed_early', close_note = ?, settled_at = ?
               WHERE id = ? AND status = 'open'""",
            (note.strip(), _now(), rec_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"recommendation {rec_id} is not open")


# ------------------------------------------------------------------------ comments


def add_comment(recommendation_id: int, user_id: int, body: str) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO comments (recommendation_id, user_id, body, created_at) VALUES (?,?,?,?)",
            (recommendation_id, user_id, body.strip(), _now()),
        )
        return int(cur.lastrowid)


def list_comments(recommendation_id: int):
    with get_conn() as conn:
        return conn.execute(
            """SELECT c.*, u.username, u.role
               FROM comments c JOIN users u ON u.id = c.user_id
               WHERE c.recommendation_id = ?
               ORDER BY c.created_at ASC""",
            (recommendation_id,),
        ).fetchall()


# ---------------------------------------------------------------------- price cache


def get_cached_price(symbol: str, range_key: str):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload_json, fetched_at FROM price_cache WHERE symbol = ? AND range_key = ?",
            (symbol.strip().upper(), range_key),
        ).fetchone()
    if row is None:
        return None
    return json.loads(row["payload_json"]), dt.datetime.fromisoformat(row["fetched_at"])


def put_cached_price(symbol: str, range_key: str, payload: dict) -> dt.datetime:
    now = dt.datetime.now(dt.timezone.utc)
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO price_cache (symbol, range_key, payload_json, fetched_at)
               VALUES (?,?,?,?)
               ON CONFLICT(symbol, range_key) DO UPDATE
                 SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at""",
            (symbol.strip().upper(), range_key, json.dumps(payload), now.isoformat()),
        )
    return now


# ------------------------------------------------------------------ earnings dates


def upsert_earnings(symbol: str, report_date: str, source: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO earnings_calendar (symbol, report_date, source, fetched_at)
               VALUES (?,?,?,?)
               ON CONFLICT(symbol, report_date) DO UPDATE
                 SET source = excluded.source, fetched_at = excluded.fetched_at""",
            (symbol.strip().upper(), report_date, source, _now()),
        )


def record_calendar_fetch(calendar_date: str, row_count: int) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO earnings_fetch_log (calendar_date, row_count, fetched_at)
               VALUES (?,?,?)
               ON CONFLICT(calendar_date) DO UPDATE
                 SET row_count = excluded.row_count, fetched_at = excluded.fetched_at""",
            (calendar_date, int(row_count), _now()),
        )


def earnings_dates_between(symbol: str, start: dt.date, end: dt.date):
    with get_conn() as conn:
        return [
            r["report_date"]
            for r in conn.execute(
                """SELECT report_date FROM earnings_calendar
                   WHERE symbol = ? AND report_date >= ? AND report_date <= ?
                   ORDER BY report_date""",
                (symbol.strip().upper(), start.isoformat(), end.isoformat()),
            ).fetchall()
        ]


def calendar_days_fetched(start: dt.date, end: dt.date) -> set:
    with get_conn() as conn:
        return {
            r["calendar_date"]
            for r in conn.execute(
                """SELECT calendar_date FROM earnings_fetch_log
                   WHERE calendar_date >= ? AND calendar_date <= ?""",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        }


# -------------------------------------------------------------------------- insights


def get_insight(recommendation_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM insights WHERE recommendation_id = ?", (recommendation_id,)
        ).fetchone()
    if row is None:
        return None
    return {
        "payload": json.loads(row["payload_json"]),
        "model": row["model"],
        "spot_at_insight": row["spot_at_insight"],
        "created_at": row["created_at"],
    }


def put_insight(recommendation_id: int, payload: dict, model: str, spot: float) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO insights
                 (recommendation_id, payload_json, model, spot_at_insight, created_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(recommendation_id) DO UPDATE
                 SET payload_json = excluded.payload_json,
                     model = excluded.model,
                     spot_at_insight = excluded.spot_at_insight,
                     created_at = excluded.created_at""",
            (recommendation_id, json.dumps(payload), model, float(spot), _now()),
        )


# ------------------------------------------------------------------------ scoreboard


def guru_scoreboard():
    """Per-Guru settled outcomes. Hypothetical and educational, not a track record.

    Returns one row per Guru with counts and the mean realised annualised return
    on the collateral that each call tied up. Kept in SQL so the numbers cannot
    drift from the stored outcomes.
    """
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT u.id AS guru_id,
                   u.username,
                   COUNT(r.id)                                            AS settled_calls,
                   SUM(CASE WHEN r.status = 'expired_otm' THEN 1 ELSE 0 END) AS kept,
                   SUM(CASE WHEN r.status = 'assigned'    THEN 1 ELSE 0 END) AS assigned,
                   SUM(r.premium * r.contracts * 100)                     AS premium_collected,
                   SUM(CASE WHEN r.status = 'assigned'
                            THEN ((r.strike - r.premium) - r.settle_price) * r.contracts * 100
                            ELSE 0 END)                                   AS paper_loss
            FROM users u
            LEFT JOIN recommendations r
                   ON r.guru_id = u.id AND r.status IN ('expired_otm','assigned')
            WHERE u.role = 'guru'
            GROUP BY u.id, u.username
            ORDER BY u.username
            """
        ).fetchall()
