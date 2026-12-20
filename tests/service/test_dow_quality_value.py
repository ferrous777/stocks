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
