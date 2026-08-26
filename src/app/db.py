"""All database access. No SQL anywhere else in the app.

Every function is async and executes through app.backend, which is either local
SQLite or Cloudflare D1. The SQL below is identical for both - D1 speaks SQLite's
dialect - so moving to Workers did not mean rewriting these queries.

Two invariants this module enforces rather than merely documents:

1. A posted recommendation is immutable. There is no update_recommendation() and
   no delete. The only permitted mutations are settlement, which fills in the
   outcome, and marking it closed early, which appends a note. Without this the
   auto-scoring in Feature #2 measures nothing.
2. Comments are append-only, for the same reason.

Schema note: the table definitions live in migrations/0001_init.sql, which is
both applied to D1 by `wrangler d1 migrations apply` and read by init_db() for
local use. One definition, so the two databases cannot drift.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .backend import db_path, get_backend  # noqa: F401  (db_path re-exported)

VALID_ROLES = ("guru", "fellow")
VALID_STATUSES = ("open", "expired_otm", "assigned", "closed_early")

# src/app/db.py -> src/app -> src -> repo root
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def schema_sql() -> str:
    """The schema, read from the same migration file D1 uses."""
    path = MIGRATIONS_DIR / "0001_init.sql"
    return path.read_text(encoding="utf-8")


async def init_db() -> None:
    """Create tables locally. On D1 this is a no-op - see D1Backend.script.

    The schema file is only read for backends that can execute it. On Workers the
    migrations directory is not bundled (nothing there is needed at runtime), so
    reading it eagerly would raise where the call should simply do nothing.
    """
    backend = get_backend()
    if backend.name == "d1":
        return
    await backend.script(schema_sql())


# --------------------------------------------------------------------------- users


async def create_user(username: str, pw_hash: str, role: str) -> int:
    if role not in VALID_ROLES:
        raise ValueError(f"role must be one of {VALID_ROLES}, got {role!r}")
    result = await get_backend().execute(
        "INSERT INTO users (username, pw_hash, role, created_at) VALUES (?,?,?,?)",
        (username.strip().lower(), pw_hash, role, _now()),
    )
    return int(result.lastrowid)


async def get_user_by_username(username: str):
    return await get_backend().query_one(
        "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
    )


async def get_user(user_id: int):
    return await get_backend().query_one("SELECT * FROM users WHERE id = ?", (user_id,))


async def list_gurus():
    return await get_backend().query(
        "SELECT * FROM users WHERE role = 'guru' ORDER BY username"
    )


# ----------------------------------------------------------------- recommendations


async def create_recommendation(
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
    result = await get_backend().execute(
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
    return int(result.lastrowid)


_REC_SELECT = """
SELECT r.*, u.username AS guru_name
FROM recommendations r JOIN users u ON u.id = r.guru_id
"""


async def get_recommendation(rec_id: int):
    return await get_backend().query_one(_REC_SELECT + " WHERE r.id = ?", (rec_id,))


async def list_open_recommendations():
    """The active board."""
    return await get_backend().query(
        _REC_SELECT + " WHERE r.status = 'open' ORDER BY r.expiry ASC, r.created_at DESC"
    )


async def list_settled_for_symbol(symbol: str):
    """A ticker's history: everything that has left the active board, with outcomes."""
    return await get_backend().query(
        _REC_SELECT + " WHERE r.symbol = ? AND r.status != 'open' ORDER BY r.expiry DESC",
        (symbol.strip().upper(),),
    )


async def list_open_for_symbol(symbol: str):
    return await get_backend().query(
        _REC_SELECT + " WHERE r.symbol = ? AND r.status = 'open' ORDER BY r.expiry ASC",
        (symbol.strip().upper(),),
    )


async def list_symbols_with_history():
    rows = await get_backend().query(
        "SELECT DISTINCT symbol FROM recommendations ORDER BY symbol"
    )
    return [r["symbol"] for r in rows]


async def list_due_for_settlement(asof: dt.date):
    """Open recommendations whose expiry has passed."""
    return await get_backend().query(
        "SELECT * FROM recommendations WHERE status = 'open' AND expiry < ? ORDER BY expiry",
        (asof.isoformat(),),
    )


async def settle_recommendation(rec_id: int, settle_price: float, status: str) -> None:
    """Record the outcome. Only ever applied to a row still in 'open'."""
    if status not in ("expired_otm", "assigned"):
        raise ValueError(f"settlement status must be expired_otm or assigned, got {status!r}")
    result = await get_backend().execute(
        """UPDATE recommendations
           SET settle_price = ?, status = ?, settled_at = ?
           WHERE id = ? AND status = 'open'""",
        (float(settle_price), status, _now(), rec_id),
    )
    if result.rowcount == 0:
        raise ValueError(f"recommendation {rec_id} is not open; refusing to re-settle")


async def mark_closed_early(rec_id: int, note: str) -> None:
    """The one legitimate edit: an appended note, never a rewrite of the terms."""
    result = await get_backend().execute(
        """UPDATE recommendations
           SET status = 'closed_early', close_note = ?, settled_at = ?
           WHERE id = ? AND status = 'open'""",
        (note.strip(), _now(), rec_id),
    )
    if result.rowcount == 0:
        raise ValueError(f"recommendation {rec_id} is not open")


# ------------------------------------------------------------------------ comments


