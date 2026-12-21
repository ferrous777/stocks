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


def test_sec_contact_through_mcp(db, monkeypatch):
    from stocks_service import mcp_research
    from .test_mcp import _client, _call, IDENT

    seen = []

    def observe(db, *, user_agent, **kwargs):
        seen.append(user_agent)
        if not user_agent:
            # Same validation as an uncached SEC request, before any network access.
            dow._http_json(dow.SEC_TICKERS_URL, user_agent)
        return {"rebalances": []}

    monkeypatch.setattr(mcp_research, "backtest_dow_quality_value", observe)
    tool = "backtest_dow_quality_value"
    args = dict(**IDENT, start="2025-12-01", end="2026-11-30")
    with _client(db) as client:
        settings = client.app.state.settings
        settings.sec_user_agent = ""
        error, failed = _call(client, tool, **args)
        assert failed and "sec_contact_email" in error
        _, failed = _call(client, tool, **args, sec_contact_email="research+stocks@example.org")
        assert not failed and seen[-1] == "Stocks MCP research+stocks@example.org"
        for invalid in ("missing-domain", "a@b.org\r\nOther: injected"):
            _, failed = _call(client, tool, **args, sec_contact_email=invalid)
            assert failed
        assert len(seen) == 2
        settings.sec_user_agent = "Configured Stocks operator@example.org"
        for supplied in ({}, {"sec_contact_email": "research+stocks@example.org"}):
            _, failed = _call(client, tool, **args, **supplied)
            assert not failed and seen[-1] == settings.sec_user_agent
    records = list(db.agent_decisions.find({"tool": tool}))
    assert len(records) == 4
    assert "research+stocks@example.org" not in str(records)


def test_nike_supplement_requires_the_same_eligible_filing():
    # Nike's quarter ended August 31, 2025. Its October 1 filing reports two common classes.
    accession = "0000320187-25-000097"
    period = "2025-08-31"
    filed = "2025-10-01"

    def instant(value):
        return {"units": {"USD": [dict(end=period, filed=filed, accn=accession, val=value)]}}

    # Exercise the balance-sheet and share inputs independently of the earnings calculation.
    gaap = {"Assets": instant(37334000000), "StockholdersEquity": instant(13468000000)}
    from unittest.mock import patch
    with patch.object(dow, "_net_income_ttm", return_value=(2895000000, DAY(filed))):
        facts = {"facts": {"us-gaap": gaap}}
        assert dow.factors_as_of("NKE", facts, 1, DAY("2025-09-30")) is None
        factors = dow.factors_as_of("NKE", facts, 1, DAY(filed))
        assert factors.market_cap == 288887752 + 1189313611
        assert factors.liabilities == 23866000000
        assert factors.filed_through == DAY(filed)
        assert accession.replace("-", "") in factors.supplemental_filing
        gaap["Assets"]["units"]["USD"][0]["accn"] = "different-filing"
        assert dow.factors_as_of("NKE", facts, 1, DAY(filed)) is None


def test_equity_and_share_class_treatment_in_recorded_filings():
    rows = dow._filing_supplements()
    walmart = rows["WMT", "0000104169-25-000137", "2025-07-31", "2025-08-29"]
    assert int(walmart["liabilities_usd"]) == 270837000000 - 96550000000 - 307000000
    visa = rows["V", "0001403161-26-000104", "2026-06-30", "2026-07-29"]
    assert int(visa["common_shares"]) == (1702 + 3 + 1 + 91 + 73) * 1000000


def test_visa_credits_only_the_share_source_used(monkeypatch):
    filed = "2026-07-29"
    period = "2026-06-30"
    accession = "0001403161-26-000104"

    def instant(value, end=period, unit="USD"):
        return {"units": {unit: [dict(end=end, filed=filed, accn=accession, val=value)]}}

    # Arithmetic fixture with Visa's recorded filing identity and Class A equivalents.
    gaap = {"Assets": instant(100), "Liabilities": instant(60), "StockholdersEquity": instant(40)}
    facts = {"facts": {"us-gaap": gaap}}
    monkeypatch.setattr(dow, "_net_income_ttm", lambda doc, day: (10, DAY(filed)))
    recorded = dow.factors_as_of("V", facts, 1, DAY(filed))
    assert recorded.market_cap == 1870000000
    assert accession.replace("-", "") in recorded.supplemental_filing
    gaap["CommonStockSharesOutstanding"] = instant(1900000000, "2026-07-16", "shares")
    newer = dow.factors_as_of("V", facts, 1, DAY(filed))
    assert newer.market_cap == 1900000000
    assert newer.supplemental_filing is None
