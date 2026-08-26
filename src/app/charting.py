"""Turn a close series into SVG geometry.

Computed server-side rather than in the browser so the chart is in the HTML the
moment the page arrives - no chart library, no CDN, and it still renders with
JavaScript switched off. The strike and breakeven lines matter more than any
interactivity: a put seller wants to see, at a glance, how much room the stock
has before it reaches the strike.
"""

from __future__ import annotations

VIEW_W = 900
# Chosen so the viewBox aspect ratio is close to the rendered one (the CSS gives
# the svg a 300px height in a ~1000px column). With preserveAspectRatio="none"
# the two axes scale independently, and a mismatched ratio visibly stretches the
# label text.
VIEW_H = 260
PAD_L = 8
PAD_R = 8
PAD_T = 14
PAD_B = 22

# Minimum vertical separation between two rule labels, in viewBox units. Strike
# and breakeven are only a premium apart, so on a wide price range their labels
# land on top of each other unless they are pushed apart.
#
# The 11px label renders as a ~16px line box, and the vertical scale here is
# VIEW_H -> ~300px, so 14 units left the two boxes exactly touching. 17 gives a
# couple of pixels of real clearance.
MIN_LABEL_GAP = 17.0


def _space_labels(rules, top: float, bottom: float) -> None:
    """Give each rule a `label_y` that does not collide with its neighbours.

    The dashed lines stay exactly where the price says they belong; only the text
    moves. Strike and breakeven differ by just the premium, so on a wide price
    range their labels would otherwise be drawn on top of one another and neither
    would be readable.
    """
    for rule in rules:
        rule["label_y"] = rule["y"] - 5  # default: just above the line

    ordered = sorted(rules, key=lambda r: r["label_y"])
    for i in range(1, len(ordered)):
        gap = ordered[i]["label_y"] - ordered[i - 1]["label_y"]
        if gap < MIN_LABEL_GAP:
            ordered[i]["label_y"] = ordered[i - 1]["label_y"] + MIN_LABEL_GAP

    # Keep the whole stack inside the plot area, shifting up if it overflowed.
    if ordered and ordered[-1]["label_y"] > bottom:
        shift = ordered[-1]["label_y"] - bottom
        for rule in ordered:
            rule["label_y"] -= shift
    if ordered and ordered[0]["label_y"] < top:
        shift = top - ordered[0]["label_y"]
        for rule in ordered:
            rule["label_y"] += shift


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
    _space_labels(rules, PAD_T, PAD_T + plot_h)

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
