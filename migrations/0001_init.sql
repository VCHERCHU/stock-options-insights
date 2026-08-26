-- Schema for Stock Options Insights.
--
-- Single source of truth for both databases: applied to Cloudflare D1 by
-- `wrangler d1 migrations apply`, and read by app.db.init_db() for local SQLite.
-- Keeping one file means the two cannot drift.
--
-- D1 constraints observed here: no PRAGMA statements (set locally by the SQLite
-- backend instead), and every statement must stand alone.

CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT    NOT NULL UNIQUE,
    pw_hash     TEXT    NOT NULL,
    role        TEXT    NOT NULL CHECK (role IN ('guru', 'fellow')),
    created_at  TEXT    NOT NULL
);

-- A posted recommendation is immutable. Settlement fills in the outcome columns;
-- close_note is appended. Nothing rewrites the terms, because the scoreboard is
-- only meaningful if the call cannot be edited after the fact.
CREATE TABLE IF NOT EXISTS recommendations (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    guru_id              INTEGER NOT NULL REFERENCES users(id),
    symbol               TEXT    NOT NULL,
    strike               REAL    NOT NULL CHECK (strike > 0),
    premium              REAL    NOT NULL CHECK (premium >= 0),
    expiry               TEXT    NOT NULL,
    contracts            INTEGER NOT NULL CHECK (contracts >= 1),
    spot_at_post         REAL    NOT NULL CHECK (spot_at_post > 0),
    rationale            TEXT    NOT NULL,
    earnings_flag_manual INTEGER,
    created_at           TEXT    NOT NULL,
    status               TEXT    NOT NULL DEFAULT 'open'
                                 CHECK (status IN ('open','expired_otm','assigned','closed_early')),
    settle_price         REAL,
    settled_at           TEXT,
    close_note           TEXT
);

CREATE INDEX IF NOT EXISTS idx_rec_status ON recommendations(status);
CREATE INDEX IF NOT EXISTS idx_rec_symbol ON recommendations(symbol);
CREATE INDEX IF NOT EXISTS idx_rec_guru   ON recommendations(guru_id);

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

-- Which calendar days were actually pulled, so "no rows for this day" can be told
-- apart from "never looked at this day". Absence of evidence is not evidence of
-- absence, and the three-state earnings answer depends on that distinction.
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
