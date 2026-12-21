"""Point-in-time Dow quality/value portfolio research.

The score is a transparent approximation of the QuanterLab library description:
profitability and balance-sheet strength for quality, earnings yield and book-to-market
for value. SEC facts are eligible only on or after their filing date.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
from bisect import bisect_left, bisect_right
import time
import urllib.request
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .series import SymbolSeries

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
FACT_CACHE_TTL = dt.timedelta(hours=24)
HISTORICAL_START = dt.date(2023, 1, 1)
MEMBERSHIP_THROUGH = dt.date(2026, 12, 18)
HOLDINGS = 12

# Roster as at 2023-01-01. Dated changes below come from S&P Dow Jones Indices
# announcements: Amazon for Walgreens (2024-02-26); NVIDIA for Intel and
# Sherwin-Williams for Dow (2024-11-08); Alphabet for Verizon (2026-06-29).
_INITIAL = frozenset({
    "MMM", "AXP", "AMGN", "AAPL", "BA", "CAT", "CVX", "CSCO", "KO", "DIS",
    "GS", "HD", "HON", "IBM", "JNJ", "JPM", "MCD", "MRK", "MSFT", "NKE",
    "PG", "CRM", "TRV", "UNH", "V", "WMT", "WBA", "DOW", "INTC", "VZ",
})
_MEMBERSHIP_CHANGES = (
    (dt.date(2024, 2, 26), "AMZN", "WBA"),
    (dt.date(2024, 11, 8), "NVDA", "INTC"),
    (dt.date(2024, 11, 8), "SHW", "DOW"),
    (dt.date(2026, 6, 29), "GOOGL", "VZ"),
)
# WBA can leave the SEC's current ticker file after delisting; preserve its CIK.
_CIK_OVERRIDES = {"WBA": "0001618921"}


class DataUnavailable(RuntimeError):
    """Required point-in-time source data is missing or incomplete."""


@dataclass(frozen=True)
class Factors:
    symbol: str
    market_cap: float
    net_income: float
    equity: float
    assets: float
    liabilities: float
    filed_through: dt.date
    supplemental_filing: str | None = None


def members_on(day: dt.date) -> tuple[str, ...]:
    if day < HISTORICAL_START:
        raise DataUnavailable(f"Dow membership history is only sourced from {HISTORICAL_START} onward")
    if day > MEMBERSHIP_THROUGH:
        raise DataUnavailable(f"Dow membership history must be updated beyond {MEMBERSHIP_THROUGH}")
    members = set(_INITIAL)
    for effective, added, removed in _MEMBERSHIP_CHANGES:
        if effective <= day:
            members.remove(removed)
            members.add(added)
    if len(members) != 30:
        raise DataUnavailable(f"Dow membership source resolves to {len(members)} names on {day}, expected 30")
    return tuple(sorted(members))


def _http_json(url: str, user_agent: str, timeout: float = 30.0) -> dict:
    if not user_agent or "@" not in user_agent:
        raise DataUnavailable("Supply sec_contact_email to the MCP backtest or configure STOCKS_SEC_USER_AGENT with an app name and monitored email")
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())
    except Exception as exc:
        raise DataUnavailable(f"SEC data request failed for {url}: {exc}") from None


def _sec_documents(db, symbols: tuple[str, ...], user_agent: str, now: dt.datetime) -> dict[str, dict]:
    mapping_doc = db.sec_company_tickers.find_one({"_id": "current"})
    if not mapping_doc or now - mapping_doc["fetched_at"] > FACT_CACHE_TTL:
        raw = _http_json(SEC_TICKERS_URL, user_agent)
        mapping = {str(v["ticker"]).upper(): f"{int(v['cik_str']):010d}" for v in raw.values()
                   if v.get("ticker") and v.get("cik_str")}
        mapping.update(_CIK_OVERRIDES)
        db.sec_company_tickers.replace_one({"_id": "current"},
                                           {"_id": "current", "fetched_at": now, "mapping": mapping}, upsert=True)
    else:
        mapping = mapping_doc["mapping"]
    missing = [s for s in symbols if s not in mapping]
    if missing:
        raise DataUnavailable(f"SEC ticker-to-CIK mapping is missing Dow members: {missing}")

    result = {}
    for i, symbol in enumerate(symbols):
        cik = mapping[symbol]
        cached = db.sec_company_facts.find_one({"_id": cik})
        if cached and now - cached["fetched_at"] <= FACT_CACHE_TTL:
            result[symbol] = cached["facts"]
            continue
        if i:
            time.sleep(0.12)  # stay below the SEC's fair-access request rate
        document = _http_json(SEC_FACTS_URL.format(cik=cik), user_agent)
        # Full companyfacts responses for large issuers can exceed Mongo's document limit.
        keep = {"Assets", "Liabilities", "StockholdersEquity", "NetIncomeLoss", "ProfitLoss",
                "NetIncomeLossAttributableToParent", "EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding",
                "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"}
        facts = {"facts": {ns: {tag: data for tag, data in tags.items() if tag in keep}
                           for ns, tags in document["facts"].items() if ns in {"dei", "us-gaap"}}}
        db.sec_company_facts.replace_one({"_id": cik},
                                         {"_id": cik, "symbol": symbol, "fetched_at": now, "facts": facts},
                                         upsert=True)
        result[symbol] = facts
    return result


def _fact_rows(document: dict, tags: tuple[str, ...], units: tuple[str, ...], cutoff: dt.date,
               duration_days: tuple[int, int] | None = None, instant: bool = False) -> list[dict]:
    facts = document.get("facts", {})
    rows = []
    for namespace in ("us-gaap", "dei"):
        for tag in tags:
            item = (facts.get(namespace) or {}).get(tag)
            if not item:
                continue
            by_unit = item.get("units") or {}
            for unit in units:
                for row in by_unit.get(unit, []):
                    try:
                        filed, end = dt.date.fromisoformat(row["filed"]), dt.date.fromisoformat(row["end"])
                    except (KeyError, ValueError):
                        continue
                    if filed > cutoff or end > cutoff:
                        continue
                    if duration_days is not None:
                        start = row.get("start")
                        if not start:
                            continue
                        duration = (end - dt.date.fromisoformat(start)).days
                        if not duration_days[0] <= duration <= duration_days[1]:
                            continue
                    elif instant and row.get("start"):
                        continue
                    elif not instant and row.get("start"):
                        continue
                    rows.append({**row, "filed_date": filed, "end_date": end})
    # Prefer the latest information point, then the latest filing for that same period.
    unique = {}
    for row in rows:
        key = (row["end_date"], row.get("start"))
        if key not in unique or row["filed_date"] > unique[key]["filed_date"]:
            unique[key] = row
    return sorted(unique.values(), key=lambda r: (r["end_date"], r["filed_date"]))


def _latest_value(document: dict, tags: tuple[str, ...], units: tuple[str, ...], cutoff: dt.date,
                  *, duration_days: tuple[int, int] | None = None, instant: bool = True) -> tuple[float, dt.date] | None:
    rows = _fact_rows(document, tags, units, cutoff, duration_days=duration_days, instant=instant)
    if not rows or (cutoff - rows[-1]["end_date"]).days > 185:
        return None
    row = rows[-1]
    return float(row["val"]), row["filed_date"]


def _net_income_ttm(document: dict, cutoff: dt.date) -> tuple[float, dt.date] | None:
    tags = ("NetIncomeLoss", "ProfitLoss", "NetIncomeLossAttributableToParent")
    annual = _fact_rows(document, tags, ("USD",), cutoff, duration_days=(350, 380))
    if not annual:
        return None
    fy = annual[-1]
    if (cutoff - fy["end_date"]).days > 550:
        return None
    periods = _fact_rows(document, tags, ("USD",), cutoff, duration_days=(70, 300))
    current_start = (fy["end_date"] + dt.timedelta(days=1)).isoformat()
    current = next((row for row in reversed(periods) if row["start"] == current_start), None)
    if current is None:
        if (cutoff - fy["end_date"]).days > 185 or any(r["end_date"] > fy["end_date"] for r in periods):
            return None
        return float(fy["val"]), fy["filed_date"]
    prior = next((row for row in reversed(periods) if row["start"] == fy["start"]
                  and 355 <= (current["end_date"] - row["end_date"]).days <= 375), None)
    if prior is None or (cutoff - current["end_date"]).days > 185:
        return None
    return float(fy["val"]) + float(current["val"]) - float(prior["val"]), max(
        fy["filed_date"], prior["filed_date"], current["filed_date"])


@cache
def _filing_supplements() -> dict:
    path = Path(__file__).with_name("dow_filing_supplements.csv")
    with path.open(newline="", encoding="utf-8") as source:
        return {(r["symbol"], r["accession"], r["period_end"], r["filed"]): r for r in csv.DictReader(source)}


def factors_as_of(symbol: str, document: dict, price: float, cutoff: dt.date, splits=()) -> Factors | None:
    income = _net_income_ttm(document, cutoff)
    equity = _latest_value(document, ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
                           ("USD",), cutoff)
    asset_rows = _fact_rows(document, ("Assets",), ("USD",), cutoff, instant=True)
    if not asset_rows or (cutoff - asset_rows[-1]["end_date"]).days > 185:
        return None
    asset = asset_rows[-1]
    assets = float(asset["val"]), asset["filed_date"]
    supplement = _filing_supplements().get((symbol, asset.get("accn"), asset["end"], asset["filed"]))
    liabilities = _latest_value(document, ("Liabilities",), ("USD",), cutoff)
    share_rows = _fact_rows(document, ("EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"),
                            ("shares",), cutoff, instant=True)
    supplemental_filing = None
    if supplement and supplement["liabilities_usd"]:
        supplemental_filing = supplement["filing_url"]
        liabilities = float(supplement["liabilities_usd"]), asset["filed_date"]
    row = share_rows[-1] if share_rows else None
    if supplement and supplement["common_shares"]:
        share_date = dt.date.fromisoformat(supplement["shares_as_of"])
        if row is None or row["end_date"] <= share_date:
            supplemental_filing = supplement["filing_url"]
            row = {"val": int(supplement["common_shares"]), "end_date": share_date, "filed_date": asset["filed_date"]}
    if row is None or not 0 <= (cutoff - row["end_date"]).days <= 185:
        return None
    shares = (float(row["val"]) * math.prod(split.ratio for split in splits
              if row["end_date"] < split.ex_date <= cutoff), row["filed_date"])
    if not all((income, equity, assets, liabilities, shares)):
        return None
    share_count = shares[0]
    if price <= 0 or share_count <= 0 or assets[0] <= 0:
        return None
    return Factors(symbol, price * share_count, income[0], equity[0], assets[0], liabilities[0],
                   max(income[1], equity[1], assets[1], liabilities[1], shares[1]),
                   supplemental_filing)


def _percentiles(values: dict[str, float], *, higher_better: bool) -> dict[str, float]:
    ordered = sorted(values.values())
    ranks = {}
    for symbol, value in values.items():
        midpoint = (bisect_left(ordered, value) + bisect_right(ordered, value) - 1) / 2
        percentile = midpoint / (len(ordered) - 1) if len(ordered) > 1 else 0.5
        ranks[symbol] = percentile if higher_better else 1 - percentile
    return ranks


def rank(factors: list[Factors]) -> list[dict]:
    if len(factors) != 30:
        raise DataUnavailable(f"Need complete point-in-time factor data for 30 Dow names; got {len(factors)}")
    roe = {f.symbol: (f.net_income / f.equity if f.equity > 0 else -math.inf) for f in factors}
    debt_ratio = {f.symbol: f.liabilities / f.assets for f in factors}
    earnings_yield = {f.symbol: f.net_income / f.market_cap for f in factors}
    book_to_market = {f.symbol: f.equity / f.market_cap for f in factors}
    quality_profit = _percentiles(roe, higher_better=True)
    quality_finance = _percentiles(debt_ratio, higher_better=False)
    value_earnings = _percentiles(earnings_yield, higher_better=True)
    value_book = _percentiles(book_to_market, higher_better=True)
    out = []
    for f in factors:
        quality = (quality_profit[f.symbol] + quality_finance[f.symbol]) / 2
        value = (value_earnings[f.symbol] + value_book[f.symbol]) / 2
        out.append({"symbol": f.symbol, "market_cap": f.market_cap, "roe": roe[f.symbol] if f.equity > 0 else None,
                    "liabilities_to_assets": debt_ratio[f.symbol], "earnings_yield": earnings_yield[f.symbol],
                    "book_to_market": book_to_market[f.symbol], "supplemental_filing": f.supplemental_filing, "quality_score": quality,
                    "value_score": value, "score": (quality + value) / 2})
    return sorted(out, key=lambda x: (-x["score"], -x["market_cap"], x["symbol"]))


def rank_as_of(db, series: dict[str, SymbolSeries], cutoff: dt.date, *, user_agent: str,
               now: dt.datetime, membership_date: dt.date | None = None) -> list[dict]:
    symbols = members_on(membership_date or cutoff)
    docs = _sec_documents(db, symbols, user_agent, now)
    factors = []
    missing = []
    for symbol in symbols:
        s = series.get(symbol)
        if not s or not s.has_bar(cutoff):
            missing.append(f"{symbol}: missing price bar on {cutoff}")
            continue
        f = factors_as_of(symbol, docs[symbol], s.close_on_basis(cutoff, cutoff), cutoff, s.splits)
        if f is None:
            missing.append(f"{symbol}: missing/invalid filed fundamentals or shares as of {cutoff}")
        else:
            factors.append(f)
    if missing:
        raise DataUnavailable("Point-in-time Dow data is incomplete: " + "; ".join(missing))
    return rank(factors)


def _daily_total_return(series: SymbolSeries, previous: dt.date, current: dt.date) -> float:
    if not series.has_bar(previous):
        raise DataUnavailable(f"{series.symbol} has no price bar on {previous}")
    if not series.has_bar(current):
        raise DataUnavailable(f"{series.symbol} has no price bar on {current}")
    start = series.close_on_basis(previous, previous)
    end = series.close_on_basis(previous, current)
    if start is None or end is None or start <= 0:
        raise DataUnavailable(f"{series.symbol} has no valid price basis from {previous} to {current}")
    dividend = sum(amount for day, amount in series.dividends_on_basis(previous) if day == current)
    return (end + dividend) / start - 1


def backtest(db, *, start: dt.date, end: dt.date, initial: float, user_agent: str,
             now: dt.datetime) -> dict:
    """Run a quarterly, market-cap-weighted top-12 portfolio using only data filed by each rebalance."""
    from .. import sessions
    from . import baselines, stats
    from .protocol import BASE_COST

    if start >= end:
        raise DataUnavailable("start must be before end")
    if start < HISTORICAL_START:
        raise DataUnavailable(f"Dow quality/value backtests require start >= {HISTORICAL_START} for sourced membership")
    days = sessions.sessions_between(start, end)
    if len(days) < 2:
        raise DataUnavailable("backtest needs at least two trading sessions")
    required = set().union(*(set(members_on(d)) for d in days)) | {"SPY", "^IRX"}
    universe = {symbol: SymbolSeries.from_db(db, symbol) for symbol in sorted(required)}
    missing_symbols = [symbol for symbol, history in universe.items() if not history.sessions]
    if missing_symbols:
        raise DataUnavailable(f"price history is not loaded for required symbols: {missing_symbols}")

    quarter_starts = {1, 4, 7, 10}
    rebalance_indices = [0]
    for i, day in enumerate(days[1:], start=1):
        if day.month in quarter_starts and days[i - 1].month != day.month:
            rebalance_indices.append(i)
    target_by_index: dict[int, dict[str, float]] = {}
    schedules = []
    for index in rebalance_indices:
        day = days[index]
        prior = sessions.session_after_n(day, -1)
        if prior is None:
            raise DataUnavailable(f"no prior SPY close is available for the {day} rebalance")
        ranked = rank_as_of(db, universe, prior, user_agent=user_agent, now=now, membership_date=day)
        chosen = ranked[:HOLDINGS]
        for item in chosen:
            if not universe[item["symbol"]].has_bar(day):
                raise DataUnavailable(f"missing execution close for {item['symbol']} on {day}")
        total_cap = sum(item["market_cap"] for item in chosen)
        weights = {item["symbol"]: item["market_cap"] / total_cap for item in chosen}
        target_by_index[index] = weights
        schedules.append({"effective_date": day.isoformat(), "information_cutoff": prior.isoformat(),
                          "holdings": [{**item, "weight": weights[item["symbol"]]} for item in chosen]})

    equity = [float(initial)]
    current_weights = target_by_index[0]
    turnover_total = 1.0
    transaction_cost = (BASE_COST.half_spread_bps + BASE_COST.slippage_bps) / 10_000
    for i in range(1, len(days)):
        previous, day = days[i - 1], days[i]
        growth = {symbol: 1 + _daily_total_return(universe[symbol], previous, day)
                  for symbol in current_weights}
        gross = sum(weight * growth[symbol] for symbol, weight in current_weights.items())
        equity.append(equity[-1] * gross)
        if i == 1:
            # Include initial entry costs in the first period without changing the return denominator.
            equity[-1] *= 1 - transaction_cost
        current_weights = {symbol: weight * growth[symbol] / gross
                           for symbol, weight in current_weights.items()}
        if i in target_by_index:
            target = target_by_index[i]
            symbols = set(current_weights) | set(target)
            turnover = sum(abs(target.get(s, 0.0) - current_weights.get(s, 0.0)) for s in symbols)
            equity[-1] *= 1 - turnover * transaction_cost
            turnover_total += turnover
            current_weights = target
        # Otherwise the holdings drifted by their daily returns above.

    cash_daily = baselines.cash_daily_returns(universe["^IRX"], days)
    benchmark = [float(initial)]
    for previous, day in zip(days, days[1:]):
        benchmark.append(benchmark[-1] * (1 + _daily_total_return(universe["SPY"], previous, day)))
    benchmark = [benchmark[0], *(value * (1 - transaction_cost) for value in benchmark[1:])]
    return {"strategy": "dow30_quality_value@1", "window": [days[0].isoformat(), days[-1].isoformat()],
            "initial": initial, "final_equity": equity[-1], "metrics": stats.summarize(equity, cash_daily),
            "spy_buy_and_hold": stats.summarize(benchmark, cash_daily), "turnover": turnover_total,
            "rebalances": schedules, "cost_assumption": {"half_spread_bps": BASE_COST.half_spread_bps,
                                                               "slippage_bps": BASE_COST.slippage_bps},
            "method": "Equal-weight percentile composite of ROE, lower liabilities/assets, earnings yield and book-to-market; "
                      "top 12 are market-cap weighted and rebalanced quarterly. This is a transparent approximation, "
                      "not a claim of QuanterLab's undisclosed exact factor weights.",
            "data_policy": "SEC XBRL facts are used only when filed on or before the information cutoff; membership is dated. Dividends are reinvested for both portfolios.",
            "sources": [SEC_TICKERS_URL, "https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json",
                        "https://www.spglobal.com/spdji/en/indices/equity/dow-jones-industrial-average/",
                        "https://press.spglobal.com/2024-02-20-Amazon-com-Set-to-Join-Dow-Jones-Industrial-Average-Uber-to-Join-Dow-Jones-Transportation-Average",
                        "https://press.spglobal.com/2024-11-01-NVIDIA-and-Sherwin-Williams-Set-to-Join-Dow-Jones-Industrial-Average-Vistra-to-Join-Dow-Jones-Utility-Average",
                        "https://press.spglobal.com/2026-06-23-Alphabet-Set-to-Join-and-Honeywell-International-to-Remain-in-Dow-Jones-Industrial-Average"]}
