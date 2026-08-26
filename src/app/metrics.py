"""Cash-secured-put maths.

Pure functions only: no I/O, no network, no database. Everything here is derived
from the price history plus what the Guru typed in, because free option-chain
data is not available (Yahoo's /v7/finance/options returns 401), so we have no
implied volatility, delta or bid/ask to work from.

The one consequence that matters: `prob_assignment` uses *realised* volatility as
a stand-in for implied volatility. It is an estimate and every caller must label
it as one.
"""

from __future__ import annotations

import datetime as _dt
import math
import statistics
from dataclasses import dataclass, asdict

TRADING_DAYS_PER_YEAR = 252
SHARES_PER_CONTRACT = 100
VOL_LOOKBACK_DAYS = 60

# Verdict thresholds live here, in one place, so they can be argued with rather
# than being buried inside branches. All are fractions, not percentages.
THRESHOLDS = {
    "annualised_good": 0.20,      # >= 20% a year on collateral is worth doing
    "annualised_poor": 0.10,      # < 10% is not worth the assignment risk
    "buffer_good": 0.05,          # >= 5% below spot gives room to be wrong
    "buffer_poor": 0.02,          # < 2% is effectively at-the-money
    "assignment_ok": 0.30,        # <= 30% chance of being assigned
    "assignment_high": 0.50,      # > 50% means you are probably buying the stock
}


class MetricsError(ValueError):
    """Raised when inputs cannot produce meaningful metrics."""


@dataclass(frozen=True)
class PutMetrics:
    """Everything computed for one cash-secured put. All rates are fractions."""

    spot: float
    strike: float
    premium: float
    contracts: int
    dte: int
    collateral: float
    premium_total: float
    premium_yield: float
    annualised_yield: float
    downside_buffer: float
    breakeven: float
    realised_vol: float | None
    prob_assignment: float | None
    verdict: str
    verdict_reasons: list[str]

    def as_dict(self) -> dict:
        return asdict(self)


def days_to_expiry(expiry: _dt.date, asof: _dt.date) -> int:
    """Calendar days from `asof` to `expiry`. Never negative."""
    return max((expiry - asof).days, 0)


def collateral(strike: float, contracts: int = 1) -> float:
    """Cash a cash-secured put ties up until expiry."""
    _require_positive(strike=strike)
    if contracts < 1:
        raise MetricsError("contracts must be at least 1")
    return strike * SHARES_PER_CONTRACT * contracts


def premium_total(premium: float, contracts: int = 1) -> float:
    """Gross premium received across all contracts."""
    if premium < 0:
        raise MetricsError("premium cannot be negative")
    return premium * SHARES_PER_CONTRACT * contracts


def premium_yield(premium: float, strike: float) -> float:
    """Premium as a fraction of the collateral. Contract count cancels out."""
    _require_positive(strike=strike)
    if premium < 0:
        raise MetricsError("premium cannot be negative")
    return premium / strike


def annualised_yield(premium: float, strike: float, dte: int) -> float:
    """Simple (not compounded) annualisation of the premium yield.

    Deliberately not compounded: compounding assumes you can repeat the same
    trade at the same terms every cycle, which is exactly the assumption that
    turns a plausible 2% a month into a fictional 27% a year. Callers must label
    this "simple, not compounded".
    """
    if dte <= 0:
        raise MetricsError("annualised yield is undefined at or after expiry")
    return premium_yield(premium, strike) * 365.0 / dte


def downside_buffer(spot: float, strike: float) -> float:
    """How far spot can fall before the strike is reached, as a fraction of spot.

    Negative when the strike is already above spot (an in-the-money put).
    """
    _require_positive(spot=spot, strike=strike)
    return (spot - strike) / spot


def breakeven(strike: float, premium: float) -> float:
    """Effective purchase price if assigned: strike less the premium kept."""
    _require_positive(strike=strike)
    if premium < 0:
        raise MetricsError("premium cannot be negative")
    return strike - premium


def realised_net(strike: float, premium: float, settle_price, contracts: int = 1,
                 *, assigned: bool) -> float:
    """Net result in dollars for one settled contract set.

    The premium is *already inside* breakeven, so an assigned call's result is
    measured from breakeven alone:

        net = (S - B) * shares      where B = K - P

    Subtracting a breakeven-based loss from the premium as well counts the
    premium twice - which is the bug this function exists to stop coming back.
    Unassigned, the premium is the whole result.

    This is the only place the quantity is derived in Python. `scripts/settle.py`
    and the scoreboard SQL in db.py must agree with it.
    """
    if contracts < 1:
        raise MetricsError("contracts must be at least 1")
    if not assigned:
        return premium_total(premium, contracts)
    if settle_price is None:
        raise MetricsError("an assigned contract needs a settle price")
    return (settle_price - breakeven(strike, premium)) * SHARES_PER_CONTRACT * contracts


def loss_below_breakeven(strike: float, premium: float, settle_price,
                         contracts: int = 1) -> float:
    """How far an assigned call finished below breakeven, in dollars. Never negative.

    A display figure only. It is *not* subtracted from the premium to reach the
    net - see `realised_net`, because breakeven already contains the premium.
    """
    if settle_price is None:
        return 0.0
    if contracts < 1:
        raise MetricsError("contracts must be at least 1")
    return max(breakeven(strike, premium) - settle_price, 0.0) * SHARES_PER_CONTRACT * contracts


