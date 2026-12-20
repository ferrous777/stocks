"""MCP tools for agents: their own paper accounts and custom orders, and the research toolkit (algorithms,
backtests, simulations, odds, data, indicators, reports), on the recorded real-market world."""

import datetime as dt

import pytest

from stocks_service import scoring
from stocks_service.paper import broker

from .test_mcp import IDENT, _call, _client
from .test_paper import EVENING, LATER, world  # noqa: F401  (fixture)


@pytest.fixture
def at_evening(monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: EVENING)


# --- own paper account ---------------------------------------------------------------------------------

def test_an_agent_creates_its_own_account_with_a_paired_baseline(db, world, at_evening):  # noqa: F811
    with _client(db) as c:
        res, err = _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="Claude's account",
                         starting_cash=50_000)
        assert not err and res["baseline"] == "claude-1-baseline" and res["links"]["account"].endswith("/paper/claude-1")
        acc, base = db.accounts.find_one({"_id": "claude-1"}), db.accounts.find_one({"_id": "claude-1-baseline"})
        assert acc["policy"] == "agent" and acc["paired_baseline"] == "claude-1-baseline"
        assert acc["created_by"]["agent_id"] == IDENT["agent_id"]
        assert base["policy"] == "baseline_v1@1" and base["starting_cash"] == acc["starting_cash"] == 50_000
        assert base["risk_profile"] == acc["risk_profile"] and base["cost_profile"] == acc["cost_profile"]
        msg, err = _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="again")
        assert err and "already exists" in msg
        msg, err = _call(c, "create_paper_account", **IDENT, account_id="Bad Id!", name="x")
        assert err and "account_id must be" in msg
        msg, err = _call(c, "create_paper_account", **IDENT, account_id="solo", name="x", risk_profile="nope@1")
        assert err and "nope@1" in msg and db.accounts.find_one({"_id": "solo-baseline"}) is None   # nothing left behind
        solo, err = _call(c, "create_paper_account", **IDENT, account_id="solo", name="x", with_baseline=False)
        assert not err and solo["baseline"] is None
        prof, _ = _call(c, "list_profiles", **IDENT)
        assert [p["id"] for p in prof["risk_profiles"]] == ["default@1"] and prof["cost_profiles"]
        listed, _ = _call(c, "list_accounts", **IDENT, kind="paper")
        assert {"claude-1", "claude-1-baseline", "solo"} <= {r["account_id"] for r in listed["paper"]}


def test_custom_orders_use_the_agents_levels_under_the_same_rules(db, world, at_evening):  # noqa: F811
    with _client(db) as c:
        _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="C")
        close = float(db.bars.find_one({"symbol": "NVDA", "interval": "1d"}, sort=[("session", -1)])["c"])
        base = dict(account_id="claude-1", symbol="nvda", side="long", entry_limit=round(close * 0.99, 2),
                    stop=round(close * 0.93, 2), target=round(close * 1.15, 2), rationale="pullback to support")
        res, err = _call(c, "place_custom_paper_order", **IDENT, **base, qty=10, idempotency_key="claude-nvda-1")
        assert not err and "rejected" not in res, res
        o = db.orders.find_one({"account_id": "claude-1"})
        assert (o["limit"], o["stop"], o["target"]) == (base["entry_limit"], base["stop"], base["target"])
        assert o["source"] == "agent:custom" and o["eligible_session"].date() == dt.date(2025, 4, 1)
        assert o["sigma1"] > 0 and o["decided_by"]["rationale"] == "pullback to support"
        again, _ = _call(c, "place_custom_paper_order", **IDENT, **base, qty=10, idempotency_key="claude-nvda-1")
        assert again["replayed"] is True
        res, _ = _call(c, "place_custom_paper_order", **IDENT, **base, qty=10, idempotency_key="claude-nvda-2")
        assert any("open long order or position" in w for w in res["warnings"])    # warned, not refused
        res, _ = _call(c, "place_custom_paper_order", **IDENT, **{**base, "symbol": "SPY", "stop": base["target"]},
                       qty=1, idempotency_key="claude-spy-1")
        assert "stop < entry < target" in res["rejected"]                            # levels validated
        res, _ = _call(c, "place_custom_paper_order", **IDENT, **{**base, "symbol": "SPY", "entry_limit": 550,
                                                                  "stop": 520, "target": 600}, qty=10_000_000,
                       idempotency_key="claude-spy-2")
        assert any("risk limit" in w for w in res["warnings"]) and any("qty cut" in w for w in res["warnings"])
        assert res["qty"] < 10_000_000
        res, err = _call(c, "place_custom_paper_order", **IDENT, **{**base, "account_id": "fidelity-1234"}, qty=1,
                         idempotency_key="claude-real-1")
        assert err or "rejected" in res                                              # never a real account
        assert db.orders.count_documents({"account_id": "fidelity-1234"}) == 0
    # the order runs through the shared simulator and is scored like every other paper order
    db.bars.insert_many(world)
    broker.process_account(db, "claude-1", LATER)
    o = db.orders.find_one({"account_id": "claude-1", "idempotency_key": "claude-nvda-1"})
    assert o["status"] in ("filled", "closed", "not_filled")
    if o["status"] in ("closed", "not_filled"):
        scoring.score_paper_orders(db, LATER)
        assert db.paper_rewards.find_one({"_id": o["_id"]})


