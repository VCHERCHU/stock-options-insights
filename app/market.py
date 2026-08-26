"""Price history and spot, from Yahoo's chart endpoint, with a 15-minute cache.

Why this endpoint: it was the only free source that actually worked when tested.
Yahoo's option-chain (/v7/finance/options) and quoteSummary (/v10) endpoints both
return 401, and Stooq's CSV is behind a JavaScript check. So we get price history
and spot here, and everything else in the app is derived rather than fetched.

The quote is delayed. Every surface that shows a price must say so - a put seller
checking their strike buffer against a stale price is the exact failure this app
exists to prevent.
"""

from __future__ import annotations

import datetime as dt
import re

import httpx

from . import db

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
CACHE_TTL_SECONDS = 15 * 60
QUOTE_DELAY_NOTE = "Delayed quote - refreshed at most every 15 minutes."

# Yahoo rejects the default httpx user agent.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

RANGES = {
    "6mo": {"range": "6mo", "interval": "1d", "label": "6 months"},
    "1y": {"range": "1y", "interval": "1d", "label": "1 year"},
    "5y": {"range": "5y", "interval": "1wk", "label": "5 years"},
}
DEFAULT_RANGE = "6mo"

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class MarketError(RuntimeError):
    """Raised when price data cannot be obtained."""


def normalise_symbol(symbol: str) -> str:
    """Validate and upper-case a ticker. Rejects anything that is not a US ticker.

    This also keeps unvalidated user input out of the outbound URL.
    """
    s = (symbol or "").strip().upper()
    if not _SYMBOL_RE.match(s):
        raise MarketError(
            f"{symbol!r} does not look like a US ticker (letters, digits, dot or dash; max 10)."
        )
    return s


def _parse_chart(payload: dict) -> dict:
    """Reduce Yahoo's response to the shape the rest of the app uses."""
    try:
        result = payload["chart"]["result"][0]
        meta = result["meta"]
        stamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise MarketError("Unexpected response shape from the price endpoint.") from exc

    bars = []
    for i, ts in enumerate(stamps):
        close = quote.get("close", [None] * len(stamps))[i]
        if close is None:
            continue  # Yahoo emits nulls for halted or half days; drop them
        bars.append(
            {
                "date": dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat(),
                "close": float(close),
            }
        )

    if not bars:
        raise MarketError("The price endpoint returned no usable closes.")

    spot = meta.get("regularMarketPrice")
    return {
        "symbol": meta.get("symbol"),
        "currency": meta.get("currency"),
        "exchange": meta.get("fullExchangeName"),
        "spot": float(spot) if spot is not None else bars[-1]["close"],
        "previous_close": meta.get("chartPreviousClose"),
        "bars": bars,
    }


def fetch_chart(symbol: str, range_key: str = DEFAULT_RANGE) -> dict:
    """Fetch and parse, bypassing the cache. Callers normally want get_chart()."""
    symbol = normalise_symbol(symbol)
    if range_key not in RANGES:
        range_key = DEFAULT_RANGE
    spec = RANGES[range_key]
    try:
        response = httpx.get(
            CHART_URL.format(symbol=symbol),
            params={"range": spec["range"], "interval": spec["interval"]},
            headers=_HEADERS,
            timeout=20.0,
            follow_redirects=True,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise MarketError(f"No price data found for {symbol}.") from exc
        raise MarketError(
            f"The price endpoint returned HTTP {exc.response.status_code} for {symbol}."
        ) from exc
    except httpx.HTTPError as exc:
        raise MarketError(f"Could not reach the price endpoint: {exc}") from exc
    return _parse_chart(response.json())


def get_chart(symbol: str, range_key: str = DEFAULT_RANGE, force: bool = False) -> dict:
    """Cached fetch. Serves from the DB while the cached copy is under 15 minutes old.

    On a fetch failure with a stale copy available, the stale copy is returned
    with `stale: True` rather than erroring the page - a 20-minute-old price is
    more useful than a traceback, provided the UI says how old it is.
    """
    symbol = normalise_symbol(symbol)
    if range_key not in RANGES:
        range_key = DEFAULT_RANGE

    cached = db.get_cached_price(symbol, range_key)
    now = dt.datetime.now(dt.timezone.utc)

    if cached and not force:
        payload, fetched_at = cached
        if (now - fetched_at).total_seconds() < CACHE_TTL_SECONDS:
            return _decorate(payload, fetched_at, now, stale=False)

    try:
        payload = fetch_chart(symbol, range_key)
    except MarketError:
        if cached:
            payload, fetched_at = cached
            return _decorate(payload, fetched_at, now, stale=True)
        raise

    fetched_at = db.put_cached_price(symbol, range_key, payload)
    return _decorate(payload, fetched_at, now, stale=False)


def _decorate(payload: dict, fetched_at: dt.datetime, now: dt.datetime, stale: bool) -> dict:
    out = dict(payload)
    age = int((now - fetched_at).total_seconds())
    out["fetched_at"] = fetched_at.isoformat(timespec="seconds")
    out["age_seconds"] = age
    out["age_label"] = _age_label(age)
    out["stale"] = stale
    out["delay_note"] = QUOTE_DELAY_NOTE
    return out


def _age_label(seconds: int) -> str:
    if seconds < 60:
        return "moments ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def closes(payload: dict) -> list:
    """Just the close series, for metrics.realised_vol."""
    return [bar["close"] for bar in payload.get("bars", [])]


def close_on_or_before(symbol: str, target: dt.date) -> float:
    """The close on `target`, or the most recent one before it.

    Used at settlement: an expiry can fall on a holiday, and an option is settled
    against the last traded price, so walking backwards is correct rather than a
    convenience. Uses the 1-year window, which covers any realistic expiry.
    """
    payload = get_chart(symbol, "1y")
    candidates = [b for b in payload["bars"] if b["date"] <= target.isoformat()]
    if not candidates:
        raise MarketError(
            f"No close on or before {target.isoformat()} for {symbol} in the 1y window."
        )
    return float(candidates[-1]["close"])
