"""Market structure (issue #54 phase 1): point-in-time pivots, aggregation, zones, Fibonacci, regression, and the
MCP/website contract. Real NVDA history (recorded fixture) for behaviour; tiny clearly-marked test-only series
for the exact edge cases (ties, flat prices, a fresh listing)."""

import datetime as dt
import json
import re

import numpy as np
import pytest

from stocks_service import structure
from stocks_service.strategies.view import PointInTimeView

from .conftest import NVDA_LONG, raw_daily
from .test_paper import world  # noqa: F401  (fixture)

SPLIT_2024 = dt.date(2024, 6, 10)


@pytest.fixture(scope="module")
def nvda():
    bars, splits = raw_daily(NVDA_LONG, "NVDA")
    return PointInTimeView.from_raw("NVDA", bars, splits, bars[-1]["session"])


def _test_only_view(highs, lows=None, closes=None, start=dt.date(2024, 1, 1)):
    """TEST-ONLY input (not market data): consecutive weekdays with the given highs/lows/closes."""
    lows = lows if lows is not None else [x - 1 for x in highs]
    closes = closes if closes is not None else [(a + b) / 2 for a, b in zip(highs, lows)]
    days, d = [], start
    while len(days) < len(highs):
        if d.weekday() < 5:
            days.append(d)
        d += dt.timedelta(days=1)
    bars = [{"session": s, "o": c, "h": h, "l": l, "c": c, "v": 1.0} for s, h, l, c in zip(days, highs, lows, closes)]
    return PointInTimeView.from_raw("TEST", bars, [], days[-1])


def _strip(p):
    return {k: p[k] for k in ("kind", "session", "price", "confirmed_at")}


# --- no hindsight -------------------------------------------------------------------------------------------

def test_pivots_never_use_later_bars_and_never_change_once_confirmed(nvda):
    full = {tf: [_strip(p) for p in structure.analyze(nvda, detail=True)["timeframes"][tf]["pivots"]]
            for tf in ("daily", "weekly")}
    cutoffs = [s for s in nvda.sessions if s >= SPLIT_2024][5::23]      # same split basis as the full view
    assert len(cutoffs) >= 10
    for cut in cutoffs:
        r = structure.analyze(nvda.truncated(cut), detail=True)
        for tf in ("daily", "weekly"):
            t = r["timeframes"][tf]
            got = [_strip(p) for p in t["pivots"]]
            assert all(p["confirmed_at"] <= cut for p in got)
            # exactly the full history's pivots confirmed (known) by the cutoff, identical in every field
            assert got == [p for p in full[tf] if p["confirmed_at"] <= cut], (tf, cut)
            assert all(p["session"] <= cut for p in t["provisional_pivots"])


def test_before_a_split_the_same_swings_are_found_on_that_days_price_basis(nvda):
    cut = dt.date(2024, 5, 31)                       # before the 10:1 split: prices are pre-split
    early = structure.analyze(nvda.truncated(cut), detail=True)["timeframes"]["daily"]["pivots"]
    late = {(p["kind"], p["session"]): p for p in structure.analyze(nvda, detail=True)["timeframes"]["daily"]["pivots"]}
    for p in early[-10:]:
        q = late[(p["kind"], p["session"])]
        assert p["price"] == pytest.approx(q["price"] * 10, rel=1e-9)


def test_weekly_and_monthly_bars_exclude_the_period_in_progress(nvda):
    wed = dt.date(2025, 5, 28)
    v = nvda.truncated(wed)
    wk = structure.aggregate(v, "weekly")
    assert wk.sessions[-1] == dt.date(2025, 5, 23)                       # the week of the 28th is in progress
    week = [i for i, s in enumerate(v.sessions) if dt.date(2025, 5, 19) <= s <= dt.date(2025, 5, 23)]
    assert wk.h[-1] == max(v.h[i] for i in week) and wk.l[-1] == min(v.l[i] for i in week)
    assert wk.o[-1] == v.o[week[0]] and wk.c[-1] == v.c[week[-1]]
    mo = structure.aggregate(v, "monthly")
    assert mo.sessions[-1] == dt.date(2025, 4, 30)


# --- definitions on exact inputs ---------------------------------------------------------------------------

def test_tied_highs_give_one_pivot_at_the_earliest_bar():
    hs = [10, 11, 12, 13, 14, 20, 20, 14, 13, 12, 11, 10, 9]
    conf, _ = structure.pivots(structure.daily_bars(_test_only_view(hs)), 5)
    highs = [p for p in conf if p["kind"] == "high"]
    assert [p["index"] for p in highs] == [5] and highs[0]["confirmed_at"] == _test_only_view(hs).sessions[10]