def test_a_late_custom_order_waits_for_the_next_open(db, world, monkeypatch):  # noqa: F811
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: EVENING)
    with _client(db) as c:
        _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="C")
        monkeypatch.setattr("stocks_service.mcp_server._now", lambda: dt.datetime(2025, 4, 1, 14, 0, tzinfo=dt.timezone.utc))
        res, _ = _call(c, "place_custom_paper_order", **IDENT, account_id="claude-1", symbol="SPY", side="long", qty=1,
                       entry_limit=500, stop=480, target=540, idempotency_key="late-order-1", rationale="too late")
        assert any("had already opened" in w for w in res["warnings"])
        assert res["eligible_session"].startswith("2025-04-02")


# --- research ------------------------------------------------------------------------------------------------

def test_algorithms_can_be_listed_and_run_at_any_past_close(db, world):  # noqa: F811
    with _client(db) as c:
        ls, _ = _call(c, "list_strategies", **IDENT)
        keys = {s["key"] for s in ls["strategies"]}
        assert "ensemble@1" in keys and all("params" in s and "status" in s for s in ls["strategies"])
        allp, _ = _call(c, "run_strategy", **IDENT, symbol="NVDA")
        assert {d["strategy"] for d in allp["decisions"]} == keys and allp["asof"] == "2025-03-31"
        one, _ = _call(c, "run_strategy", **IDENT, symbol="NVDA", strategy="macd@1", asof="2023-06-01")
        assert one["asof"] == "2023-06-01" and [d["strategy"] for d in one["decisions"]] == ["macd@1"]
        msg, err = _call(c, "run_strategy", **IDENT, symbol="NVDA", strategy="nope@9")
        assert err and "unknown strategy" in msg
        msg, err = _call(c, "run_strategy", **IDENT, symbol="NVDA", asof="2030-01-01")
        assert err and "future" in msg


def test_backtests_run_on_request_and_warn_when_they_use_the_holdout(db, world):  # noqa: F811
    with _client(db) as c:
        bt, err = _call(c, "backtest", **IDENT, strategy="ma_crossover@1", symbols=["NVDA", "INTC"],
                        start="2021-01-04", end="2023-06-30", stop_atr=2.5, target_atr=5)
        assert not err, bt
        ev = bt["evaluation"]
        assert {"cagr", "sharpe", "max_drawdown"} <= set(ev["metrics"]) and "SPY" in ev["comparisons"]
        assert bt["params"]["levels"] == [["atr_period", 14], ["entry_atr", 0.0], ["stop_atr", 2.5], ["target_atr", 5]]
        assert bt["equity_monthly"] and bt["equity_monthly"][-1]["date"] <= "2023-06-30"
        assert bt["holdout_used"] is None
        hb, err = _call(c, "backtest", **IDENT, strategy="ma_crossover@1", symbols=["NVDA"],
                        start="2023-01-03", end="2024-08-30")                       # its trades run into the holdout
        assert not err and hb["holdout_used"]["warning"].startswith("this run used prices from the sealed holdout")
        assert db.holdout_accesses.count_documents({"tool": "backtest"}) == 1
        rep, _ = _call(c, "get_research_report", **IDENT)
        assert rep["holdout"]["agent_accesses"] == 1                              # disclosed
        msg, err = _call(c, "backtest", **IDENT, strategy="ma_crossover@1", symbols=["ZZZZ"], start="2021-01-04",
                         end="2022-01-03")
        assert err and "not tradable" in msg
        msg, err = _call(c, "backtest", **IDENT, strategy="ma_crossover@1", start="2021-01-04", end="2022-01-03",
                         risk_per_trade=0.9)
        assert err and "risk_per_trade" in msg


