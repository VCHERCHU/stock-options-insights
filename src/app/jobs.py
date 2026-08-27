"""The two jobs that have to run daily, in one place.

They run from two callers - `scripts/settle.py` and `scripts/refresh_earnings.py`
locally, and the Worker's `scheduled` handler against remote D1 - so the logic
lives here rather than in either. A settlement rule that differed between a
laptop and the deployed cron would corrupt the scoreboard quietly, which is the
one failure this app cannot tolerate.

Every function returns a summary dict carrying `lines`: human-readable text the
CLI prints and the Worker writes to its log. Neither caller formats anything
itself, so the two reports read identically.
"""

from __future__ import annotations

import datetime as dt

from . import db, earnings, market, metrics


async def settle_one(rec, dry_run: bool = False) -> str:
    """Settle a single expired contract. Returns one line describing what happened."""
    expiry = dt.date.fromisoformat(rec["expiry"])
    symbol = rec["symbol"]
    try:
        close = await market.close_on_or_before(symbol, expiry)
    except market.MarketError as exc:
        return f"  #{rec['id']:<4} {symbol:6} SKIPPED - {exc}"

    # A put finishing at or above the strike expires worthless; below it, assigned.
    status = "expired_otm" if close >= rec["strike"] else "assigned"
    # One shared definition of the net, so this job cannot drift from the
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


async def settle_due(asof: dt.date = None, dry_run: bool = False) -> dict:
    """Settle every open contract whose expiry has passed.

    `asof` defaults to today. Settlement is strictly `expiry < asof`, so a Friday
    expiry is settled from Saturday onwards - by which point that day's close is
    final rather than a quote still moving.
    """
    asof = asof or dt.date.today()
    due = await db.list_due_for_settlement(asof)

    if not due:
        return {
            "asof": asof.isoformat(),
            "settled": 0,
            "dry_run": dry_run,
            "lines": [f"Nothing to settle as of {asof.isoformat()}."],
        }

    lines = [f"Settling {len(due)} contract(s) expired before {asof.isoformat()}:"]
    for rec in due:
        lines.append(await settle_one(rec, dry_run=dry_run))
    if dry_run:
        lines.append("Dry run - nothing was written.")

    return {
        "asof": asof.isoformat(),
        "settled": len(due),
        "dry_run": dry_run,
        "lines": lines,
    }


async def refresh_earnings(
    asof: dt.date = None, horizon_days: int = earnings.BACKFILL_HORIZON_DAYS
) -> dict:
    """Pull the earnings calendar forward. Safe to re-run; safe to miss a day."""
    asof = asof or dt.date.today()
    summary = await earnings.backfill(asof, horizon_days)

    lines = [
        f"Fetched the earnings calendar for the next {horizon_days} days from {asof.isoformat()}:",
        f"  days fetched      : {summary['days_fetched']}",
        f"  company rows      : {summary['rows_stored']}",
        f"  days unavailable  : {summary['days_unavailable']}",
    ]
    lines.extend(f"  error: {err}" for err in summary["errors"])

    return {**summary, "asof": asof.isoformat(), "horizon_days": horizon_days, "lines": lines}


# --------------------------------------------------------------------------- cron

# These strings are matched byte-for-byte against `triggers.crons` in
# wrangler.jsonc: Cloudflare hands the scheduled handler the expression that
# fired, and that is the only thing distinguishing one trigger from the other.
# Change one and you must change both, which is what `run_cron` raising on an
# unrecognised expression is there to catch - a silent no-op would leave the
# scoreboard un-settled with nothing in the logs to say so.
#
# Both run in the small hours UTC, after the previous US session has closed and
# its daily bar is final. Settlement is `expiry < today`, so nothing is ever
# settled against a price that is still moving.
EARNINGS_CRON = "0 6 * * *"
SETTLE_CRON = "20 6 * * *"


async def run_cron(cron: str) -> dict:
    """Dispatch a Cron Trigger to its job. Called by the Worker's scheduled handler."""
    if cron == EARNINGS_CRON:
        return await refresh_earnings()
    if cron == SETTLE_CRON:
        return await settle_due()
    raise ValueError(
        f"no job registered for cron {cron!r}; "
        f"known: {EARNINGS_CRON!r} (earnings), {SETTLE_CRON!r} (settle)"
    )
