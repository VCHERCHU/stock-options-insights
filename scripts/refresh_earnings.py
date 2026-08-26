"""Backfill the earnings calendar.

    python scripts/refresh_earnings.py                 # next 45 business days
    python scripts/refresh_earnings.py --days 20

Run this daily. Until a calendar day has actually been fetched, every contract
spanning it answers "unknown" rather than "no earnings" - which is correct, but
less useful than knowing.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import config  # noqa: E402

config.load_env()

from app import db, earnings  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=earnings.BACKFILL_HORIZON_DAYS)
    args = parser.parse_args()

    await db.init_db()
    today = dt.date.today()
    print(f"Fetching the earnings calendar for the next {args.days} days from {today}...")

    summary = await earnings.backfill(today, args.days)

    print(f"  days fetched      : {summary['days_fetched']}")
    print(f"  company rows      : {summary['rows_stored']}")
    print(f"  days unavailable  : {summary['days_unavailable']}")
    for err in summary["errors"]:
        print(f"  error: {err}")

    if summary["days_unavailable"]:
        print(
            "\nDays marked unavailable are simply not published yet. Contracts spanning\n"
            "them will report 'unknown', which is the honest answer - the calendar lists\n"
            "very few confirmed dates beyond about two weeks out."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