def test_trades_can_be_simulated_and_odds_estimated(db, world):  # noqa: F811
    with _client(db) as c:
        px = float(db.bars.find_one({"symbol": "SPY", "session": dt.datetime(2023, 6, 1, tzinfo=dt.timezone.utc)})["c"])
        sim, err = _call(c, "simulate_trade", **IDENT, symbol="SPY", side="long", entry_limit=round(px * 1.01, 2),
                         stop=round(px * 0.95, 2), target=round(px * 1.05, 2), decided="2023-06-01")
        assert not err, sim
        assert sim["outcome"]["fill_session"] == "2023-06-02" and sim["outcome"]["result"] in ("target", "stop", "timeout")
        assert "net_return" in sim["returns"]
        hs, err = _call(c, "simulate_trade", **IDENT, symbol="SPY", side="long", entry_limit=570, stop=540, target=600,
                        decided="2024-10-01")
        assert not err and hs["holdout_used"]["warning"]
        odds, err = _call(c, "estimate_odds", **IDENT, symbol="NVDA", side="long", entry_limit=108, stop=100, target=125)
        assert not err and odds["estimate"]["p_target"] is not None
        msg, err = _call(c, "estimate_odds", **IDENT, symbol="NVDA", side="long", entry_limit=108, stop=110, target=125)
        assert err and "stop < entry" in msg


def test_data_indicators_and_reports(db, world):  # noqa: F811
    with _client(db) as c:
        h, _ = _call(c, "get_price_history", **IDENT, symbol="NVDA", limit=5)
        assert h["count"] == 5 and h["bars"][-1]["session"] == "2025-03-31" and set(h["bars"][0]) >= {"open", "volume"}
        h2, _ = _call(c, "get_price_history", **IDENT, symbol="NVDA", start="2024-01-02", end="2024-01-10")
        assert [b["session"] for b in h2["bars"]][0] == "2024-01-02" and h2["count"] == 7     # Jan 2-5, 8-10
        ind, _ = _call(c, "get_indicators", **IDENT, symbol="NVDA")
        assert ind["sma_200"] and 0 <= ind["rsi_14"] <= 100 and set(ind["macd_12_26_9"]) == {"macd", "signal", "histogram"}
        assert ind["bollinger_20_2"]["lower"] < ind["bollinger_20_2"]["upper"] and ind["return_21"] is not None
        old, _ = _call(c, "get_indicators", **IDENT, symbol="NVDA", asof="2021-01-04")
        assert old["asof"] == "2021-01-04"
        rep, _ = _call(c, "get_research_report", **IDENT)
        assert rep["holdout"]["window"] == ["2024-11-18", "2025-05-30"]
        msg, err = _call(c, "get_performance_report", **IDENT)
        assert err and "no performance report yet" in msg
        msg, err = _call(c, "get_score_history", **IDENT, symbol="NVDA")
        assert err and "no logged recommendations" in msg
        scoring.log_live_decisions(db, EVENING)
        sh, _ = _call(c, "get_score_history", **IDENT, symbol="NVDA", limit=3)
        assert sh["records"] and sh["records"][0]["symbol"] == "NVDA"
        msg, err = _call(c, "get_price_history", **IDENT, symbol="ZZZZ")
        assert err and "not on the watch list" in msg


