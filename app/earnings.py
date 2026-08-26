"""Earnings dates from Nasdaq's calendar, and the three-state answer built on it.

The source is date-indexed, not symbol-indexed: you ask "who reports on
2026-08-27" and get a list. So we backfill a window of days into
earnings_calendar and answer symbol questions from there.

The constraint that shapes this whole module is coverage thinning with distance.
Measured against the live endpoint: 59 companies listed one day out, 25 at seven
days, 9 at twenty-one, 4 at thirty, 3 at forty-five, and `data: null` beyond
about sixty days. Most companies simply have no confirmed date more than a few
weeks ahead.

So a ticker's absence from the calendar is NOT evidence that it has no earnings
before expiry. Past the dense horizon we must answer "unknown" and say so.
Answering "no" there would let Feature #3 clear a trade with earnings sitting
inside it - the exact failure the feature exists to prevent.

Three states:
    yes     - found a report date in (asof, expiry]. Trustworthy.
    no      - not found, every calendar day in the window was actually fetched,
              and expiry is inside the dense horizon.
    unknown - anything else. Say "could not confirm", never "no earnings".
"""

from __future__ import annotations

import datetime as dt

import httpx

from . import db

CALENDAR_URL = "https://api.nasdaq.com/api/calendar/earnings"
SOURCE = "nasdaq"

# Inside this many days the calendar is dense enough that an absence is
# meaningful. Beyond it, absence tells us nothing. Measured, not guessed - see
# the module docstring.
DENSE_HORIZON_DAYS = 14

# Nothing useful is published past this, so the backfill stops here.
BACKFILL_HORIZON_DAYS = 45

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

YES, NO, UNKNOWN = "yes", "no", "unknown"


class EarningsFetchError(RuntimeError):
    """Raised when the calendar cannot be reached."""


def business_days(start: dt.date, end: dt.date):
    """Weekdays in (start, end] inclusive of end, exclusive of start.

    Weekends are skipped because US issuers do not report on them, and the
    endpoint returns a clean empty list for those dates anyway.
    """
    days = []
    day = start + dt.timedelta(days=1)
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += dt.timedelta(days=1)
    return days


def fetch_calendar_day(day: dt.date) -> int:
    """Fetch one calendar day into the DB. Returns the number of rows stored.

    A day is recorded in earnings_fetch_log ONLY when the endpoint actually
    returned a rows list - including an empty one, which is a real answer for a
    weekend or a quiet day. When `data` comes back null the calendar simply has
    not been populated that far out, so the day is deliberately left unrecorded
    and continues to count as unknown.
    """
    try:
        response = httpx.get(
            CALENDAR_URL,
            params={"date": day.isoformat()},
            headers=_HEADERS,
            timeout=25.0,
            follow_redirects=True,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPError as exc:
        raise EarningsFetchError(f"Could not reach the earnings calendar: {exc}") from exc
    except ValueError as exc:
        raise EarningsFetchError("The earnings calendar returned invalid JSON.") from exc

    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        # data: null - not populated this far ahead. Leave the day unrecorded.
        return 0

    rows = data["rows"]
    stored = 0
    for row in rows:
        symbol = (row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        db.upsert_earnings(symbol, day.isoformat(), SOURCE)
        stored += 1

    db.record_calendar_fetch(day.isoformat(), stored)
    return stored


def backfill(asof: dt.date = None, horizon_days: int = BACKFILL_HORIZON_DAYS) -> dict:
    """Pull the next `horizon_days` of business days. Safe to re-run."""
    asof = asof or dt.date.today()
    end = asof + dt.timedelta(days=horizon_days)
    summary = {"days_fetched": 0, "rows_stored": 0, "days_unavailable": 0, "errors": []}

    for day in business_days(asof - dt.timedelta(days=1), end):
        try:
            stored = fetch_calendar_day(day)
        except EarningsFetchError as exc:
            summary["errors"].append(f"{day.isoformat()}: {exc}")
            continue
        if stored == 0 and day.isoformat() not in db.calendar_days_fetched(day, day):
            summary["days_unavailable"] += 1
        else:
            summary["days_fetched"] += 1
            summary["rows_stored"] += stored
    return summary


def earnings_status(
    symbol: str,
    expiry: dt.date,
    asof: dt.date = None,
    manual_override=None,
) -> dict:
    """The three-state answer for one contract.

    `manual_override` is the Guru's checkbox: 1 means they can see earnings
    before expiry on their broker's calendar, 0 means they have checked and there
    are none. It wins over the calendar, because the Guru has a better source
    than we do. None means they did not say.

    Returns {status, detail, dates, source}.
    """
    asof = asof or dt.date.today()
    symbol = (symbol or "").strip().upper()

    if manual_override is not None:
        if int(manual_override) == 1:
            return {
                "status": YES,
                "detail": "The Guru flagged earnings before expiry.",
                "dates": [],
                "source": "guru",
            }
        return {
            "status": NO,
            "detail": "The Guru confirmed no earnings before expiry.",
            "dates": [],
            "source": "guru",
        }

    if expiry <= asof:
        return {
            "status": UNKNOWN,
            "detail": "Expiry is not in the future.",
            "dates": [],
            "source": SOURCE,
        }

    found = db.earnings_dates_between(symbol, asof + dt.timedelta(days=1), expiry)
    if found:
        return {
            "status": YES,
            "detail": "Earnings reported on " + ", ".join(found) + ", before expiry.",
            "dates": found,
            "source": SOURCE,
        }

    # Nothing found. Whether that means "no" or "unknown" depends entirely on
    # whether we can trust the coverage over this window.
    wanted = business_days(asof, expiry)
    fetched = db.calendar_days_fetched(asof, expiry)
    missing = [d for d in wanted if d.isoformat() not in fetched]

    if missing:
        return {
            "status": UNKNOWN,
            "detail": (
                f"{len(missing)} of {len(wanted)} calendar days in this window have not "
                "been checked yet. Run scripts/refresh_earnings.py."
            ),
            "dates": [],
            "source": SOURCE,
        }

    days_out = (expiry - asof).days
    if days_out > DENSE_HORIZON_DAYS:
        return {
            "status": UNKNOWN,
            "detail": (
                f"Expiry is {days_out} days out. The calendar only lists a handful of "
                "confirmed dates beyond about two weeks, so no entry found does not "
                "mean no earnings. Check your broker's calendar."
            ),
            "dates": [],
            "source": SOURCE,
        }

    return {
        "status": NO,
        "detail": (
            f"No earnings found in the {days_out} days to expiry, and the calendar is "
            "well populated over that window."
        ),
        "dates": [],
        "source": SOURCE,
    }
