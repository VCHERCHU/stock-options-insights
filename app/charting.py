"""Turn a close series into SVG geometry.

Computed server-side rather than in the browser so the chart is in the HTML the
moment the page arrives - no chart library, no CDN, and it still renders with
JavaScript switched off. The strike and breakeven lines matter more than any
interactivity: a put seller wants to see, at a glance, how much room the stock
has before it reaches the strike.
"""

from __future__ import annotations

VIEW_W = 900
VIEW_H = 320
PAD_L = 8
PAD_R = 8
PAD_T = 14
PAD_B = 26


def geometry(bars, strike=None, breakeven=None) -> dict:
    """Map closes onto a fixed viewBox, with optional strike / breakeven rules.

    The y-range always includes the strike when one is given, so an
    in-the-money strike cannot fall outside the plot and quietly disappear.
    """
    closes = [b["close"] for b in bars if b.get("close") is not None]
    if len(closes) < 2:
        return {"empty": True, "view_w": VIEW_W, "view_h": VIEW_H}

    lo, hi = min(closes), max(closes)
    for level in (strike, breakeven):
        if level is not None:
            lo, hi = min(lo, level), max(hi, level)

    if hi == lo:  # a perfectly flat series would divide by zero
        hi = lo + 1.0

    span = hi - lo
    lo -= span * 0.06
    hi += span * 0.06
    span = hi - lo

    plot_w = VIEW_W - PAD_L - PAD_R
    plot_h = VIEW_H - PAD_T - PAD_B
    step = plot_w / (len(closes) - 1)

    def y_of(value: float) -> float:
        return PAD_T + (hi - value) / span * plot_h

    points = [(PAD_L + i * step, y_of(c)) for i, c in enumerate(closes)]
    line = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
    area = (
        f"{PAD_L:.2f},{PAD_T + plot_h:.2f} "
        + line
        + f" {PAD_L + plot_w:.2f},{PAD_T + plot_h:.2f}"
    )

    rules = []
    if strike is not None:
        rules.append({"label": "strike", "value": strike, "y": y_of(strike)})
    if breakeven is not None:
        rules.append({"label": "breakeven", "value": breakeven, "y": y_of(breakeven)})

    dated = [b for b in bars if b.get("close") is not None]
    return {
        "empty": False,
        "view_w": VIEW_W,
        "view_h": VIEW_H,
        "line": line,
        "area": area,
        "rules": rules,
        "y_low": lo,
        "y_high": hi,
        "first_date": dated[0]["date"],
        "last_date": dated[-1]["date"],
        "last_close": closes[-1],
        "min_close": min(closes),
        "max_close": max(closes),
        "rising": closes[-1] >= closes[0],
        "baseline_y": PAD_T + plot_h,
        "plot_left": PAD_L,
        "plot_right": PAD_L + plot_w,
    }