# --- review regressions -----------------------------------------------------------------------------------

def test_a_late_order_rolls_to_a_later_session_and_still_executes(db, world):  # noqa: F811
    broker.create_paper_account(db, account_id="p", name="P", starting_cash=100_000.0, risk_profile="default@1",
                                now=EVENING)
    late = broker.place_order(db, "p", symbol="SPY", side="long", qty=1, idempotency_key="late-spy-1",
                              decided_by={}, now=dt.datetime(2025, 4, 1, 14, tzinfo=dt.timezone.utc))
    assert late["order"]["eligible_session"].date() == dt.date(2025, 4, 2)
    db.bars.insert_many(world)
    out = broker.process_account(db, "p", LATER)
    assert out["stalled"] is None and out["processed"][-1] == "2025-06-02"          # no data-gap stall
    o = db.orders.find_one({"idempotency_key": "late-spy-1"})
    assert o["status"] in ("filled", "closed", "not_filled")
    if o.get("fill_session"):
        assert o["fill_session"].date() == dt.date(2025, 4, 2)                     # fills on its own session


def test_opposite_positions_in_one_ticker_are_refused_as_an_accounting_limit(db, world):  # noqa: F811
    broker.create_paper_account(db, account_id="p", name="P", starting_cash=100_000.0, risk_profile="default@1",
                                now=EVENING)
    broker.place_order(db, "p", symbol="QQQ", side="long", qty=1, idempotency_key="qqq-long-1", decided_by={}, now=EVENING)
    with pytest.raises(broker.AccountError, match="cannot be held alongside"):
        broker.place_order(db, "p", symbol="QQQ", side="short", qty=1, idempotency_key="qqq-short-1", decided_by={},
                           now=EVENING)


def test_impossible_orders_are_errors_not_warnings(db, world, at_evening):  # noqa: F811
    db.symbols.update_one({"_id": "QQQM"}, {"$set": {"asset_class": "mutual_fund", "tradable": False}})
    with _client(db) as c:
        _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="C")
        res, _ = _call(c, "place_custom_paper_order", **IDENT, account_id="claude-1", symbol="QQQM", side="long", qty=1,
                       entry_limit=200, stop=190, target=220, idempotency_key="fund-order-1", rationale="nav fund")
        assert "cannot simulate limit fills" in res["rejected"]
        res, _ = _call(c, "place_custom_paper_order", **IDENT, account_id="claude-1", symbol="SPY", side="long", qty=1,
                       entry_limit=0, stop=-1, target=1, idempotency_key="zero-order-1", rationale="bad prices")
        assert "positive prices" in res["rejected"]
        msg, err = _call(c, "simulate_trade", **IDENT, symbol="SPY", side="long", entry_limit=0, stop=-1, target=1,
                         decided="2023-06-01")
        assert err and "positive prices" in msg
        msg, err = _call(c, "get_indicators", **IDENT, symbol="NVDA", asof="2030-01-01")
        assert err and "future" in msg
        msg, err = _call(c, "get_indicators", **IDENT, symbol="NVDA", asof="1990-01-02")
        assert err and "no bars on or before" in msg


def test_paused_sources_warn_and_keep_their_own_plan(db, world):  # noqa: F811
    from stocks_service.outlook import build
    raw = db.outlook_runs.find_one(sort=[("created_at", -1)])
    i, row = next((i, r) for i, r in enumerate(raw["rows"]) if r.get("plan"))
    row["source"] = "signal:macd@1"                    # a strategy-sourced row in the stored build
    db.outlook_runs.update_one({"_id": raw["_id"]}, {"$set": {f"rows.{i}.source": row["source"]}})
    db.strategy_versions.update_one({"_id": row["source"].removeprefix("signal:")}, {"$set": {"status": "paused"}},
                                    upsert=True)
    assert next(r for r in build.latest_outlook(db)["rows"]
                if r["symbol"] == row["symbol"] and r["side"] == row["side"])["source"] != row["source"]   # demoted
    broker.create_paper_account(db, account_id="p", name="P", starting_cash=100_000.0, risk_profile="default@1",
                                now=EVENING)
    res = broker.place_order(db, "p", symbol=row["symbol"], side=row["side"], qty=1, idempotency_key="paused-src-1",
                             decided_by={}, now=EVENING)
    assert any("paused or retired" in w for w in res["warnings"]) and res["order"]["source"] == row["source"]


