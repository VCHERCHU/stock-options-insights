"""Settle expired contracts and record their outcomes.

    python scripts/settle.py              # settle everything past expiry
    python scripts/settle.py --dry-run    # show what would happen, change nothing

This is what makes the scoreboard mean anything: the outcome is read off the
market, not entered by the Guru who made the call. An expiry falling on a holiday
is settled against the last close on or before that date, which is how the option
itself would settle.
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

from app import db, market, metrics  # noqa: E402


async def settle_one(rec, dry_run: bool = False) -> str:
    expiry = dt.date.fromisoformat(rec["expiry"])
    symbol = rec["symbol"]
    try:
        close = await market.close_on_or_before(symbol, expiry)
    except market.MarketError as exc:
        return f"  #{rec['id']:<4} {symbol:6} SKIPPED - {exc}"

    # A put finishing at or above the strike expires worthless; below it, assigned.
    status = "expired_otm" if close >= rec["strike"] else "assigned"
    # One shared definition of the net, so this script cannot drift from the
    # scoreboard and the per-call outcome panel. Expired worthless, the net *is*
    # the premium kept.
    net = metrics.realised_net(
        rec["strike"], rec["premium"], close, rec["contracts"],
        assigned=status == "assigned",
    )

    if status == "assigned":
        detail = f"assigned, close {close:.2f} < strike {rec['strike']:.2f}, net {net:+,.2f}"
    else:
        detail = f"expired worthless, close {close:.2f} >= strike {rec['strike']:.2f}, kept {net:,.2f}"

    if dry_run:
        return f"  #{rec['id']:<4} {symbol:6} WOULD {status:12} {detail}"

    try:
        await db.settle_recommendation(rec["id"], close, status)
    except ValueError as exc:
        return f"  #{rec['id']:<4} {symbol:6} SKIPPED - {exc}"
    return f"  #{rec['id']:<4} {symbol:6} {status:12} {detail}"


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

    due = await db.list_due_for_settlement(asof)
    if not due:
        print(f"Nothing to settle as of {asof.isoformat()}.")
        return 0

    print(f"Settling {len(due)} contract(s) expired before {asof.isoformat()}:")
    for rec in due:
        print(await settle_one(rec, dry_run=args.dry_run))

    if args.dry_run:
        print("\nDry run - nothing was written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