async def add_comment(recommendation_id: int, user_id: int, body: str) -> int:
    result = await get_backend().execute(
        "INSERT INTO comments (recommendation_id, user_id, body, created_at) VALUES (?,?,?,?)",
        (recommendation_id, user_id, body.strip(), _now()),
    )
    return int(result.lastrowid)


async def list_comments(recommendation_id: int):
    return await get_backend().query(
        """SELECT c.*, u.username, u.role
           FROM comments c JOIN users u ON u.id = c.user_id
           WHERE c.recommendation_id = ?
           ORDER BY c.created_at ASC""",
        (recommendation_id,),
    )


# ---------------------------------------------------------------------- price cache


async def get_cached_price(symbol: str, range_key: str):
    row = await get_backend().query_one(
        "SELECT payload_json, fetched_at FROM price_cache WHERE symbol = ? AND range_key = ?",
        (symbol.strip().upper(), range_key),
    )
    if row is None:
        return None
    return json.loads(row["payload_json"]), dt.datetime.fromisoformat(row["fetched_at"])


async def put_cached_price(symbol: str, range_key: str, payload: dict):
    now = dt.datetime.now(dt.timezone.utc)
    await get_backend().execute(
        """INSERT INTO price_cache (symbol, range_key, payload_json, fetched_at)
           VALUES (?,?,?,?)
           ON CONFLICT(symbol, range_key) DO UPDATE
             SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at""",
        (symbol.strip().upper(), range_key, json.dumps(payload), now.isoformat()),
    )
    return now


# ------------------------------------------------------------------ earnings dates


async def upsert_earnings(symbol: str, report_date: str, source: str) -> None:
    await get_backend().execute(
        """INSERT INTO earnings_calendar (symbol, report_date, source, fetched_at)
           VALUES (?,?,?,?)
           ON CONFLICT(symbol, report_date) DO UPDATE
             SET source = excluded.source, fetched_at = excluded.fetched_at""",
        (symbol.strip().upper(), report_date, source, _now()),
    )


async def record_calendar_fetch(calendar_date: str, row_count: int) -> None:
    await get_backend().execute(
        """INSERT INTO earnings_fetch_log (calendar_date, row_count, fetched_at)
           VALUES (?,?,?)
           ON CONFLICT(calendar_date) DO UPDATE
             SET row_count = excluded.row_count, fetched_at = excluded.fetched_at""",
        (calendar_date, int(row_count), _now()),
    )


async def earnings_dates_between(symbol: str, start: dt.date, end: dt.date):
    rows = await get_backend().query(
        """SELECT report_date FROM earnings_calendar
           WHERE symbol = ? AND report_date >= ? AND report_date <= ?
           ORDER BY report_date""",
        (symbol.strip().upper(), start.isoformat(), end.isoformat()),
    )
    return [r["report_date"] for r in rows]


async def calendar_days_fetched(start: dt.date, end: dt.date) -> set:
    rows = await get_backend().query(
        """SELECT calendar_date FROM earnings_fetch_log
           WHERE calendar_date >= ? AND calendar_date <= ?""",
        (start.isoformat(), end.isoformat()),
    )
    return {r["calendar_date"] for r in rows}


# -------------------------------------------------------------------------- insights


async def get_insight(recommendation_id: int):
    row = await get_backend().query_one(
        "SELECT * FROM insights WHERE recommendation_id = ?", (recommendation_id,)
    )
    if row is None:
        return None
    return {
        "payload": json.loads(row["payload_json"]),
        "model": row["model"],
        "spot_at_insight": row["spot_at_insight"],
        "created_at": row["created_at"],
    }


async def put_insight(recommendation_id: int, payload: dict, model: str, spot: float) -> None:
    await get_backend().execute(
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


async def guru_scoreboard():
    """Per-Guru settled outcomes. Hypothetical and educational, not a track record.

    Kept in SQL so the numbers cannot drift from the stored outcomes.

    `net` must match `metrics.realised_net`, which is the definition of record:
    an assigned call is measured from breakeven (`strike - premium`), because the
    premium is already inside breakeven. Do NOT compute the net in the template
    as `premium_collected - paper_loss` - that counts the premium twice, and is
    the bug this column was added to fix. `paper_loss` is a display figure and is
    clamped at zero here so it agrees with the per-call outcome panel.
    """
    return await get_backend().query(
        """
        SELECT u.id AS guru_id,
               u.username,
               COUNT(r.id)                                              AS settled_calls,
               SUM(CASE WHEN r.status = 'expired_otm' THEN 1 ELSE 0 END) AS kept,
               SUM(CASE WHEN r.status = 'assigned'    THEN 1 ELSE 0 END) AS assigned,
               SUM(r.premium * r.contracts * 100)                       AS premium_collected,
               SUM(CASE WHEN r.status = 'assigned'
                        THEN MAX((r.strike - r.premium) - r.settle_price, 0)
                             * r.contracts * 100
                        ELSE 0 END)                                     AS paper_loss,
               SUM(CASE WHEN r.status = 'assigned'
                        THEN (r.settle_price - (r.strike - r.premium))
                             * r.contracts * 100
                        ELSE r.premium * r.contracts * 100 END)         AS net
        FROM users u
        LEFT JOIN recommendations r
               ON r.guru_id = u.id AND r.status IN ('expired_otm','assigned')
        WHERE u.role = 'guru'
        GROUP BY u.id, u.username
        ORDER BY u.username
        """
    )
