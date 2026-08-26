"""Feature #3: the AI verdict on a Guru's call.

The division of labour is deliberate and worth keeping: Python computes every
number in app.metrics, and Claude is handed those numbers and asked to judge them.
The prompt forbids recomputing arithmetic. Language models are unreliable at
multi-step arithmetic and completely reliable at stating a wrong number
confidently, and a wrong annualised yield here would be worse than no feature.

Why raw HTTP rather than the official SDK: the free Workers plan caps a Worker at
3 MiB, and the SDK costs 1.09 MiB gzipped (anthropic 0.86, jiter 0.12, httpx2
0.08), which pushed the bundle to 3.56 MiB. Without it the bundle is 2.47 MiB and
fits. The SDK is otherwise perfectly usable here - it imports fine under Pyodide,
and its auth headers survive the Workers fetch layer - so this is a size decision
and nothing more. Restore the SDK if this moves to a paid plan.

Cost control is the DB cache, not prompt caching - the prompt is far short of the
~1024-token minimum cacheable prefix. One call runs roughly 2 cents, so re-billing
it on every page view is the thing to avoid.
"""

from __future__ import annotations

import datetime as dt
import json
import os

from . import db, fetching

MODEL = "claude-opus-5"
API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
MAX_TOKENS = 16000

# Regenerate the verdict once spot has moved this far from where it was when the
# insight was written; the downside buffer it reasoned about is stale by then.
SPOT_DRIFT_TOLERANCE = 0.02

# Incremented on every real API call. The cache test asserts against this, which
# is more reliable than watching a log line.
API_CALL_COUNT = 0

VERDICTS = ("attractive", "fair", "unattractive")

# Structured output schema. The field descriptions are part of what the model sees,
# so they carry instructions rather than merely documenting the shape.
INSIGHT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": list(VERDICTS),
            "description": "Your overall assessment of this proposal.",
        },
        "headline": {
            "type": "string",
            "description": "One sentence under 120 characters summarising the assessment.",
        },
        "reasoning": {
            "type": "string",
            "description": (
                "Two to four sentences explaining the verdict, citing the given "
                "metrics by value. Do not recompute anything."
            ),
        },
        "risks": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Two to four specific risks in this particular trade. Include "
                "unconfirmed earnings as a risk when earnings_status is unknown."
            ),
        },
        "timing_note": {
            "type": "string",
            "description": (
                "One or two sentences on whether now is a sensible moment to sell "
                "this put, and what would make it a better one."
            ),
        },
        "better_alternative": {
            "type": "string",
            "description": (
                "A concrete alternative strike, expiry or premium that would improve "
                "the risk/reward, or an empty string if the proposal is already sound."
            ),
        },
        "disagrees_with_guru": {
            "type": "boolean",
            "description": (
                "True if this assessment is materially less favourable than the "
                "Guru's proposal implies."
            ),
        },
    },
    "required": [
        "verdict",
        "headline",
        "reasoning",
        "risks",
        "timing_note",
        "better_alternative",
        "disagrees_with_guru",
    ],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You are an options analyst reviewing one cash-secured put \
recommendation for an educational tool. A "Guru" has proposed selling a put; \
"Fellows" will read your assessment alongside the Guru's own reasoning.

Every number you need has already been computed and is given to you in the \
METRICS block. Do not recompute, re-derive, or adjust any of them - quote them as \
given. If a value is null, say it could not be determined rather than estimating it.

What to weigh:
- annualised_yield: the pay for the risk, simple (not compounded) on the collateral.
- downside_buffer: how far the stock can fall before the strike is reached.
- prob_assignment: an ESTIMATE from realised volatility standing in for implied \
volatility, because free option-chain data is unavailable. Treat it as indicative, \
never as a precise probability, and say so if you lean on it.
- earnings_status: "yes" means earnings fall before expiry and the stock can gap \
straight through the strike. "unknown" means we could not confirm either way - \
surface that as an open risk the reader must check with their broker; do NOT treat \
it as "no earnings".
- rule_verdict: a deterministic threshold-based verdict computed before you saw this.

You are expected to disagree with the Guru when the numbers warrant it. Set \
disagrees_with_guru to true whenever your verdict is materially less favourable \
than what the Guru is proposing. A review that always agrees is worthless.

Also answer the timing question: whether now is a sensible moment to sell this put, \
given the volatility and how far out the expiry is.