def test_provisional_pivot_waits_for_its_confirmation_bars():
    hs = [10, 11, 12, 13, 14, 15, 16, 20, 19, 18]
    conf, prov = structure.pivots(structure.daily_bars(_test_only_view(hs)), 5)
    assert not [p for p in conf if p["kind"] == "high"]
    p = next(p for p in prov if p["kind"] == "high")
    assert p["price"] == 20 and p["needs_bars"] == 3


def test_structure_labels_and_trend():
    seq = [{"kind": k, "price": x, "session": dt.date(2024, 1, i + 1)} for i, (k, x) in
           enumerate([("low", 10), ("high", 20), ("low", 12), ("high", 25)])]
    lab = structure.label_sequence(seq)
    assert [p["label"] for p in lab] == [None, None, "HL", "HH"]
    assert structure.classify(lab)["trend"] == "uptrend"
    lab = structure.label_sequence(seq[:2])
    assert structure.classify(lab)["trend"] == "insufficient"


def test_fibonacci_formula_anchor_rule_and_alternatives():
    seq = [{"kind": "low", "price": 100.0, "session": dt.date(2024, 1, 2), "confirmed_at": dt.date(2024, 1, 9)},
           {"kind": "high", "price": 150.0, "session": dt.date(2024, 2, 1), "confirmed_at": dt.date(2024, 2, 8)},
           {"kind": "high", "price": 140.0, "session": dt.date(2024, 2, 20), "confirmed_at": dt.date(2024, 2, 27)},  # kept out
           {"kind": "low", "price": 120.0, "session": dt.date(2024, 3, 1), "confirmed_at": dt.date(2024, 3, 8)}]
    f = structure.fibonacci(seq)
    assert f["direction"] == "down" and f["anchors"]["from"]["price"] == 150.0 and f["anchors"]["to"]["price"] == 120.0
    r = {x["ratio"]: x["price"] for x in f["retracements"]}
    assert r[0.618] == pytest.approx(120 + 0.618 * 30) and r[0.5] == pytest.approx(135)
    assert next(x for x in f["retracements"] if x["ratio"] == 0.5)["note"].startswith("conventional")
    e = {x["ratio"]: x["price"] for x in f["extensions"]}
    assert e[1.618] == pytest.approx(150 - 1.618 * 30)
    alt = f["alternatives"][0]
    assert alt["direction"] == "up" and {x["ratio"]: x["price"] for x in alt["retracements"]}[0.382] == pytest.approx(150 - 0.382 * 50)
    assert structure.fibonacci(seq[:1])["unavailable"]


def test_zones_are_never_wider_than_the_tolerance(nvda):
    t = structure.analyze(nvda)["timeframes"]["daily"]
    tol = structure.PARAMS["daily"].zone_tol_atr * t["atr"]
    assert t["zones"] and all(z["high"] - z["low"] <= tol + 1e-9 for z in t["zones"])
    close = float(nvda.c[-1])
    for z in t["zones"]:
        assert z["role"] == ("support" if z["high"] < close else "resistance" if z["low"] > close else "at price")


def test_regression_matches_the_umpires_slope_and_handles_flat_prices(nvda):
    r = structure.regression(nvda, 63)
    y = np.log(np.asarray(nvda.c[-63:], float))
    assert r["slope_per_session"] * 63 == pytest.approx(np.polyfit(np.arange(63.0), y, 1)[0] * 63)
    assert r["lower_at_end"] < r["fitted_at_end"] < r["upper_at_end"] and 0 <= r["r_squared"] <= 1
    flat = structure.regression(_test_only_view([10.0] * 70, [10.0] * 70, [10.0] * 70), 63)
    assert flat["r_squared"] is None and flat["r_squared_unavailable"] and flat["residual_sigma"] == 0
    assert structure.regression(_test_only_view([10.0] * 20), 63)["unavailable"] == "needs 63 sessions, have 20"


def test_a_fresh_listing_reports_insufficient_history_everywhere():
    v = _test_only_view([100 + i for i in range(10)])
    r = structure.analyze(v)
    assert all("unavailable" in t for t in r["timeframes"].values())
    assert all("unavailable" in g for g in r["regression"])
    assert r["summary"][0].startswith("Daily structure unavailable") and r["agreement"]["trends"] == {}


