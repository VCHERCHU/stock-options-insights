"""Routes only. Maths lives in metrics.py, SQL in db.py, fetching in market.py.

Two rules this file enforces:
  - No route edits or deletes a posted recommendation. Settlement and the
    closed-early note are the only mutations, and both are append-only in spirit.
  - Every page that shows a price shows how old that price is.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, charting, config, db, earnings, insight, market, metrics

config.load_env()

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="Stock Options Insights", docs_url="/api/docs")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

DISCLAIMER = (
    "Educational tool only. Nothing here is financial advice, a recommendation to "
    "trade, or an offer of any product. Options can lose more than the premium "
    "collected. Scores shown are hypothetical and exclude commissions, taxes and "
    "slippage. Do your own research."
)


def _pct(value, places: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.{places}f}%"


def _money(value) -> str:
    """Format as currency, with the sign outside the symbol (-$1.00, not $-1.00)."""
    if value is None:
        return "n/a"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


templates.env.filters["pct"] = _pct
templates.env.filters["money"] = _money
templates.env.globals["DISCLAIMER"] = DISCLAIMER


@app.on_event("startup")
def _startup() -> None:
    db.init_db()


def render(request: Request, template: str, status_code: int = 200, **extra):
    """Render a template with the base context.

    Every page needs the signed-in user, so it is added here rather than in each
    route. Keeping the TemplateResponse call in one place also means Starlette's
    argument order is stated once instead of eight times.
    """
    context = {"user": auth.read_session(request)}
    context.update(extra)
    return templates.TemplateResponse(
        request=request, name=template, context=context, status_code=status_code
    )


# ------------------------------------------------------------------------- health


@app.get("/healthz")
def healthz() -> dict:
    return {
        "status": "ok",
        "db": str(db.db_path()),
        "insight_configured": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
    }


# --------------------------------------------------------------------------- auth


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, error: str = ""):
    return render(request, "login.html", error=error)


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    user = db.get_user_by_username(username)
    if user is None or not auth.verify_password(password, user["pw_hash"]):
        # One message for both cases, so the form cannot be used to enumerate users.
        return render(
            request,
            "login.html",
            status_code=status.HTTP_401_UNAUTHORIZED,
            error="Incorrect username or password.",
        )

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.issue_session(user["id"]),
        max_age=auth.SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=os.environ.get("COOKIE_SECURE", "").lower() == "true",
    )
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


# -------------------------------------------------------------- board and history


@app.get("/", response_class=HTMLResponse)
def board(request: Request):
    """The active board: every open call, soonest expiry first."""
    cards = [
        {"rec": rec, "summary": _summarise(rec)} for rec in db.list_open_recommendations()
    ]
    return render(
        request, "board.html", cards=cards, symbols=db.list_symbols_with_history()
    )


def _summarise(rec) -> dict:
    """Cheap per-card numbers. Deliberately does not hit the network.

    The board can show a dozen cards; fetching a live quote for each would make
    the page slow and hammer the upstream. Cards use the spot frozen at post time
    and say so; the detail page shows the live one.
    """
    expiry = dt.date.fromisoformat(rec["expiry"])
    dte = metrics.days_to_expiry(expiry, dt.date.today())
    return {
        "dte": dte,
        "premium_yield": metrics.premium_yield(rec["premium"], rec["strike"]),
        "buffer_at_post": metrics.downside_buffer(rec["spot_at_post"], rec["strike"]),
        "collateral": metrics.collateral(rec["strike"], rec["contracts"]),
        "annualised": (
            metrics.annualised_yield(rec["premium"], rec["strike"], dte) if dte > 0 else None
        ),
    }


@app.get("/chart", response_class=HTMLResponse)
def chart(request: Request, symbol: str = "AAPL", range_key: str = market.DEFAULT_RANGE):
    """Feature #1. Open to everyone, signed in or not."""
    error = ""
    payload = None
    try:
        payload = market.get_chart(symbol, range_key)
    except market.MarketError as exc:
        error = str(exc)

    return render(
        request,
        "chart.html",
        symbol=(symbol or "").strip().upper(),
        payload=payload,
        geo=charting.geometry(payload["bars"]) if payload else {"empty": True},
        error=error,
        range_key=range_key if range_key in market.RANGES else market.DEFAULT_RANGE,
        ranges=market.RANGES,
        open_calls=db.list_open_for_symbol(symbol) if payload else [],
    )


