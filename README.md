# Stock Options Insights

An educational tool for deciding **which strike to sell a cash-secured put at, for
how much premium, and when**.

A **Guru** posts a call; **Fellows** read it with the full metrics attached, not
just a verdict; an AI layer reviews the numbers and is allowed to disagree; and
every call is scored automatically at expiry so a good Guru can be told apart from
a lucky one.

> **Not financial advice.** Educational only. Options can lose more than the
> premium collected. Every figure here is hypothetical and excludes commissions,
> taxes and slippage.

## Run it

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Linux/macOS: .venv/bin/python

cp .env.example .env          # then fill it in - see below
.venv/Scripts/python scripts/seed.py                       # creates a Guru and a Fellow
.venv/Scripts/python scripts/refresh_earnings.py           # pull the earnings calendar
.venv/Scripts/python -m uvicorn app.main:app --reload --port 8791
```

Then open <http://127.0.0.1:8791>.

`.env` needs two values:

```ini
SESSION_SECRET=          # python -c "import secrets; print(secrets.token_urlsafe(48))"
ANTHROPIC_API_KEY=       # only needed for the AI review; everything else works without it
DB_PATH=data.db          # optional
```

Without an API key the app runs fine — the computed metrics do not depend on it,
and the AI panel says it is unconfigured.

## Tests

```bash
.venv/Scripts/python -m unittest discover -s tests
```

81 tests, stdlib `unittest`, no network. The metrics tests assert hand-computed
values (with the arithmetic written out in comments) rather than whatever the code
happens to return.

## The three features

| # | Feature | Where |
| --- | --- | --- |
| 1 | Price and chart history, refreshed at most every 15 minutes | `app/market.py`, `app/charting.py`, `/chart` |
| 2 | Guru posts a strike + premium; auto-scored at expiry | `app/main.py`, `scripts/settle.py`, `/new`, `/r/{id}` |
| 3 | AI review of whether the strike and premium are advantageous | `app/metrics.py`, `app/insight.py` |

## How it is put together

```
app/
  main.py      routes only
  db.py        every SQL statement in the project
  auth.py      scrypt hashing, signed session cookie, role guard
  market.py    price fetch + 15-minute cache
  earnings.py  earnings calendar + the three-state answer
  metrics.py   the maths - pure functions, no I/O
  charting.py  close series -> SVG geometry
  insight.py   metrics -> Claude -> cached verdict
  config.py    .env loader (30 lines, no dependency)
scripts/
  seed.py             create a Guru and a Fellow
  settle.py           settle expired contracts against the market close
  refresh_earnings.py backfill the earnings calendar (run daily)
```

### Data reality shapes the design

Only free sources are used, and they were tested rather than assumed:

| Need | Source | Status |
| --- | --- | --- |
| Price history + spot | Yahoo `/v8/finance/chart` | Works |
| Option chain (IV, delta, bid/ask) | Yahoo `/v7/finance/options` | **401** |
| Earnings dates | Nasdaq `/api/calendar/earnings` | Works, limited horizon |
| Earnings dates | Yahoo `/v10/finance/quoteSummary` | **401** |

Two consequences run through the whole app:

**There is no free implied volatility.** So the Guru types the strike and premium
in from their broker screen, and `prob_assignment` is Black-Scholes with *realised*
volatility substituted for implied. It is an estimate and is labelled as one
everywhere it appears.

**Earnings is three-state, never a boolean.** The Nasdaq calendar lists 59
companies one day out but only 3 at forty-five days, so a ticker's *absence* is not
evidence it has no earnings before expiry:

- `yes` — found a report date before expiry. Trustworthy.
- `no` — absent, every calendar day in the window was actually fetched, and expiry
  is within 14 days where coverage is dense.
- `unknown` — anything else. Shown as "could not confirm", never "no earnings".

A Guru checkbox overrides all three, since their broker's calendar beats ours.
Answering `no` where the honest answer is `unknown` would let the AI clear a trade
with earnings sitting inside it, which is the exact failure the feature exists to
prevent.

### Invariants worth not breaking

- **A posted call is immutable.** No edit route, no delete route, no
  `update_recommendation()` in `db.py`. Settlement fills in the outcome; a
  closed-early note is appended. If calls could be rewritten the scoreboard would
  measure nothing — there are tests asserting no such route exists.
- **Python computes, Claude explains.** `insight.py` hands Claude the numbers from
  `metrics.py` and forbids recomputing them. Models state wrong arithmetic
  confidently, and a wrong annualised yield would be worse than no feature at all.
- **Fellows see the metrics, not just the verdict.** A Fellow who only ever sees a
  conclusion stays dependent on the Guru; the numbers are the point.
- **The AI must be able to disagree**, and says so explicitly when it does.
- **Every price says how old it is.** A put seller checking their strike buffer
  against a stale price is the failure this app exists to prevent.

### Cost

The AI review uses `claude-opus-5` at roughly 2 cents a call. Verdicts are cached
in the `insights` table and regenerated only when spot drifts more than 2% from
where it stood when the verdict was written, so repeat page views are free. Prompt
caching is not used — the prompt is well under the ~1024-token minimum cacheable
prefix.

## Not in scope

No order execution, no broker integration, no real-time quotes, no greeks from
market data, no multi-leg strategies, no backtesting, no payments.

## Deploying

The app is written to be deployable but has not been deployed. Before it is:

1. Set `SESSION_SECRET` and `COOKIE_SECURE=true` in the host's environment.
2. **Replace SQLite.** Free-tier container disks are usually ephemeral, so
   `data.db` will vanish on restart and take every Guru call with it. All SQL lives
   in `db.py` for exactly this swap.
3. Schedule `scripts/refresh_earnings.py` and `scripts/settle.py` daily.