def test_flat_prices_are_unavailable_not_invented():
    v = _test_only_view([10.0] * 80, [10.0] * 80, [10.0] * 80)
    assert "ATR is 0.0" in structure.analyze(v)["timeframes"]["daily"]["unavailable"]


def test_nothing_is_published_as_a_forecast_or_entry(nvda):
    r = structure.analyze(nvda)
    assert r["forecasts"]["published"] is False and r["entry"]["conclusion"] == "no supported entry"
    assert r["research_status"] == "research_only" and r["version"] == structure.VERSION


# --- MCP and website agree ------------------------------------------------------------------------------------

def test_mcp_and_chart_carry_identical_levels(db, world):  # noqa: F811
    from .test_mcp import IDENT, _call, _client
    with _client(db) as c:
        full, err = _call(c, "get_market_structure", **IDENT, symbol="nvda")
        assert not err and full["symbol"] == "NVDA" and set(full["timeframes"]) == {"daily", "weekly", "monthly"}
        p0 = full["timeframes"]["daily"]["pivots"][0]
        assert {"kind", "session", "price", "confirmed_at", "label"} <= set(p0)
        wk, _ = _call(c, "get_market_structure", **IDENT, symbol="NVDA", timeframe="weekly")
        assert set(wk["timeframes"]) == {"weekly"}
        msg, err = _call(c, "get_market_structure", **IDENT, symbol="NVDA", timeframe="hourly")
        assert err and "timeframe must be one of" in msg
        msg, err = _call(c, "get_market_structure", **IDENT, symbol="ZZZZ")
        assert err and "not on the watch list" in msg
        pred, _ = _call(c, "get_prediction", **IDENT, symbol="NVDA")
        ms = pred["market_structure"]
        assert "pivots" not in ms["timeframes"]["daily"] and ms["summary"] == full["summary"]
        assert ms["timeframes"]["daily"]["fibonacci"]["retracements"] == full["timeframes"]["daily"]["fibonacci"]["retracements"]
        c.post("/login", data={"password": "pw"})
        page = c.get("/symbol/NVDA").text
        assert "Market structure" in page and "no supported entry" in page
        chart = json.loads(re.search(r'<script type="application/json" id="market-structure">(.*?)</script>', page, re.S).group(1))
        assert chart["daily"]["pivots"] == full["timeframes"]["daily"]["pivots"]
        assert chart["daily"]["zones"] == full["timeframes"]["daily"]["zones"]
        assert chart["regression"] == full["regression"]
        hist = json.loads(re.search(r'<script type="application/json" id="price-history">(.*?)</script>', page, re.S).group(1))
        assert len(hist["opens"]) == len(hist["highs"]) == len(hist["lows"]) == len(hist["closes"])


def test_a_weekly_pivot_is_confirmed_only_when_its_week_is_known_complete(nvda):
    t = structure.analyze(nvda, detail=True)["timeframes"]["weekly"]
    for p in t["pivots"]:
        assert p["confirmed_at"].weekday() <= 4 and p["confirmed_at"] > p["session"]
        # the confirmation bar's week ended before confirmed_at: it is the first session of a later ISO week
        assert p["confirmed_at"].isocalendar()[:2] != p["session"].isocalendar()[:2]


def test_fibonacci_ignores_same_bar_and_out_of_order_swings():
    d = dt.date
    outside = [{"kind": "low", "price": 90.0, "session": d(2024, 1, 2), "confirmed_at": d(2024, 1, 9)},
               {"kind": "high", "price": 120.0, "session": d(2024, 2, 1), "confirmed_at": d(2024, 2, 8)},
               {"kind": "low", "price": 100.0, "session": d(2024, 2, 1), "confirmed_at": d(2024, 2, 8)}]   # same bar
    f = structure.fibonacci(outside)
    assert f["anchors"]["from"]["price"] == 90.0 and f["anchors"]["to"]["price"] == 120.0      # the older valid swing
    gap = [{"kind": "high", "price": 100.0, "session": d(2024, 1, 2), "confirmed_at": d(2024, 1, 9)},
           {"kind": "low", "price": 110.0, "session": d(2024, 3, 1), "confirmed_at": d(2024, 3, 8)}]      # low above high
    assert "price order" in structure.fibonacci(gap)["unavailable"]
    assert all(alt["anchors"]["from"]["session"] != alt["anchors"]["to"]["session"]
               for alt in [f] + f["alternatives"])
