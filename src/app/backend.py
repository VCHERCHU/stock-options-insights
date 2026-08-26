"""Two ways to execute the same SQL: local SQLite, or Cloudflare D1.

D1 speaks SQLite's dialect, so every SQL string in db.py is byte-identical
between the two. Only the execution API differs - D1 is async and reached through
a Worker binding, SQLite is a synchronous local file. That is the whole reason
this module exists, and the reason the port did not become a rewrite of all 28
queries.

Both backends normalise rows to plain dicts. sqlite3.Row and D1's JS objects both
support ["key"] access, but only dicts behave identically for `.get()`, equality
and truthiness, and the templates read rows by key either way.

The active backend lives in a ContextVar so that db.py functions do not each need
an extra argument. On Workers a middleware sets it per request from the binding;
locally it defaults to the SQLite file.
"""

from __future__ import annotations

import contextvars
import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = "data.db"

_current = contextvars.ContextVar("soi_backend", default=None)


class Result:
    """Outcome of a write: how many rows changed, and the new id if inserting."""

    __slots__ = ("rowcount", "lastrowid")

    def __init__(self, rowcount: int = 0, lastrowid=None):
        self.rowcount = rowcount
        self.lastrowid = lastrowid


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH", DEFAULT_DB_PATH))


class SqliteBackend:
    """Local file-backed SQLite. Used for development and by the test suite."""

    name = "sqlite"

    def __init__(self, path=None):
        self._path = Path(path) if path else None

    def _connect(self):
        conn = sqlite3.connect(self._path or db_path())
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    async def query(self, sql: str, params=()) -> list:
        conn = self._connect()
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    async def query_one(self, sql: str, params=()):
        rows = await self.query(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params=()) -> Result:
        conn = self._connect()
        try:
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            return Result(cur.rowcount, cur.lastrowid)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def script(self, sql: str) -> None:
        """Run a multi-statement script. Only meaningful locally: on D1 the schema
        is applied with `wrangler d1 migrations apply`, not at runtime."""
        conn = self._connect()
        try:
            conn.executescript(sql)
            conn.execute("PRAGMA journal_mode = WAL")
            conn.commit()
        finally:
            conn.close()


class D1Backend:
    """Cloudflare D1, reached through a Worker binding.

    D1 has no multi-statement script and no PRAGMA support, so `script` is a
    deliberate no-op - the schema is applied out of band by
    `wrangler d1 migrations apply`. Silently running nothing is correct here; the
    alternative is a runtime error on every cold start.
    """

    name = "d1"

    def __init__(self, binding):
        self._db = binding

    @staticmethod
    def _to_py(value):
        """Convert a JsProxy from the Workers runtime into native Python."""
        to_py = getattr(value, "to_py", None)
        return to_py() if callable(to_py) else value

    async def query(self, sql: str, params=()) -> list:
        stmt = self._db.prepare(sql)
        if params:
            stmt = stmt.bind(*params)
        raw = self._to_py(await stmt.all())
        results = raw.get("results") if isinstance(raw, dict) else None
        return [dict(r) for r in (results or [])]

    async def query_one(self, sql: str, params=()):
        rows = await self.query(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params=()) -> Result:
        stmt = self._db.prepare(sql)
        if params:
            stmt = stmt.bind(*params)
        raw = self._to_py(await stmt.run())
        meta = (raw.get("meta") or {}) if isinstance(raw, dict) else {}
        # D1 reports "changes" and "last_row_id"; mirror the sqlite3 cursor names
        # so db.py does not have to care which backend answered.
        return Result(int(meta.get("changes") or 0), meta.get("last_row_id"))

    async def script(self, sql: str) -> None:
        return None


def set_backend(backend) -> None:
    _current.set(backend)


def get_backend():
    backend = _current.get()
    if backend is None:
        backend = SqliteBackend()
        _current.set(backend)
    return backend


def reset_backend() -> None:
    """Drop the cached backend. Tests call this after moving DB_PATH."""
    _current.set(None)