def realised_vol(closes, lookback: int = VOL_LOOKBACK_DAYS):
    """Annualised realised volatility from daily closes.

    Returns None rather than raising when there is not enough history, because a
    short price series is a normal condition for a newly listed ticker and the
    caller should degrade gracefully instead of failing the whole page.
    """
    usable = [c for c in (closes or [])[-(lookback + 1):] if c is not None and c > 0]
    if len(usable) < 3:
        return None
    log_returns = [math.log(usable[i] / usable[i - 1]) for i in range(1, len(usable))]
    if len(log_returns) < 2:
        return None
    return statistics.stdev(log_returns) * math.sqrt(TRADING_DAYS_PER_YEAR)


def normal_cdf(x: float) -> float:
    """Standard normal CDF via math.erf - no scipy dependency."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def prob_assignment(spot: float, strike: float, dte: int, sigma):
    """Estimated probability the put finishes in the money.

    Black-Scholes under geometric Brownian motion with a zero risk-free rate,
    which is P(S_T < K) = N(-d2). `sigma` is realised volatility standing in for
    implied volatility, so this is an estimate and nothing more - see the module
    docstring. Returns None when it cannot be estimated.
    """
    if sigma is None or sigma <= 0 or dte <= 0 or spot <= 0 or strike <= 0:
        return None
    t = dte / 365.0
    denom = sigma * math.sqrt(t)
    if denom == 0:
        return None
    d2 = (math.log(spot / strike) - 0.5 * sigma * sigma * t) / denom
    return normal_cdf(-d2)


def _require_positive(**values) -> None:
    for name, value in values.items():
        if value is None or value <= 0:
            raise MetricsError(f"{name} must be greater than zero (got {value!r})")


def rule_verdict(annualised, buffer_, prob_assign, earnings_status="unknown"):
    """Deterministic verdict, computed before any AI is involved.

    The AI layer sees this and may disagree with it; that is intended. Returns
    (verdict, reasons) where verdict is attractive | fair | unattractive.
    """
    t = THRESHOLDS
    reasons = []
    poor = False
    good = 0

    good_bar = t["annualised_good"]
    poor_bar = t["annualised_poor"]
    if annualised >= good_bar:
        good += 1
        reasons.append(
            "Annualised yield of {:.1%} clears the {:.0%} bar.".format(annualised, good_bar)
        )
    elif annualised < poor_bar:
        poor = True
        reasons.append(
            "Annualised yield of {:.1%} is below {:.0%} - thin pay for the risk.".format(
                annualised, poor_bar
            )
        )
    else:
        reasons.append("Annualised yield of {:.1%} is middling.".format(annualised))

    if buffer_ >= t["buffer_good"]:
        good += 1
        reasons.append(
            "Strike sits {:.1%} below spot, leaving room to be wrong.".format(buffer_)
        )
    elif buffer_ < t["buffer_poor"]:
        poor = True
        reasons.append(
            "Strike is only {:.1%} below spot - effectively at the money.".format(buffer_)
        )
    else:
        reasons.append("Strike is {:.1%} below spot - a modest cushion.".format(buffer_))

    if prob_assign is None:
        reasons.append("Not enough price history to estimate assignment probability.")
    elif prob_assign <= t["assignment_ok"]:
        good += 1
        reasons.append("Estimated {:.0%} chance of assignment.".format(prob_assign))
    elif prob_assign > t["assignment_high"]:
        poor = True
        reasons.append(
            "Estimated {:.0%} chance of assignment - you are more likely than not "
            "to buy the stock.".format(prob_assign)
        )
    else:
        reasons.append("Estimated {:.0%} chance of assignment.".format(prob_assign))

    if earnings_status == "yes":
        poor = True
        reasons.append(
            "Earnings fall before expiry, which can gap the stock straight through "
            "the strike."
        )
    elif earnings_status == "unknown":
        reasons.append(
            "Could not confirm whether earnings fall before expiry - check your "
            "broker's calendar."
        )

    if poor:
        return "unattractive", reasons
    if good == 3:
        return "attractive", reasons
    return "fair", reasons


def evaluate(
    *,
    spot: float,
    strike: float,
    premium: float,
    expiry: _dt.date,
    contracts: int = 1,
    closes=None,
    asof: _dt.date = None,
    earnings_status: str = "unknown",
) -> PutMetrics:
    """Compute the full metric bundle for one put. The only entry point callers need."""
    asof = asof or _dt.date.today()
    dte = days_to_expiry(expiry, asof)
    if dte <= 0:
        raise MetricsError("expiry must be in the future")

    sigma = realised_vol(closes or [])
    p_assign = prob_assignment(spot, strike, dte, sigma)
    annualised = annualised_yield(premium, strike, dte)
    buffer_ = downside_buffer(spot, strike)
    verdict, reasons = rule_verdict(annualised, buffer_, p_assign, earnings_status)

    return PutMetrics(
        spot=spot,
        strike=strike,
        premium=premium,
        contracts=contracts,
        dte=dte,
        collateral=collateral(strike, contracts),
        premium_total=premium_total(premium, contracts),
        premium_yield=premium_yield(premium, strike),
        annualised_yield=annualised,
        downside_buffer=buffer_,
        breakeven=breakeven(strike, premium),
        realised_vol=sigma,
        prob_assignment=p_assign,
        verdict=verdict,
        verdict_reasons=reasons,
    )