@app.get("/history/{symbol}", response_class=HTMLResponse)
def history(request: Request, symbol: str):
    """The archive: a contract leaves the board at expiry and lands here with its outcome."""
    symbol = (symbol or "").strip().upper()
    rows = [
        {"rec": rec, "outcome": _outcome(rec)} for rec in db.list_settled_for_symbol(symbol)
    ]
    return render(
        request,
        "history.html",
        symbol=symbol,
        rows=rows,
        open_calls=db.list_open_for_symbol(symbol),
    )


def _outcome(rec) -> dict:
    """Realised result for a settled call, computed from the stored numbers."""
    shares = rec["contracts"] * metrics.SHARES_PER_CONTRACT
    premium_kept = rec["premium"] * shares
    collateral = metrics.collateral(rec["strike"], rec["contracts"])

    held_days = None
    try:
        created = dt.datetime.fromisoformat(rec["created_at"]).date()
        held_days = max((dt.date.fromisoformat(rec["expiry"]) - created).days, 1)
    except (TypeError, ValueError):
        pass

    out = {
        "premium_kept": premium_kept,
        "collateral": collateral,
        "held_days": held_days,
        "assigned": rec["status"] == "assigned",
        "paper_loss": None,
        "net": premium_kept,
        "return_on_collateral": None,
        "annualised": None,
    }

    if rec["status"] == "assigned" and rec["settle_price"] is not None:
        # Assigned: you bought at the strike, softened by the premium you kept.
        # The loss is measured against the market price you could have paid instead.
        breakeven = metrics.breakeven(rec["strike"], rec["premium"])
        out["paper_loss"] = max(breakeven - rec["settle_price"], 0.0) * shares
        out["net"] = premium_kept - out["paper_loss"]

    if collateral:
        out["return_on_collateral"] = out["net"] / collateral
        if held_days:
            out["annualised"] = out["return_on_collateral"] * 365.0 / held_days
    return out


@app.get("/scoreboard", response_class=HTMLResponse)
def scoreboard(request: Request):
    return render(request, "scoreboard.html", rows=db.guru_scoreboard())


# --------------------------------------------------------------- recommendations


@app.get("/new", response_class=HTMLResponse)
def new_form(request: Request, symbol: str = "", guru=Depends(auth.require_role("guru"))):
    quote = None
    error = ""
    if symbol.strip():
        try:
            quote = market.get_chart(symbol)
        except market.MarketError as exc:
            error = str(exc)

    return render(
        request,
        "new.html",
        symbol=(symbol or "").strip().upper(),
        quote=quote,
        error=error,
        default_expiry=(dt.date.today() + dt.timedelta(days=30)).isoformat(),
    )


