"""Settle expired contracts and record their outcomes.

    python scripts/settle.py              # settle everything past expiry
    python scripts/settle.py --dry-run    # show what would happen, change nothing

This is what makes the scoreboard mean anything: the outcome is read off the
market, not entered by the Guru who made the call. An expiry falling on a holiday
is settled against the last close on or before that date, which is how the option
itself would settle.

The rule itself lives in app/jobs.py, because the deployed Worker runs it on a
Cron Trigger against D1 and the two must not drift.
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

from app import db, jobs  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--asof",
        default=None,
        help="Settle contracts expiring before this ISO date (default: today).",
    )
    args = parser.parse_args()

    await db.init_db()
    asof = dt.date.fromisoformat(args.asof) if args.asof else dt.date.today()

    summary = await jobs.settle_due(asof, dry_run=args.dry_run)
    for line in summary["lines"]:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