def test_an_experiment_baseline_does_not_break_strategy_account_provisioning(db, world, at_evening):  # noqa: F811
    from stocks_service.paper import strategy_accounts
    broker.create_paper_account(db, account_id="paper-baseline", name="Baseline", starting_cash=100_000.0,
                                risk_profile="default@1", policy="baseline_v1@1", now=EVENING)
    with _client(db) as c:
        _call(c, "create_paper_account", **IDENT, account_id="claude-1", name="C")
    assert db.accounts.find_one({"_id": "claude-1-baseline"})["experiment_of"] == "claude-1"
    tpl, why = strategy_accounts._template(db)
    assert tpl and tpl["_id"] == "paper-baseline", why


def test_backtest_warm_up_reads_are_disclosed_and_the_universe_is_bounded(db, world, monkeypatch):  # noqa: F811
    from stocks_service import mcp_research
    # move the sealed window so a backtest starting right after it only reads it through its warm-up
    db.holdouts.update_one({"_id": "primary"}, {"$set": {"start": dt.datetime(2022, 1, 3, tzinfo=dt.timezone.utc),
                                                          "end": dt.datetime(2022, 6, 30, tzinfo=dt.timezone.utc)}})
    with _client(db) as c:
        bt, err = _call(c, "backtest", **IDENT, strategy="macd@1", symbols=["NVDA"], start="2022-08-01", end="2022-09-30")
        assert not err and bt["holdout_used"] is not None
        monkeypatch.setattr(mcp_research, "MAX_BACKTEST_SYMBOLS", 2)
        msg, err = _call(c, "backtest", **IDENT, strategy="macd@1", start="2021-01-04", end="2021-06-30")
        assert err and "symbols per backtest" in msg                          # the default universe counts too


# --- forward-tested backtests ----------------------------------------------------------------------------

def _decimals_ok(x, places=4):
    if isinstance(x, float):
        return round(x, places) == x
    if isinstance(x, dict):
        return all(_decimals_ok(v, places) for v in x.values())
    if isinstance(x, list):
        return all(_decimals_ok(v, places) for v in x)
    return True


def test_forward_test_tunes_before_the_window_and_compares_with_buy_and_hold_on_the_same_dates(db, world):  # noqa: F811
    orders_before = db.orders.count_documents({})
    with _client(db) as c:
        ft, err = _call(c, "forward_test", **IDENT, strategy="momentum@1", symbol="spy", test_start="2023-07-03",
                        test_end="2024-03-28", tune_years=3)
    assert not err, ft
    assert ft["method"] == "forward_test@1" and ft["symbol"] == "SPY"
    assert ft["test_window"] == {"start": "2023-07-03", "end": "2024-03-28", "sessions": 187}
    tw = ft["tuning_window"]
    assert tw["end"] == "2023-06-30" and tw["start"] == "2020-07-01" and tw["ends_before_test"] is True
    # the benchmark is the same ticker held over exactly the test sessions
    bh = ft["buy_and_hold"]
    assert ft["benchmark"] == "buy and hold SPY" == bh["name"]
    assert (bh["start"], bh["end"], bh["sessions"]) == ("2023-07-03", "2024-03-28", 187) == \
        (ft["test_window"]["start"], ft["test_window"]["end"], ft["result"]["sessions"])
    first = db.bars.find_one({"symbol": "SPY", "interval": "1d", "session": dt.datetime(2023, 7, 3, tzinfo=dt.timezone.utc)})
    last = db.bars.find_one({"symbol": "SPY", "interval": "1d", "session": dt.datetime(2024, 3, 28, tzinfo=dt.timezone.utc)})
    assert abs(bh["total_return"] - (last["c"] / first["c"] - 1)) < 0.02      # price change plus about a year's dividends
    # the settings came from the grid, scored on the tuning window
    sel = ft["selection"]
    assert len(sel["candidates"]) == 9
    best = max(x["score"] for x in sel["candidates"])
    assert {"stop_atr": ft["selected_settings"]["stop_atr"], "target_atr": ft["selected_settings"]["target_atr"]} \
        in [{"stop_atr": x["stop_atr"], "target_atr": x["target_atr"]} for x in sel["candidates"] if x["score"] == best]
    assert ft["params"]["levels"][2:] == [["stop_atr", ft["selected_settings"]["stop_atr"]],
                                          ["target_atr", ft["selected_settings"]["target_atr"]]]
    assert ft["trades"] == ft["result"]["trades"] and {"total_return", "cagr", "sharpe", "max_drawdown"} <= set(ft["result"])
    assert len(ft["excess_vs_buy_and_hold"]["ci95"]) == 2
    assert _decimals_ok(ft) and ft["holdout_used"] is None
    assert db.orders.count_documents({}) == orders_before                     # a test places no order