@app.post("/recommendations")
def create_recommendation(
    symbol: str = Form(...),
    strike: float = Form(...),
    premium: float = Form(...),
    expiry: str = Form(...),
    contracts: int = Form(1),
    rationale: str = Form(...),
    earnings_flag: str = Form(""),
    guru=Depends(auth.require_role("guru")),
):
    """Post a call. Immutable from here on - there is no edit or delete route."""
    try:
        symbol_clean = market.normalise_symbol(symbol)
        expiry_date = dt.date.fromisoformat(expiry.strip())
    except (market.MarketError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if expiry_date <= dt.date.today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Expiry must be in the future.")
    if strike <= 0 or premium < 0 or contracts < 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Strike must be positive, premium non-negative, contracts at least 1.",
        )
    if not rationale.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A rationale is required.")

    # Freeze the spot at post time. Without this the advice becomes unreadable a
    # week later, because the buffer the Guru was looking at is gone.
    try:
        spot = market.get_chart(symbol_clean)["spot"]
    except market.MarketError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail=f"Cannot post without a spot price to freeze: {exc}",
        )

    rec_id = db.create_recommendation(
        guru_id=guru["id"],
        symbol=symbol_clean,
        strike=strike,
        premium=premium,
        expiry=expiry_date,
        contracts=contracts,
        spot_at_post=spot,
        rationale=rationale,
        earnings_flag_manual={"yes": 1, "no": 0}.get(earnings_flag.strip().lower()),
    )
    return RedirectResponse(f"/r/{rec_id}", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/r/{rec_id}", response_class=HTMLResponse)
def recommendation_detail(request: Request, rec_id: int, refresh_insight: int = 0):
    rec = db.get_recommendation(rec_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No such recommendation.")

    expiry = dt.date.fromisoformat(rec["expiry"])
    today = dt.date.today()

    quote = None
    quote_error = ""
    try:
        quote = market.get_chart(rec["symbol"], "1y")
    except market.MarketError as exc:
        quote_error = str(exc)

    spot_now = quote["spot"] if quote else rec["spot_at_post"]
    earnings_result = earnings.earnings_status(
        rec["symbol"], expiry, today, rec["earnings_flag_manual"]
    )

    metrics_obj = None
    metrics_error = ""
    if expiry > today:
        try:
            metrics_obj = metrics.evaluate(
                spot=spot_now,
                strike=rec["strike"],
                premium=rec["premium"],
                expiry=expiry,
                contracts=rec["contracts"],
                closes=market.closes(quote) if quote else [],
                asof=today,
                earnings_status=earnings_result["status"],
            )
        except metrics.MetricsError as exc:
            metrics_error = str(exc)
    else:
        metrics_error = "This contract has expired; see the outcome below."

    ai = None
    ai_error = ""
    if metrics_obj is not None:
        try:
            ai = insight.get_or_create(
                rec, metrics_obj, earnings_result, force=bool(refresh_insight)
            )
        except insight.InsightUnavailable as exc:
            ai_error = str(exc)

    return render(
        request,
        "recommendation.html",
        rec=rec,
        quote=quote,
        quote_error=quote_error,
        geo=(
            charting.geometry(
                quote["bars"],
                strike=rec["strike"],
                breakeven=metrics.breakeven(rec["strike"], rec["premium"]),
            )
            if quote
            else {"empty": True}
        ),
        spot_now=spot_now,
        m=metrics_obj,
        metrics_error=metrics_error,
        earnings=earnings_result,
        ai=ai,
        ai_error=ai_error,
        comments=db.list_comments(rec_id),
        outcome=_outcome(rec) if rec["status"] != "open" else None,
        thresholds=metrics.THRESHOLDS,
    )


@app.post("/r/{rec_id}/comments")
def add_comment(rec_id: int, body: str = Form(...), user=Depends(auth.require_user)):
    """Both roles may comment - a Fellow who cannot ask a question is just a subscriber."""
    if not body.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Comment cannot be empty.")
    if db.get_recommendation(rec_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No such recommendation.")
    db.add_comment(rec_id, user["id"], body)
    return RedirectResponse(f"/r/{rec_id}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/r/{rec_id}/close-early")
def close_early(rec_id: int, note: str = Form(...), guru=Depends(auth.require_role("guru"))):
    """Append a closed-early note. The contract terms themselves stay untouched."""
    rec = db.get_recommendation(rec_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No such recommendation.")
    if rec["guru_id"] != guru["id"]:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="Only the author can close their own call."
        )
    try:
        db.mark_closed_early(rec_id, note)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    return RedirectResponse(f"/r/{rec_id}", status_code=status.HTTP_303_SEE_OTHER)
