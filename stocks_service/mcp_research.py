"""Research tools for MCP agents: the service's own algorithms, backtester, simulator and estimators, callable
on demand. Everything reads stored market data point-in-time and reuses the production code paths (the same
strategies, execution simulator, cost model and statistics the validation uses), so an agent's experiments are
comparable with the site's own results.

Backtests and trade simulations may read the sealed holdout window (``research.protocol.holdout_window``): the
owner wants warnings, not blocks. Such a run carries ``holdout_used`` (a warning), is recorded in
``holdout_accesses``, and ``research_report`` discloses every access, because the validation's final test
assumes nobody tuned against that window.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math

import numpy as np
from pymongo.database import Database

from . import sessions
from .mcp_ops import OpError, _last_bar, jsonable, normalize_symbol

MAX_BACKTEST_YEARS = 12
MAX_BACKTEST_SYMBOLS = 100


def _finite(x):
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


def _watched(db: Database, symbol: str) -> str:
    sym = normalize_symbol(symbol)
    doc = db.symbols.find_one({"_id": sym})
    if doc is None or not doc.get("enabled", True):
        raise OpError(f"{sym} is not on the watch list; add it with add_to_watchlist (loads its history) first")
    if _last_bar(db, sym) is None:
        raise OpError(f"{sym} has no price history loaded yet; retry shortly")
    return sym


def _positive(*prices) -> None:
    if not all(isinstance(p, (int, float)) and math.isfinite(p) and p > 0 for p in prices):
        raise OpError(f"entry_limit, stop and target must be positive prices (got {', '.join(map(str, prices))})")


def _date(x: str | None, name: str) -> dt.date | None:
    if x is None:
        return None
    try:
        return dt.date.fromisoformat(x)
    except ValueError:
        raise OpError(f"{name} must be a date YYYY-MM-DD, got {x!r}") from None


def _holdout_check(db: Database, first: dt.date, last_read: dt.date, tool: str, agent: dict | None) -> dict | None:
    """If the run's bar reads [first, last_read] touch the sealed holdout, record the access and return the
    warning for the result. The run always proceeds."""
    from .research.protocol import holdout_window
    hw = holdout_window(db)
    if not (hw and first <= hw[1] and last_read >= hw[0]):
        return None
    db.holdout_accesses.insert_one({"at": dt.datetime.now(dt.timezone.utc), "tool": tool, "agent": agent or {},
                                    "window": [hw[0].isoformat(), hw[1].isoformat()],
                                    "reads": [first.isoformat(), last_read.isoformat()]})
    return {"window": [hw[0], hw[1]],
            "warning": "this run used prices from the sealed holdout reserved for the strategies' final validation; "
                       "the access is recorded and disclosed in the validation report"}


# --- algorithms ---------------------------------------------------------------------------------------

def list_strategies(db: Database) -> dict:
    """Every registered algorithm with its parameters, lifecycle status and latest validation result."""
    from .research.protocol import latest_report
    from .strategies import all_specs
    rep = latest_report(db) or {}
    results = rep.get("results") or {}
    out = []
    for s in all_specs():
        v = db.strategy_versions.find_one({"_id": s.key}) or {}
        r = results.get(s.key) or {}
        out.append({"key": s.key, "name": s.name, "description": s.description, "params": s.params,
                    "min_bars": s.min_bars, "status": v.get("status", "research"),
                    "validation": _finite({"eligible": (r.get("gate") or {}).get("eligible"),
                                           "checks": (r.get("gate") or {}).get("checks"),
                                           "metrics": r.get("metrics"), "trades": r.get("trades"),
                                           "win_rate": r.get("win_rate"),
                                           "vs_cash": (r.get("comparisons") or {}).get("cash")}) if r else None})
    return {"strategies": out, "report_created_at": rep.get("created_at"),
            "note": "status: research (never validated), candidate, active, paused or retired. 'validation' is the "
                    "latest development-window result; run_strategy, backtest and get_research_report go deeper."}


def run_strategy(db: Database, symbol: str, strategy: str | None, asof: str | None) -> dict:
    """One or every algorithm's decision for ``symbol`` at the close of ``asof`` (default: the latest
    session), computed point-in-time exactly as the live builder does."""
    from .strategies import all_specs, decide, get_spec
    from .strategies.base import UnknownStrategy
    from .strategies.runner import load_view
    sym = _watched(db, symbol)
    last = _last_bar(db, sym)["session"].date()
    d = _date(asof, "asof") or last
    if d > last:
        raise OpError(f"{sym} has bars through {last}; asof {d} is in the future")
    try:
        specs = [get_spec(strategy)] if strategy else all_specs()
    except UnknownStrategy as e:
        raise OpError(str(e)) from None
    view = load_view(db, sym, d)
    if not len(view):
        raise OpError(f"{sym} has no bars on or before {d}")
    out = []
    for s in specs:
        if len(view) < s.min_bars:
            out.append({"strategy": s.key, "direction": "hold", "strength": 0.0,
                        "reasons": [f"needs {s.min_bars} bars, has {len(view)}"]})
            continue
        dec = decide(view, s)
        out.append({"strategy": s.key, "direction": dec.direction, "strength": dec.strength, "reasons": list(dec.reasons)})
    return {"symbol": sym, "asof": view.last_session, "close": float(view.c[-1]), "basis": f"split-adjusted as of {d}",
            "decisions": out}


# --- backtesting -----------------------------------------------------------------------------------------

def backtest(db: Database, strategy: str, *, symbols: list[str] | None, start: str, end: str,
             initial: float = 100_000.0, max_positions: int = 10, risk_per_trade: float = 0.01,
             max_position_pct: float = 0.10, min_strength: float = 0.0, allow_short: bool = True,
             entry_atr: float = 0.0, stop_atr: float = 2.0, target_atr: float = 4.0, agent: dict | None = None) -> dict:
    """Run one algorithm through the production backtester (next-session limit entries, ATR stop/target,
    126-session time exit, costs, borrow, dividends, T-bill cash) and evaluate it like the validation does,
    including comparisons with cash, SPY, QQQ(M) and an equal-weight universe."""
    from .outlook.build import latest_cost_profile
    from .research.backtest import DataCoverageError, PolicyParams, run_backtest
    from .research.protocol import _evaluate, load_universe
    from .sim.execution import DEFAULT_POLICY
    from .strategies import get_spec
    from .strategies.base import UnknownStrategy
    try:
        get_spec(strategy)
    except UnknownStrategy as e:
        raise OpError(str(e)) from None
    s, e = _date(start, "start"), _date(end, "end")
    if s >= e:
        raise OpError("start must be before end")
    if (e - s).days > MAX_BACKTEST_YEARS * 366:
        raise OpError(f"at most {MAX_BACKTEST_YEARS} years per backtest (split longer studies into windows)")
    for name, val, lo, hi in (("initial", initial, 1_000, 1e9), ("max_positions", max_positions, 1, 50),
                              ("risk_per_trade", risk_per_trade, 0.0001, 0.1), ("max_position_pct", max_position_pct, 0.01, 1),
                              ("min_strength", min_strength, 0, 1), ("entry_atr", entry_atr, -3, 3),
                              ("stop_atr", stop_atr, 0.1, 20), ("target_atr", target_atr, 0.1, 50)):
        if not lo <= val <= hi:
            raise OpError(f"{name} must be between {lo} and {hi}")
    days = sessions.sessions_between(s, e)
    if not days:
        raise OpError(f"no trading sessions between {s} and {e}")
    from .strategies.runner import LOOKBACK_BARS
    reads_until = sessions.session_after_n(days[-1], DEFAULT_POLICY.timeout_sessions + 3) or e
    # decisions on the first day look back LOOKBACK_BARS sessions: those prices are read too
    warm = sessions.sessions_between(days[0] - dt.timedelta(days=int(LOOKBACK_BARS * 1.6)), days[0])
    first_read = warm[-(LOOKBACK_BARS + 1)] if len(warm) > LOOKBACK_BARS else warm[0]
    holdout_used = _holdout_check(db, first_read, reads_until, "backtest", agent)
    uni, tradable = load_universe(db)
    if symbols:
        want = [normalize_symbol(x) for x in symbols]
        missing = [x for x in want if x not in tradable]
        if missing:
            raise OpError(f"not tradable in the universe (not watched, no history, or not an equity/ETF): {missing}")
        tradable = want
    if len(tradable) > MAX_BACKTEST_SYMBOLS:     # applies to the default (whole universe) too
        raise OpError(f"at most {MAX_BACKTEST_SYMBOLS} symbols per backtest ({len(tradable)} selected); pass symbols "
                      "to choose them, or split the universe across runs")
    cost = latest_cost_profile(db, "market")
    if cost is None:
        raise OpError("no 'market' cost profile exists; create one first (see list_cost_profiles)")
    params = PolicyParams(max_positions=max_positions, risk_per_trade=risk_per_trade, max_position_pct=max_position_pct,
                          min_strength=min_strength, allow_short=allow_short,
                          levels=(("atr_period", 14), ("entry_atr", entry_atr), ("stop_atr", stop_atr),
                                  ("target_atr", target_atr)))
    try:
        r = run_backtest(uni, tradable, uni["^IRX"], strategy, days[0], days[-1], cost, params=params, initial=initial)
        ev = _evaluate(r, uni, tradable, None)
    except (DataCoverageError, ValueError) as err:
        raise OpError(f"backtest could not run: {err}") from None
    trades = sorted(r.trades, key=lambda t: t.decided)
    return _finite(jsonable({
        "strategy": strategy, "symbols": tradable, "start": r.start, "end": r.end, "initial": initial,
        "cost_profile": cost.key, "execution_policy": r.execution_policy, "params": dataclasses.asdict(params),
        "final_equity": r.equity[-1] if r.equity else initial, "evaluation": ev,
        "trades_sample": [dataclasses.asdict(t) for t in (trades[:10] + trades[-10:] if len(trades) > 20 else trades)],
        "equity_monthly": [{"date": d, "equity": q} for i, (d, q) in enumerate(zip(r.dates, r.equity))
                           if i == len(r.dates) - 1 or r.dates[i + 1].month != d.month],   # month-end points
        "holdout_used": holdout_used,
        "note": "An in-sample result is not evidence of future returns; compare against the baselines in "
                "evaluation.comparisons.",
    }))


FORWARD_DEFAULT_TEST_SESSIONS = 252
FORWARD_MAX_TUNE_YEARS = 10


def _rounded(x, places: int = 4):
    if isinstance(x, float):
        return round(x, places)
    if isinstance(x, dict):
        return {k: _rounded(v, places) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_rounded(v, places) for v in x]
    return x


def forward_test(db: Database, strategy: str, *, symbol: str, test_start: str | None = None,
                 test_end: str | None = None, tune_years: int = 3, initial: float = 100_000.0,
                 risk_per_trade: float = 0.1, max_position_pct: float = 1.0, allow_short: bool = True,
                 agent: dict | None = None) -> dict:
    """Tune one algorithm's ATR stop/target on the years before a test window, then backtest the chosen
    settings on the test window only and compare them with buying and holding the same ticker over the same
    sessions (``research.forward``). Reads stored bars only; places no order."""
    from .outlook.build import latest_cost_profile
    from .research import forward
    from .research.backtest import DataCoverageError, PolicyParams, run_backtest
    from .research.protocol import load_universe
    from .sim.execution import DEFAULT_POLICY
    from .strategies import get_spec
    from .strategies.base import UnknownStrategy
    from .strategies.runner import LOOKBACK_BARS
    try:
        get_spec(strategy)
    except UnknownStrategy as e:
        raise OpError(str(e)) from None
    sym = _watched(db, symbol)
    if not 1 <= tune_years <= FORWARD_MAX_TUNE_YEARS:
        raise OpError(f"tune_years must be between 1 and {FORWARD_MAX_TUNE_YEARS}")
    for name, val, lo, hi in (("initial", initial, 1_000, 1e9), ("risk_per_trade", risk_per_trade, 0.0001, 0.1),
                              ("max_position_pct", max_position_pct, 0.01, 1)):
        if not lo <= val <= hi:
            raise OpError(f"{name} must be between {lo} and {hi}")
    last = _last_bar(db, sym)["session"].date()
    te = _date(test_end, "test_end") or last
    if te > last:
        raise OpError(f"{sym} has bars through {last}; test_end {te} is after that")
    ts = _date(test_start, "test_start")
    if ts is None:
        recent = sessions.sessions_between(te - dt.timedelta(days=FORWARD_DEFAULT_TEST_SESSIONS * 2), te)
        ts = recent[-FORWARD_DEFAULT_TEST_SESSIONS]
    if ts >= te:
        raise OpError("test_start must be before test_end")
    if (te - ts).days > MAX_BACKTEST_YEARS * 366:
        raise OpError(f"at most {MAX_BACKTEST_YEARS} years per test window")
    try:
        w = forward.windows(ts, te, tune_years)
    except ValueError as err:
        raise OpError(str(err)) from None
    uni, tradable = load_universe(db)
    if sym not in tradable:
        raise OpError(f"{sym} is not tradable in the universe (not an equity/ETF, or not tradable)")
    first_bar = uni[sym].sessions[0]
    if first_bar > w.tuning[0]:
        raise OpError(f"{sym}'s stored history starts {first_bar}; the {tune_years}-year tuning window needs bars "
                      f"from {w.tuning[0]} (use a later test_start or fewer tune_years)")
    cost = latest_cost_profile(db, "market")
    if cost is None:
        raise OpError("no 'market' cost profile exists; create one first (see list_cost_profiles)")
    warm = sessions.sessions_between(w.tuning[0] - dt.timedelta(days=int(LOOKBACK_BARS * 1.6)), w.tuning[0])
    first_read = warm[-(LOOKBACK_BARS + 1)] if len(warm) > LOOKBACK_BARS else warm[0]
    reads_until = sessions.session_after_n(w.test[1], DEFAULT_POLICY.timeout_sessions + 3) or w.test[1]
    holdout_used = _holdout_check(db, first_read, reads_until, "forward_test", agent)
    base = PolicyParams(max_positions=1, risk_per_trade=risk_per_trade, max_position_pct=max_position_pct,
                        allow_short=allow_short)
    try:
        sel = forward.select(uni, sym, strategy, w.tuning, cost, base, initial)
        chosen = forward._levels(base, sel["chosen"]["stop_atr"], sel["chosen"]["target_atr"])
        r = run_backtest(uni, [sym], uni["^IRX"], strategy, w.test[0], w.test[1], cost, params=chosen, initial=initial)
        ev = forward.evaluate_forward(uni, sym, r)
    except (DataCoverageError, ValueError) as err:
        raise OpError(f"forward test could not run: {err}") from None
    return _rounded(_finite(jsonable({
        "method": forward.METHOD, "strategy": strategy, "symbol": sym,
        "test_window": {"start": r.start, "end": r.end, "sessions": len(r.dates)},
        "tuning_window": {"start": w.tuning[0], "end": w.tuning[1],
                          "sessions": len(sessions.sessions_between(*w.tuning)),
                          "ends_before_test": w.tuning[1] < r.start},
        "selected_settings": {**sel["chosen"], "chosen_is_default": sel["chosen_is_default"]},
        "selection": sel,
        "params": dataclasses.asdict(chosen), "cost_profile": cost.key, "execution_policy": r.execution_policy,
        "initial": initial, "benchmark": ev["benchmark"]["name"],
        "result": ev["strategy"], "buy_and_hold": ev["benchmark"], "excess_vs_buy_and_hold": ev["excess_vs_benchmark"],
        "trades": len(r.trades),
        "holdout_used": holdout_used,
        "note": "Settings were chosen on the tuning window only and judged on the test window that follows it. One "
                "forward window is a single sample: read the excess interval, not just its mean. Nothing was traded.",
    })))


def backtest_dow_quality_value(db: Database, *, start: str, end: str, initial: float = 100_000.0,
                              agent: dict | None = None) -> dict:
    """Research-only quarterly Dow quality/value portfolio, evaluated against SPY on the same dates."""
    from .research.dow_quality_value import DataUnavailable, backtest as run_dow_backtest
    from .settings import get_settings

    first, last = _date(start, "start"), _date(end, "end")
    if first is None or last is None:
        raise OpError("start and end are required dates in YYYY-MM-DD format")
    if not isinstance(initial, (int, float)) or not math.isfinite(initial) or initial < 1_000 or initial > 1e9:
        raise OpError("initial must be between 1,000 and 1,000,000,000")
    from .research.dow_quality_value import HISTORICAL_START, MEMBERSHIP_THROUGH
    if not HISTORICAL_START <= first < last <= MEMBERSHIP_THROUGH:
        raise OpError(f"require {HISTORICAL_START} <= start < end <= {MEMBERSHIP_THROUGH} for dated Dow coverage")
    days = sessions.sessions_between(first, last)
    if len(days) < 2:
        raise OpError("backtest needs at least two trading sessions")
    prior = sessions.session_after_n(days[0], -1)
    holdout_used = _holdout_check(db, prior, days[-1], "backtest_dow_quality_value", agent)
    try:
        result = run_dow_backtest(db, start=first, end=last, initial=float(initial),
                                  user_agent=get_settings().sec_user_agent,
                                  now=dt.datetime.now(dt.timezone.utc))
    except (DataUnavailable, ValueError) as exc:
        raise OpError(str(exc)) from None
    result["holdout_used"] = holdout_used
    result["note"] = ("This is a research approximation based on an equal-weight factor composite, not a forecast or a trade recommendation. "
                      "SEC facts are cutoff by filing date, and incomplete source data stops the run.")
    return _finite(jsonable(result))


def simulate_trade(db: Database, symbol: str, side: str, entry_limit: float, stop: float, target: float,
                   decided: str, timeout_sessions: int = 126, agent: dict | None = None) -> dict:
    """Replay one plan on real prices: a DAY limit entry on the session after ``decided``, then the stop,
    target or time exit, with the market cost profile, dividends and borrow."""
    from .outlook.build import latest_cost_profile
    from .research.series import SymbolSeries
    from .sim import DataGapError, ExecutionPolicy, TradePlan, net_trade, simulate_trade as sim
    sym = _watched(db, symbol)
    d = _date(decided, "decided")
    if side not in ("long", "short"):
        raise OpError("side must be long or short")
    if not 1 <= timeout_sessions <= 252:
        raise OpError("timeout_sessions must be 1..252")
    _positive(entry_limit, stop, target)
    try:
        plan = TradePlan(side, d, float(entry_limit), float(stop), float(target))
    except ValueError as err:
        raise OpError(str(err)) from None
    series = SymbolSeries.from_db(db, sym)
    if not series.has_bar(d):
        raise OpError(f"{sym} has no bar on {d}; decided must be a session with data")
    holdout_used = _holdout_check(db, d, sessions.session_after_n(d, timeout_sessions + 2) or d, "simulate_trade", agent)
    cost = latest_cost_profile(db, "market")
    if side == "short" and cost.borrow_rate_annual is None:
        raise OpError(f"cost profile {cost.key} has no borrow rate, so shorts cannot be simulated")
    policy = ExecutionPolicy(timeout_sessions=timeout_sessions)
    bars = series.bars_after(d, timeout_sessions + 3)
    try:
        oc = sim(plan, bars, sessions.next_session(d), policy)
    except DataGapError as err:
        raise OpError(f"price data gap: {err}") from None
    out = {"symbol": sym, "side": side, "decided": d, "plan": {"entry_limit": entry_limit, "stop": stop, "target": target},
           "basis": f"prices on the {d} split-adjusted basis", "cost_profile": cost.key,
           "execution_policy": policy.key, "outcome": dataclasses.asdict(oc), "holdout_used": holdout_used}
    if oc.fill_session is not None and oc.exit_session is not None:
        nt = net_trade(oc, side, 100, cost, series.dividends_on_basis(d))
        out["returns"] = {"net_return": nt.net_return, "gross_return": nt.gross_return,
                          "note": "per position, 100-share reference lot, after costs, dividends and borrow"}
    elif oc.fill_session is not None:
        out["returns"] = {"note": "still open: the data on file ends before the exit"}
    return _finite(jsonable(out))


def estimate_odds(db: Database, symbol: str, side: str, entry_limit: float, stop: float, target: float) -> dict:
    """Time-to-target and target/stop-first odds for custom levels at the latest close (the same
    resampling ensemble the symbol page uses; not calibrated)."""
    from . import estimation
    from .strategies.runner import load_view
    from .sim import TradePlan
    sym = _watched(db, symbol)
    view = load_view(db, sym, _last_bar(db, sym)["session"].date())
    _positive(entry_limit, stop, target)
    try:
        TradePlan(side, view.last_session, float(entry_limit), float(stop), float(target))
    except ValueError as err:
        raise OpError(str(err)) from None
    est = estimation.ensemble_estimate(view, float(entry_limit), float(target), float(stop), side)
    return _finite(jsonable({"symbol": sym, "asof": view.last_session, "close": float(view.c[-1]), "side": side,
                             "levels": {"entry_limit": entry_limit, "stop": stop, "target": target}, "estimate": est,
                             "note": "resampled from this symbol's own past returns, no drift assumed; uncalibrated"}))


# --- data ---------------------------------------------------------------------------------------------------

def price_history(db: Database, symbol: str, start: str | None, end: str | None, limit: int = 300) -> dict:
    """Daily OHLCV bars, split-adjusted on the latest basis (missing values stay null)."""
    from .strategies.runner import load_view
    sym = _watched(db, symbol)
    last = _last_bar(db, sym)["session"].date()
    view = load_view(db, sym, last, lookback=0)
    s, e = _date(start, "start"), _date(end, "end") or last
    limit = max(1, min(int(limit), 5000))
    idx = [i for i, d in enumerate(view.sessions) if (s is None or d >= s) and d <= e]
    idx = idx[-limit:] if s is None else idx[:limit]
    f = lambda x: None if x != x else float(x)          # noqa: E731
    return {"symbol": sym, "basis": f"split-adjusted as of {last}", "count": len(idx),
            "bars": [{"session": view.sessions[i].isoformat(), "open": f(view.o[i]), "high": f(view.h[i]),
                      "low": f(view.l[i]), "close": f(view.c[i]), "volume": f(view.v[i])} for i in idx]}


def indicators(db: Database, symbol: str, asof: str | None) -> dict:
    """Common indicator values at the close of ``asof`` (default latest), point-in-time."""
    from .scoring import _adx, context_features
    from .strategies.indicators import atr, ema_series, rsi_sma, sma
    from .strategies.runner import load_view
    sym = _watched(db, symbol)
    last = _last_bar(db, sym)["session"].date()
    d = _date(asof, "asof") or last
    if d > last:
        raise OpError(f"{sym} has bars through {last}; asof {d} is in the future")
    view = load_view(db, sym, d, lookback=600)
    if not len(view):
        raise OpError(f"{sym} has no bars on or before {d}")
    c, h, l = (np.asarray(x, float) for x in (view.c, view.h, view.l))
    out: dict = {"symbol": sym, "asof": view.last_session, "close": float(c[-1]), "basis": f"split-adjusted as of {d}"}

    def safe(name, fn):
        try:
            out[name] = fn()
        except (ValueError, IndexError) as err:
            out[name] = None
            out.setdefault("unavailable", {})[name] = str(err)
    for n in (20, 50, 100, 200):
        safe(f"sma_{n}", lambda n=n: sma(c, n))
    for n in (12, 26, 50):
        safe(f"ema_{n}", lambda n=n: float(ema_series(c, n)[-1]))
    safe("rsi_14", lambda: rsi_sma(c, 14))
    safe("atr_14", lambda: atr(h, l, c, 14))
    safe("adx_14", lambda: _adx(h, l, c))

    def macd():
        m = ema_series(c, 12)[-len(ema_series(c, 26)):] - ema_series(c, 26)
        sig = ema_series(m, 9)
        return {"macd": float(m[-1]), "signal": float(sig[-1]), "histogram": float(m[-1] - sig[-1])}
    safe("macd_12_26_9", macd)

    def boll():
        if len(c) < 20:
            raise ValueError("needs 20 closes")
        mid, sd = float(np.mean(c[-20:])), float(np.std(c[-20:], ddof=0))
        return {"middle": mid, "upper": mid + 2 * sd, "lower": mid - 2 * sd,
                "percent_b": (float(c[-1]) - (mid - 2 * sd)) / (4 * sd) if sd > 0 else None}
    safe("bollinger_20_2", boll)
    w = c[-252:]
    out["high_52w"], out["low_52w"] = float(np.nanmax(h[-252:])), float(np.nanmin(l[-252:]))
    out["pct_rank_252"] = float(np.mean(w <= w[-1]))
    for n in (5, 21, 63, 126, 252):
        out[f"return_{n}"] = float(c[-1] / c[-1 - n] - 1) if len(c) > n else None
    out["context"] = context_features(view)
    return _finite(out)


def research_report(db: Database) -> dict:
    """The latest strategy validation report and the sealed-holdout status."""
    from .research.protocol import holdout_window, latest_report
    rep = latest_report(db)
    hw = holdout_window(db)
    h = db.holdouts.find_one({"_id": "primary"}, {"_id": 0}) or {}
    return _finite(jsonable({"report": rep or {"unavailable": "no research report yet"},
                             "holdout": {"window": list(hw) if hw else None, "revealed": bool(h.get("revealed_at")),
                                         "protocol_frozen": bool(h.get("protocol_hash")),
                                         # agent runs that used the holdout (disclosed: they weaken its final test)
                                         "agent_accesses": db.holdout_accesses.count_documents({}),
                                         "last_access": db.holdout_accesses.find_one(sort=[("at", -1)], projection={"_id": 0})}}))


def correlations(db: Database, symbol: str, n: int = 10) -> dict:
    from .cross_asset import similar
    sym = _watched(db, symbol)
    out = similar(db, sym, max(1, min(int(n), 50)))
    if not out.get("similar"):
        raise OpError("no relationships computed yet; the scheduled tick computes them")
    return _finite(jsonable(out))


def score_history(db: Database, symbol: str, limit: int = 60) -> dict:
    """The latest logged recommendations for one ticker: each recommender's action, daily marks and rewards."""
    sym = normalize_symbol(symbol)
    docs = list(db.decision_log.find({"symbol": sym}, {"cost": 0, "run_id": 0}).sort("asof", -1)
                .limit(max(1, min(int(limit), 500))))
    if not docs:
        raise OpError(f"no logged recommendations for {sym} yet")
    return _finite(jsonable({"symbol": sym, "records": docs}))


def performance_report(db: Database, kind: str | None) -> dict:
    if kind not in (None, "daily", "weekly"):
        raise OpError("kind must be daily or weekly")
    d = db.performance_reports.find_one({"kind": kind} if kind else {}, sort=[("created_at", -1)], projection={"_id": 0})
    if d is None:
        raise OpError("no performance report yet; the first is written after the next data session is scored")
    return _finite(jsonable(d))


def profiles(db: Database) -> dict:
    return jsonable({"risk_profiles": list(db.risk_profiles.find().sort("_id", 1)),
                     "cost_profiles": list(db.cost_profiles.find().sort("_id", 1))})