def test_forward_test_selection_cannot_see_bars_after_the_tuning_window(db, world):  # noqa: F811
    args = dict(strategy="momentum@1", symbol="SPY", test_start="2023-07-03", test_end="2024-03-28", tune_years=3)
    with _client(db) as c:
        before, err = _call(c, "forward_test", **IDENT, **args)
        assert not err, before
        # rewrite every SPY bar from the first test session on with a steady drift: the future changes ...
        later = list(db.bars.find({"symbol": "SPY", "interval": "1d",
                                   "session": {"$gte": dt.datetime(2023, 7, 3, tzinfo=dt.timezone.utc)}}).sort("session", 1))
        for k, b in enumerate(later):
            f = 1 + 0.002 * (k + 1)
            db.bars.update_one({"_id": b["_id"]}, {"$set": {x: b[x] * f for x in ("o", "h", "l", "c")}})
        after, err = _call(c, "forward_test", **IDENT, **args)
        assert not err, after
    assert after["buy_and_hold"]["total_return"] != before["buy_and_hold"]["total_return"]
    # ... but the tuning scores and the choice are identical
    assert after["selection"] == before["selection"] and after["selected_settings"] == before["selected_settings"]


def test_forward_test_defaults_and_explicit_errors(db, world):  # noqa: F811
    with _client(db) as c:
        ft, err = _call(c, "forward_test", **IDENT, strategy="momentum@1", symbol="SPY")
        assert not err, ft
        assert ft["test_window"]["end"] == "2025-03-31" and ft["test_window"]["sessions"] == 252
        assert ft["holdout_used"]["warning"].startswith("this run used prices from the sealed holdout")
        assert db.holdout_accesses.count_documents({"tool": "forward_test"}) == 1
        short, err = _call(c, "forward_test", **IDENT, strategy="momentum@1", symbol="SPY", test_start="2023-07-03",
                           test_end="2023-08-29")                          # exactly the minimum: 41 sessions
        assert not err and short["test_window"]["sessions"] == 41, short
        msg, err = _call(c, "forward_test", **IDENT, strategy="momentum@1", symbol="SPY", test_start="2023-07-03",
                         test_end="2023-08-28")
        assert err and "has 40 sessions; at least 41 are needed" in msg
        for bad, needle in ((dict(strategy="nope@9"), "unknown strategy"),
                            (dict(test_start="2024-01-02", test_end="2024-01-31"), "at least 41 are needed"),
                            (dict(tune_years=0), "tune_years must be between 1 and 10"),
                            (dict(test_start="2022-01-03", test_end="2022-12-30", tune_years=5), "history starts"),
                            (dict(test_end="2030-01-02"), "test_end 2030-01-02 is after that"),
                            (dict(symbol="ZZZZ"), "not on the watch list"),
                            (dict(max_position_pct=2), "max_position_pct must be between")):
            msg, err = _call(c, "forward_test", **IDENT, **{"strategy": "momentum@1", "symbol": "SPY", **bad})
            assert err and needle in msg, (bad, msg)
