"""Market structure: swing pivots, trend structure, support/resistance zones, trendlines, Fibonacci levels and
log-price regression channels (issue #54, phase 1: deterministic, read-only research evidence).

Everything is computed from one ``PointInTimeView`` (completed daily bars with session <= asof, split-adjusted as
of asof), so a result for ``asof`` never depends on later data. Design choices that make that testable:

- A pivot at bar i is decided only by bars i-k..i+k. It becomes usable (``confirmed_at``) when bar i+k exists,
  and once confirmed it never changes, so later bars cannot create, move or remove an earlier pivot. The newest
  candidates that still lack k later bars are reported separately as ``provisional``.
- Weekly and monthly bars are calendar aggregates of the daily bars; the period containing the as-of session is
  always treated as still in progress and excluded.
- Anchors (trendlines, Fibonacci) follow fixed rules on confirmed pivots — never chosen by how well they fit.

Nothing here is a trade signal or a probability. Zone "touches" are descriptive counts; regression bands are
residual dispersion of a fit, not forecast intervals; R-squared is goodness of fit, not a probability of profit.
Forecasts and entry conclusions are explicitly unpublished until phase 2 validates them out of sample.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import numpy as np

from .strategies.indicators import atr
from .strategies.view import PointInTimeView

VERSION = "market_structure@1"


@dataclass(frozen=True)
class TimeframeParams:
    pivot_k: int            # bars on each side a pivot must beat
    min_bars: int           # fewer completed bars -> "insufficient history"
    zone_lookback: int      # bars whose confirmed pivots form zones
    zone_tol_atr: float     # pivots within this many ATRs of each other share a zone
    atr_period: int = 14


PARAMS = {
    "daily": TimeframeParams(pivot_k=5, min_bars=60, zone_lookback=252, zone_tol_atr=0.5),
    "weekly": TimeframeParams(pivot_k=3, min_bars=30, zone_lookback=156, zone_tol_atr=0.5),
    "monthly": TimeframeParams(pivot_k=2, min_bars=24, zone_lookback=120, zone_tol_atr=0.5),
}
REGRESSION_WINDOWS = (63, 252)          # daily sessions; 63 matches the umpires' slope63 definition
BAND_SIGMAS = 2.0
FIB_RETRACEMENTS = (0.236, 0.382, 0.5, 0.618, 0.786)
FIB_EXTENSIONS = (1.272, 1.618)


@dataclass(frozen=True)
class Bars:
    """Completed OHLC bars of one timeframe. ``sessions[i]`` is the last trading session inside bar i;
    ``available[i]`` is the first session at which bar i is known to be complete: the same session for daily
    bars, the first session of the following period for weekly/monthly bars (only then is the period over)."""
    timeframe: str
    sessions: tuple[dt.date, ...]
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    available: tuple[dt.date, ...] = ()


def daily_bars(view: PointInTimeView) -> Bars:
    return Bars("daily", view.sessions, np.asarray(view.o, float), np.asarray(view.h, float),
                np.asarray(view.l, float), np.asarray(view.c, float), view.sessions)


def aggregate(view: PointInTimeView, timeframe: str) -> Bars:
    """Calendar weekly (ISO week) or monthly bars from the view's daily bars, excluding the period that contains
    the as-of session (it may still be in progress). A period's high/low ignore missing (NaN) daily values; a
    period whose every daily value is missing is dropped rather than invented."""
    if timeframe == "daily":
        return daily_bars(view)
    key = (lambda d: d.isocalendar()[:2]) if timeframe == "weekly" else (lambda d: (d.year, d.month))
    if timeframe not in ("weekly", "monthly"):
        raise ValueError(f"unknown timeframe {timeframe!r}")
    current = key(view.asof)
    groups: dict = {}
    for i, d in enumerate(view.sessions):
        k = key(d)
        if k != current:
            groups.setdefault(k, []).append(i)
    rows = []
    for k in sorted(groups):
        idx = groups[k]
        h, l = np.asarray(view.h, float)[idx], np.asarray(view.l, float)[idx]
        o, c = np.asarray(view.o, float)[idx], np.asarray(view.c, float)[idx]
        if np.all(np.isnan(h)) or np.all(np.isnan(l)) or np.all(np.isnan(c)):
            continue
        first_o = o[~np.isnan(o)][0] if np.any(~np.isnan(o)) else np.nan
        # known complete at the next session (the next period's first); it exists, since the period holding
        # asof is excluded and always comes later
        rows.append((view.sessions[idx[-1]], first_o, np.nanmax(h), np.nanmin(l), c[~np.isnan(c)][-1],
                     view.sessions[idx[-1] + 1]))
    if not rows:
        return Bars(timeframe, (), *(np.array([], float) for _ in range(4)), ())
    s, o, h, l, c, av = zip(*rows)
    return Bars(timeframe, tuple(s), *(np.asarray(x, float) for x in (o, h, l, c)), tuple(av))


# --- pivots ------------------------------------------------------------------------------------------------

def _is_high(h: np.ndarray, i: int, k: int) -> bool:
    """Strictly above the k bars before, at least as high as the k after: of tied highs the earliest wins."""
    left, right = h[i - k:i], h[i + 1:i + k + 1]
    return bool(np.isfinite(h[i]) and np.all(np.isfinite(left)) and np.all(np.isfinite(right))
                and h[i] > left.max() and h[i] >= right.max())


def _is_low(l: np.ndarray, i: int, k: int) -> bool:
    left, right = l[i - k:i], l[i + 1:i + k + 1]
    return bool(np.isfinite(l[i]) and np.all(np.isfinite(left)) and np.all(np.isfinite(right))
                and l[i] < left.min() and l[i] <= right.min())


def pivots(bars: Bars, k: int) -> tuple[list[dict], list[dict]]:
    """(confirmed, provisional). Confirmed pivots have k bars on both sides; provisional ones are the newest
    bars that beat the k bars before them and everything after them so far, but lack k later bars."""
    n = len(bars.sessions)
    out = []
    for i in range(k, n - k):
        for kind, ok, price in (("high", _is_high(bars.h, i, k), bars.h[i]), ("low", _is_low(bars.l, i, k), bars.l[i])):
            if ok:
                out.append({"kind": kind, "session": bars.sessions[i], "price": float(price), "index": i,
                            "confirmed_at": bars.available[i + k]})   # when bar i+k became known
    prov = []
    for i in range(max(k, n - k), n):
        after_h, after_l = bars.h[i + 1:], bars.l[i + 1:]
        if np.isfinite(bars.h[i]) and np.all(np.isfinite(bars.h[i - k:i])) and bars.h[i] > bars.h[i - k:i].max() \
                and (after_h.size == 0 or bars.h[i] >= np.nanmax(after_h)):
            prov.append({"kind": "high", "session": bars.sessions[i], "price": float(bars.h[i]), "index": i,
                         "needs_bars": k - (n - 1 - i)})
        if np.isfinite(bars.l[i]) and np.all(np.isfinite(bars.l[i - k:i])) and bars.l[i] < bars.l[i - k:i].min() \
                and (after_l.size == 0 or bars.l[i] <= np.nanmin(after_l)):
            prov.append({"kind": "low", "session": bars.sessions[i], "price": float(bars.l[i]), "index": i,
                         "needs_bars": k - (n - 1 - i)})
    return out, prov


def label_sequence(confirmed: list[dict]) -> list[dict]:
    """Each pivot compared with the previous pivot of the same kind: HH/LH for highs, HL/LL for lows; equal
    prices are EH/EL. The first of each kind has no label."""
    last: dict[str, float] = {}
    out = []
    for p in confirmed:
        prev = last.get(p["kind"])
        lab = None
        if prev is not None:
            if p["kind"] == "high":
                lab = "HH" if p["price"] > prev else "LH" if p["price"] < prev else "EH"
            else:
                lab = "HL" if p["price"] > prev else "LL" if p["price"] < prev else "EL"
        out.append({**p, "label": lab})
        last[p["kind"]] = p["price"]
    return out


def classify(labelled: list[dict]) -> dict:
    """Trend from the latest high and latest low labels: HH+HL uptrend, LH+LL downtrend, otherwise range."""
    hi = [p for p in labelled if p["kind"] == "high" and p["label"]]
    lo = [p for p in labelled if p["kind"] == "low" and p["label"]]
    if not hi or not lo:
        return {"trend": "insufficient", "reason": "needs at least two confirmed highs and two confirmed lows"}
    h, l = hi[-1]["label"], lo[-1]["label"]
    trend = "uptrend" if (h, l) == ("HH", "HL") else "downtrend" if (h, l) == ("LH", "LL") else "range"
    return {"trend": trend, "last_high": h, "last_low": l,
            "reason": f"latest swing high is {_word(h)} and latest swing low is {_word(l)}"}


def _word(lab: str) -> str:
    return {"HH": "a higher high", "LH": "a lower high", "EH": "an equal high",
            "HL": "a higher low", "LL": "a lower low", "EL": "an equal low"}[lab]


# --- zones, trendlines, Fibonacci ------------------------------------------------------------------------

def zones(bars: Bars, confirmed: list[dict], p: TimeframeParams, atr_value: float) -> list[dict]:
    """Confirmed pivots from the last ``zone_lookback`` bars grouped by price: sorted by price, a pivot joins the
    current zone while it is within ``zone_tol_atr`` x ATR of the zone's lowest pivot, so no zone is wider than
    that (no chaining into wide bands); otherwise it starts a new zone. Deterministic."""
    n = len(bars.sessions)
    recent = sorted((q for q in confirmed if q["index"] >= n - p.zone_lookback), key=lambda q: (q["price"], q["session"]))
    tol = p.zone_tol_atr * atr_value
    groups: list[list[dict]] = []
    for q in recent:
        if groups and q["price"] - groups[-1][0]["price"] <= tol:
            groups[-1].append(q)
        else:
            groups.append([q])
    close = float(bars.c[-1])
    out = []
    for g in groups:
        lo, hi = min(q["price"] for q in g), max(q["price"] for q in g)
        mid = (lo + hi) / 2
        last = max(q["session"] for q in g)
        out.append({"low": lo, "high": hi, "mid": mid, "touches": len(g),
                    "highs": sum(q["kind"] == "high" for q in g), "lows": sum(q["kind"] == "low" for q in g),
                    "first_touch": min(q["session"] for q in g), "last_touch": last,
                    "bars_since_last_touch": n - 1 - max(q["index"] for q in g),
                    "role": "support" if hi < close else "resistance" if lo > close else "at price",
                    "distance_pct": (mid / close - 1), "distance_atr": (mid - close) / atr_value})
    return out


def trendlines(bars: Bars, confirmed: list[dict]) -> dict:
    """Line through the two most recent confirmed lows (support) and, separately, highs (resistance), in log
    price. Its value at the last bar is an extrapolation (a projection, not observed data). A break is a close
    beyond the line after the second anchor was confirmed."""
    out = {}
    lc = np.log(bars.c)
    for name, kind in (("support", "low"), ("resistance", "high")):
        pts = [q for q in confirmed if q["kind"] == kind][-2:]
        if len(pts) < 2:
            out[name] = {"unavailable": f"needs two confirmed swing {kind}s"}
            continue
        (a, b) = pts
        slope = (np.log(b["price"]) - np.log(a["price"])) / (b["index"] - a["index"])
        line = lambda i: np.log(a["price"]) + slope * (i - a["index"])      # noqa: E731
        # only bars known after the second anchor was confirmed can break the line
        start = next((i for i, av in enumerate(bars.available) if av > b["confirmed_at"]), len(bars.sessions))
        broken = None
        for i in range(start, len(bars.sessions)):
            if (kind == "low" and lc[i] < line(i)) or (kind == "high" and lc[i] > line(i)):
                broken = {"bar": bars.sessions[i], "known_at": bars.available[i]}
                break
        last = len(bars.sessions) - 1
        out[name] = {"anchors": [{"session": q["session"], "price": q["price"]} for q in pts],
                     "slope_pct_per_bar": float(np.expm1(slope)), "value_at_last_bar": float(np.exp(line(last))),
                     "projected": True, "first_close_beyond": broken,
                     "rule": f"the two most recent confirmed swing {kind}s"}
    return out


def zigzag(confirmed: list[dict]) -> list[dict]:
    """Confirmed pivots reduced to alternating highs and lows: of consecutive pivots of the same kind the more
    extreme one is kept (the higher high / the lower low; on a tie, the earlier)."""
    out: list[dict] = []
    for q in confirmed:
        if out and out[-1]["kind"] == q["kind"]:
            better = q["price"] > out[-1]["price"] if q["kind"] == "high" else q["price"] < out[-1]["price"]
            if better:
                out[-1] = q
        else:
            out.append(q)
    return out


def _valid_swing(a: dict, b: dict) -> bool:
    """A swing needs two different bars (one outside bar's high and low do not say which came first) and
    prices in the swing's order: a low below the high it rises to, a high above the low it falls to."""
    if a["session"] == b["session"]:
        return False
    return a["price"] < b["price"] if b["kind"] == "high" else a["price"] > b["price"]


def _swings(confirmed: list[dict]) -> list[tuple[dict, dict]]:
    """Consecutive (earlier, later) zigzag points that form a valid swing (see ``_valid_swing``), newest first."""
    z = zigzag(confirmed)
    return [(z[j - 1], z[j]) for j in range(len(z) - 1, 0, -1) if _valid_swing(z[j - 1], z[j])]


def fibonacci(confirmed: list[dict], alternatives: int = 2) -> dict:
    """Retracements and extensions of the latest confirmed swing: the last two points of the zigzag of confirmed
    pivots (see ``zigzag``). Up swing (low -> high): retracement r is
    high - r x (high - low); extension e is low + e x (high - low). A down swing mirrors it. The next older swings
    are listed as alternatives so no anchor pair is picked by fit."""
    sw = _swings(confirmed)
    if not sw:
        return {"unavailable": "needs a confirmed swing high and swing low on different bars, in price order"}

    def levels(a, b):
        lo, hi = (a, b) if a["kind"] == "low" else (b, a)
        rng = hi["price"] - lo["price"]
        up = b["kind"] == "high"
        ret = [{"ratio": r, "price": (hi["price"] - r * rng) if up else (lo["price"] + r * rng),
                **({"note": "conventional level (not a Fibonacci ratio)"} if r == 0.5 else {})} for r in FIB_RETRACEMENTS]
        ext = [{"ratio": e, "price": (lo["price"] + e * rng) if up else (hi["price"] - e * rng)} for e in FIB_EXTENSIONS]
        return {"direction": "up" if up else "down",
                "anchors": {"from": {"kind": a["kind"], "session": a["session"], "price": a["price"]},
                            "to": {"kind": b["kind"], "session": b["session"], "price": b["price"]}},
                "confirmed_at": b["confirmed_at"], "retracements": ret,
                "extensions": [x for x in ext if x["price"] > 0]}

    first = levels(*sw[0])
    return {**first, "rule": "latest swing of the zigzag of confirmed pivots (alternating highs and lows; of "
                             "consecutive same-kind pivots the more extreme is kept)",
            "formula": "up: retracement = high - r*(high-low), extension = low + e*(high-low); down: mirrored",
            "alternatives": [levels(*s) for s in sw[1:1 + alternatives]]}


# --- regression channels -------------------------------------------------------------------------------------

def regression(view: PointInTimeView, window: int) -> dict:
    """OLS of log close on session index over the last ``window`` sessions (the umpires' slope definition:
    ``slope x window`` is the fitted log change across the window)."""
    c = np.asarray(view.c, float)[-window:]
    if len(c) < window:
        return {"window": window, "unavailable": f"needs {window} sessions, have {len(c)}"}
    if not np.all(np.isfinite(c)) or np.any(c <= 0):
        return {"window": window, "unavailable": "missing or non-positive closes in the window"}
    y = np.log(c)
    x = np.arange(window, dtype=float)
    slope, icept = np.polyfit(x, y, 1)
    fit = icept + slope * x
    resid = y - fit
    flat = float(np.ptp(c)) == 0.0                     # identical closes: nothing for a fit to explain
    ss_tot = 0.0 if flat else float(np.sum((y - y.mean()) ** 2))
    sigma = 0.0 if flat else float(np.std(resid, ddof=2))
    end = float(fit[-1])
    out = {"window": window, "start": view.sessions[-window], "end": view.sessions[-1], "basis": "log close, split-adjusted",
           "slope_per_session": float(slope), "window_change": float(np.expm1(slope * window)),
           "r_squared": None if ss_tot == 0 else float(1 - np.sum(resid ** 2) / ss_tot),
           "residual_sigma": sigma, "fitted_at_end": float(np.exp(end)),
           "band_sigmas": BAND_SIGMAS, "upper_at_end": float(np.exp(end + BAND_SIGMAS * sigma)),
           "lower_at_end": float(np.exp(end - BAND_SIGMAS * sigma)),
           "close_vs_fit_sigmas": None if sigma == 0 else float(resid[-1] / sigma),
           "note": "residual band of the fit, not a forecast interval; R-squared is fit quality, not a probability"}
    if ss_tot == 0:
        out["r_squared_unavailable"] = "flat prices: no variance to explain"
    return out


# --- assembly ---------------------------------------------------------------------------------------------

def _timeframe(view: PointInTimeView, timeframe: str, detail: bool) -> dict:
    p = PARAMS[timeframe]
    bars = aggregate(view, timeframe)
    n = len(bars.sessions)
    base = {"timeframe": timeframe, "bars": n, "pivot_k": p.pivot_k,
            "last_completed_bar": bars.sessions[-1] if n else None}
    if n < p.min_bars:
        return {**base, "unavailable": f"needs {p.min_bars} completed {timeframe} bars, have {n}"}
    try:
        a = atr(bars.h, bars.l, bars.c, p.atr_period)
    except ValueError as e:
        return {**base, "unavailable": str(e)}
    if not np.isfinite(a) or a <= 0:
        return {**base, "unavailable": f"ATR is {a}; price has not moved"}
    conf, prov = pivots(bars, p.pivot_k)
    labelled = label_sequence(conf)
    out = {**base, "atr": a, "structure": classify(labelled),
           "zones": zones(bars, conf, p, a), "trendlines": trendlines(bars, conf), "fibonacci": fibonacci(conf),
           "provisional_pivots": [{k: v for k, v in q.items() if k != "index"} for q in prov]}
    strip = lambda q: {k: v for k, v in q.items() if k != "index"}     # noqa: E731
    out["pivots"] = [strip(q) for q in (labelled if detail else labelled[-8:])]
    return out


def analyze(view: PointInTimeView, *, detail: bool = False) -> dict:
    """Market structure for every timeframe at the view's as-of session (all inputs point-in-time)."""
    tfs = {tf: _timeframe(view, tf, detail) for tf in PARAMS}
    trends = {tf: r["structure"]["trend"] for tf, r in tfs.items() if "structure" in r}
    decided = {t for t in trends.values() if t in ("uptrend", "downtrend")}
    return {
        "version": VERSION, "symbol": view.symbol, "asof": view.asof, "daily_bars": len(view),
        "basis": f"split-adjusted as of {view.asof.isoformat()}; completed bars only",
        "params": {tf: vars(p) for tf, p in PARAMS.items()},
        "timeframes": tfs,
        "regression": [regression(view, w) for w in REGRESSION_WINDOWS],
        "agreement": {"trends": trends, "conflict": len(decided) > 1,
                      "note": "timeframes disagree" if len(decided) > 1 else
                              "no up/down conflict between timeframes" if trends else "no timeframe has enough history"},
        "summary": summarize(view, tfs),
        "forecasts": {"published": False,
                      "reason": "market-structure forecasts are not published until they are frozen prospectively and "
                                "validated out of sample (issue #54 phase 2)"},
        "entry": {"conclusion": "no supported entry",
                  "reason": "market-structure entries are research-only and have not been validated; use the outlook "
                            "and its evidence grade for actionable plans"},
        "research_status": "research_only",
    }


def nearest_zone(zs: list[dict], role: str) -> list[dict]:
    """The nearest zone of a role with at least two swing touches (a level price turned at more than once),
    or the nearest one at all when none has two."""
    cand = sorted((z for z in zs if z["role"] == role), key=lambda z: abs(z["distance_atr"]))
    return ([z for z in cand if z["touches"] >= 2] or cand)[:1]


def compact(result: dict) -> dict:
    """The analysis without pivot lists: per timeframe the structure, nearest support/resistance, trendlines
    and the latest Fibonacci swing (for get_prediction; get_market_structure returns everything)."""
    tfs = {}
    for tf, t in result["timeframes"].items():
        if "unavailable" in t:
            tfs[tf] = {k: t[k] for k in ("timeframe", "bars", "unavailable")}
            continue
        fib = t["fibonacci"]
        tfs[tf] = {"bars": t["bars"], "last_completed_bar": t["last_completed_bar"], "atr": t["atr"],
                   "structure": t["structure"],
                   "nearest_support": (nearest_zone(t["zones"], "support") or [None])[0],
                   "nearest_resistance": (nearest_zone(t["zones"], "resistance") or [None])[0],
                   "zones": len(t["zones"]), "trendlines": t["trendlines"],
                   "fibonacci": {k: v for k, v in fib.items() if k != "alternatives"},
                   "provisional_pivots": t["provisional_pivots"]}
    return {**{k: v for k, v in result.items() if k not in ("timeframes", "params")}, "timeframes": tfs}


def summarize(view: PointInTimeView, tfs: dict) -> list[str]:
    """Plain-English observations (not signals) from the daily timeframe."""
    d = tfs["daily"]
    if "unavailable" in d:
        return [f"Daily structure unavailable: {d['unavailable']}."]
    close = float(view.c[-1])
    out = [f"Daily structure: {d['structure']['trend']} ({d['structure']['reason']})."
           if d["structure"]["trend"] != "insufficient" else "Daily structure: not enough confirmed swings yet."]
    sup, res = nearest_zone(d["zones"], "support"), nearest_zone(d["zones"], "resistance")
    for z, word in ((sup, "support"), (res, "resistance")):
        if z:
            z = z[0]
            out.append(f"Nearest {word} zone {z['low']:.2f}–{z['high']:.2f} ({z['touches']} swing touch"
                       f"{'es' if z['touches'] != 1 else ''}, last {z['last_touch'].isoformat()}), "
                       f"{abs(z['distance_atr']):.1f} ATR {'below' if z['mid'] < close else 'above'} the close.")
    if d["provisional_pivots"]:
        q = d["provisional_pivots"][-1]
        out.append(f"Possible swing {q['kind']} at {q['price']:.2f} on {q['session'].isoformat()} is provisional: it "
                   f"needs {q['needs_bars']} more session{'s' if q['needs_bars'] != 1 else ''} to confirm.")
    return out


# --- learner features -----------------------------------------------------------------------------------------

LOOKBACK = 1300     # daily sessions given to ``features`` (~5 years: enough for 3+ years of weekly and 5 of monthly)

# Every feature the learner may receive, with the plain-English label used to explain a rating. Values are
# scaled to roughly [-2, 2]; a feature that cannot be computed is absent (the learner treats absent as zero).
FEATURE_LABELS = {
    "ms_trend_daily": "daily swing structure (+1 up, -1 down, 0 range)",
    "ms_trend_weekly": "weekly swing structure (+1 up, -1 down, 0 range)",
    "ms_trend_monthly": "monthly swing structure (+1 up, -1 down, 0 range)",
    "ms_tf_conflict": "daily/weekly/monthly structures disagree",
    "ms_support_atr": "distance down to the nearest support zone (ATR / 5)",
    "ms_resistance_atr": "distance up to the nearest resistance zone (ATR / 5)",
    "ms_support_touches": "swing touches of the nearest support zone (/ 3)",
    "ms_resistance_touches": "swing touches of the nearest resistance zone (/ 3)",
    "ms_fib_up": "latest daily Fibonacci swing direction (+1 up, -1 down)",
    "ms_fib_retraced": "share of the latest daily swing retraced by the close",
    "ms_reg63_dev": "close vs the 63-session regression fit (residual sigmas / 2)",
    "ms_reg252_dev": "close vs the 252-session regression fit (residual sigmas / 2)",
    "ms_reg63_change": "63-session regression change",
    "ms_reg252_change": "252-session regression change",
    "ms_reg63_r2": "63-session regression R-squared",
    "ms_reg252_r2": "252-session regression R-squared",
    "ms_support_line_broken": "a close below the daily support trendline",
    "ms_resistance_line_broken": "a close above the daily resistance trendline",
    "ms_provisional_high": "a provisional daily swing high is forming",
    "ms_provisional_low": "a provisional daily swing low is forming",
}
_TREND = {"uptrend": 1.0, "downtrend": -1.0, "range": 0.0}


def _clip(x: float, lo: float, hi: float) -> float:
    return float(min(hi, max(lo, x)))


def features(view: PointInTimeView) -> dict[str, float]:
    """Market structure at the view's close as learner inputs (point-in-time like ``analyze``; give it the last
    ``LOOKBACK`` sessions). Keys are in ``FEATURE_LABELS``; anything unavailable is omitted, never guessed."""
    r = analyze(view)
    out: dict[str, float] = {}
    tfs = r["timeframes"]
    for tf in ("daily", "weekly", "monthly"):
        t = tfs[tf]
        if "structure" in t and t["structure"]["trend"] in _TREND:
            out[f"ms_trend_{tf}"] = _TREND[t["structure"]["trend"]]
    if r["agreement"]["conflict"]:
        out["ms_tf_conflict"] = 1.0
    d = tfs["daily"]
    if "unavailable" not in d:
        close = float(view.c[-1])
        for role in ("support", "resistance"):
            z = nearest_zone(d["zones"], role)
            if z:
                out[f"ms_{role}_atr"] = _clip(abs(z[0]["distance_atr"]) / 5, 0, 2)
                out[f"ms_{role}_touches"] = _clip(z[0]["touches"] / 3, 0, 2)
        f = d["fibonacci"]
        if "unavailable" not in f:
            hi = max(f["anchors"]["from"]["price"], f["anchors"]["to"]["price"])
            lo = min(f["anchors"]["from"]["price"], f["anchors"]["to"]["price"])
            up = f["direction"] == "up"
            out["ms_fib_up"] = 1.0 if up else -1.0
            out["ms_fib_retraced"] = _clip(((hi - close) if up else (close - lo)) / (hi - lo), -0.5, 1.5)
        for name, word in (("support", "support"), ("resistance", "resistance")):
            tl = d["trendlines"].get(name) or {}
            if tl.get("first_close_beyond"):
                out[f"ms_{word}_line_broken"] = 1.0
        for q in d["provisional_pivots"]:
            out[f"ms_provisional_{q['kind']}"] = 1.0
    for g in r["regression"]:
        if "unavailable" in g:
            continue
        w = g["window"]
        if g["close_vs_fit_sigmas"] is not None:
            out[f"ms_reg{w}_dev"] = _clip(g["close_vs_fit_sigmas"] / 2, -2, 2)
        out[f"ms_reg{w}_change"] = _clip(g["window_change"], -1, 1)
        if g["r_squared"] is not None:
            out[f"ms_reg{w}_r2"] = g["r_squared"]
    return out
