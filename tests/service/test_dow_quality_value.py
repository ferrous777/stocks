import datetime as dt

import pytest

from stocks_service.research import dow_quality_value as dow

DAY = dt.date.fromisoformat


def test_dated_dow_membership():
    before = set(dow.members_on(DAY("2024-11-07")))
    after = set(dow.members_on(DAY("2024-11-08")))
    assert len(before) == len(after) == 30
    assert before - after == {"INTC", "DOW"}
    assert after - before == {"NVDA", "SHW"}
    with pytest.raises(dow.DataUnavailable):
        dow.members_on(dow.MEMBERSHIP_THROUGH + dt.timedelta(days=1))


def test_equal_factor_values_share_the_same_percentile():
    values = {"low": 1, "high": 2, "tied": 2}
    assert dow._percentiles(values, higher_better=True) == {"low": 0, "high": .75, "tied": .75}


def test_trailing_earnings_use_comparable_fiscal_periods_and_exclude_later_filings():
    # Arithmetic fixture. The later amendment cannot change an earlier decision.
    def income(start, end, filed, value):
        return dict(start=start, end=end, filed=filed, val=value)
    rows = [income("2022-01-01", "2022-12-31", "2023-02-01", 100),
            income("2022-01-01", "2022-06-30", "2022-08-01", 40),
            income("2023-01-01", "2023-06-30", "2023-08-01", 60),
            income("2023-04-01", "2023-06-30", "2023-08-01", 30),
            income("2023-01-01", "2023-06-30", "2023-10-01", 65)]
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": rows}}}}}
    assert dow._net_income_ttm(facts, DAY("2023-09-30")) == (120, DAY("2023-08-01"))
    assert dow._net_income_ttm(facts, DAY("2023-10-02")) == (125, DAY("2023-10-01"))


def test_share_basis_and_deficit_equity():
    from stocks_service.price_basis import Split

    def instant(value, unit="USD"):
        return {"units": {unit: [dict(end="2023-12-31", filed="2024-02-01", val=value)]}}
    earnings = dict(start="2023-01-01", end="2023-12-31", filed="2024-02-01", val=-20)
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [earnings]}},
                                   "Assets": instant(500), "StockholdersEquity": instant(-50),
                                   "Liabilities": instant(550)},
                       "dei": {"EntityCommonStockSharesOutstanding": instant(100, "shares")}}}
    split = Split(DAY("2024-02-05"), 3)
    before = dow.factors_as_of("sample", facts, 90, DAY("2024-02-02"), [split])
    after = dow.factors_as_of("sample", facts, 30, DAY("2024-02-05"), [split])
    assert before.market_cap == after.market_cap == 9000
    assert after.equity == -50
    others = [dow.Factors(str(i), 9000, 100, 500, 1000, 500, before.filed_through) for i in range(29)]
    ranked = dow.rank([after, *others])
    assert ranked[-1]["symbol"] == "sample" and ranked[-1]["roe"] is None


def test_dow_portfolio_through_mcp(db, monkeypatch):
    from .test_mcp import _client, _call, IDENT
    from .test_research import _series

    # Isolate the portfolio engine from the provider, using recorded SPY and Treasury history.
    series = {s: _series(s) for s in ("SPY", "^IRX")}
    monkeypatch.setattr(dow.SymbolSeries, "from_db", lambda db, s: series[s])
    monkeypatch.setattr(dow, "members_on", lambda d: ("SPY",))
    monkeypatch.setattr(dow, "rank_as_of", lambda *a, **kw: [{"symbol": "SPY", "market_cap": 1}])
    with _client(db) as client:
        result, err = _call(client, "backtest_dow_quality_value", **IDENT, start="2024-03-28", end="2024-04-05")
        assert not err, result
        assert result["window"] == ["2024-03-28", "2024-04-05"]
        assert [r["effective_date"] for r in result["rebalances"]] == ["2024-03-28", "2024-04-01"]
        assert result["metrics"]["total_return"] == pytest.approx(result["spy_buy_and_hold"]["total_return"])
        observed = series["SPY"].has_bar
        monkeypatch.setattr(series["SPY"], "has_bar", lambda day: day != DAY("2024-04-01") and observed(day))
        error, failed = _call(client, "backtest_dow_quality_value", **IDENT, start="2024-03-28", end="2024-04-05")
        assert failed and "missing execution close" in error
    assert db.agent_decisions.count_documents({"tool": "backtest_dow_quality_value"}) == 2
    assert db.orders.count_documents({}) == 0