Be concrete and brief. No preamble, no disclaimers about being an AI - the \
application already carries a disclaimer. Never tell the reader to place a trade; \
assess the proposal."""


class InsightUnavailable(RuntimeError):
    """Raised when a verdict cannot be produced. Callers render the metrics alone."""


def api_key() -> str:
    """The key, from the process environment or a Worker secret binding.

    Workers have no process environment, so secrets are injected into os.environ
    by the entry point before the app handles a request - see src/worker.py.
    """
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def build_bundle(rec, metrics_obj, earnings_result: dict) -> dict:
    """Assemble exactly what the model is allowed to see. Numbers only, no prose maths."""
    m = metrics_obj
    return {
        "contract": {
            "symbol": rec["symbol"],
            "strike": m.strike,
            "premium_per_share": m.premium,
            "contracts": m.contracts,
            "expiry": rec["expiry"],
            "days_to_expiry": m.dte,
            "spot_at_post": rec["spot_at_post"],
            "spot_now": m.spot,
        },
        "metrics": {
            "collateral": round(m.collateral, 2),
            "premium_total": round(m.premium_total, 2),
            "premium_yield": round(m.premium_yield, 6),
            "annualised_yield": round(m.annualised_yield, 6),
            "annualised_yield_basis": "simple, not compounded",
            "downside_buffer": round(m.downside_buffer, 6),
            "breakeven": round(m.breakeven, 4),
            "realised_vol_annualised": (
                round(m.realised_vol, 6) if m.realised_vol is not None else None
            ),
            "prob_assignment": (
                round(m.prob_assignment, 6) if m.prob_assignment is not None else None
            ),
            "prob_assignment_basis": (
                "Black-Scholes with realised volatility substituted for implied "
                "volatility; an estimate only"
            ),
        },
        "earnings_status": earnings_result.get("status"),
        "earnings_detail": earnings_result.get("detail"),
        "rule_verdict": m.verdict,
        "rule_verdict_reasons": m.verdict_reasons,
        "guru_rationale": rec["rationale"],
    }


def _render_prompt(bundle: dict) -> str:
    return (
        "Assess this cash-secured put proposal.\n\nMETRICS\n"
        + json.dumps(bundle, indent=2)
        + "\n\nReturn your assessment in the required structure."
    )


async def generate(bundle: dict) -> dict:
    """Call the Messages API once and return the validated verdict as a dict."""
    global API_CALL_COUNT

    key = api_key()
    if not key:
        raise InsightUnavailable(
            "ANTHROPIC_API_KEY is not set, so the AI insight is unavailable. "
            "The computed metrics below do not depend on it."
        )

    body = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": _render_prompt(bundle)}],
        "thinking": {"type": "adaptive"},
        "output_config": {"format": {"type": "json_schema", "schema": INSIGHT_SCHEMA}},
    }

    API_CALL_COUNT += 1
    try:
        response = await fetching.post_json(
            API_URL,
            body,
            headers={"x-api-key": key, "anthropic-version": API_VERSION},
        )
    except fetching.FetchError as exc:
        raise InsightUnavailable(f"Could not reach the Anthropic API: {exc}") from exc

    if not response.ok:
        raise InsightUnavailable(
            f"The Anthropic API returned HTTP {response.status_code}."
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise InsightUnavailable("The Anthropic API returned invalid JSON.") from exc

    if data.get("stop_reason") == "refusal":
        raise InsightUnavailable("The model declined to assess this proposal.")

    # output_config.format guarantees the first text block is valid JSON.
    text = next(
        (b.get("text") for b in data.get("content", []) if b.get("type") == "text"),
        None,
    )
    if not text:
        raise InsightUnavailable("The model returned no structured output.")

    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise InsightUnavailable("The model's structured output was not JSON.") from exc

    verdict = str(payload.get("verdict", "")).strip().lower()
    payload["verdict"] = verdict if verdict in VERDICTS else "fair"
    payload.setdefault("headline", "")
    payload.setdefault("reasoning", "")
    payload.setdefault("risks", [])
    payload.setdefault("timing_note", "")
    payload.setdefault("better_alternative", "")
    payload["disagrees_with_guru"] = bool(payload.get("disagrees_with_guru"))
    return payload


async def get_or_create(rec, metrics_obj, earnings_result: dict, force: bool = False) -> dict:
    """Cached entry point. Returns {payload, model, created_at, cached, drift}.

    A cached verdict is reused unless spot has drifted more than
    SPOT_DRIFT_TOLERANCE from where it stood when the verdict was written.
    """
    rec_id = rec["id"]
    cached = await db.get_insight(rec_id)

    if cached and not force:
        prior_spot = cached["spot_at_insight"]
        drift = abs(metrics_obj.spot - prior_spot) / prior_spot if prior_spot else 1.0
        if drift <= SPOT_DRIFT_TOLERANCE:
            return {
                "payload": cached["payload"],
                "model": cached["model"],
                "created_at": cached["created_at"],
                "cached": True,
                "drift": drift,
            }

    bundle = build_bundle(rec, metrics_obj, earnings_result)
    payload = await generate(bundle)
    await db.put_insight(rec_id, payload, MODEL, metrics_obj.spot)
    return {
        "payload": payload,
        "model": MODEL,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "cached": False,
        "drift": 0.0,
    }
