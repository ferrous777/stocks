"""Forward-tested backtest of one strategy on one ticker (``forward_test@1``).

The settings are chosen on a tuning window and then judged on the forward (test) window that follows it,
so the reported result is not the in-sample best of a search.

1. **Tuning window**: the ``tune_years`` calendar years of sessions that end on the session just before the
   test window starts. Every ATR stop/target pair in ``tuning.GRID`` is backtested over it. A run's equity on
   session d marks positions at closes on or before d and only applies fills and exits whose sessions have
   arrived (``backtest.run_backtest``), so the tuning curves use no bar after the tuning window ends.
2. **Selection**: each pair's tuning-window Sharpe (excess over T-bills), CAGR and max drawdown are rank-scored
   with ``tuning.rank_scores`` (the production tuner's weights). The best score wins; an exact tie goes to the
   default parameters, then to the lowest key, so the choice is deterministic.
3. **Forward test**: the chosen pair is backtested over the test window only, starting from cash. It is
   evaluated like every other backtest and compared with buying and holding the same ticker over the same
   sessions and capital (dividends to cash at the T-bill rate).

Nothing here places, changes or cancels an order: it only reads stored bars.
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import numpy as np

from .. import sessions
from ..sim import CostProfile
from . import baselines, stats
from .backtest import BacktestResult, PolicyParams, run_backtest
from .series import SymbolSeries
from .tuning import GRID, WEIGHTS, _metrics, rank_scores

METHOD = "forward_test@1"
MIN_TEST_SESSIONS = 41          # 40 daily returns: the paired bootstrap needs two 20-session blocks
MIN_TUNING_SESSIONS = 126


@dataclasses.dataclass(frozen=True)
class Windows:
    tuning: tuple[dt.date, dt.date]
    test: tuple[dt.date, dt.date]


def windows(test_start: dt.date, test_end: dt.date, tune_years: int) -> Windows:
    """Session-aligned windows. Raises ValueError if either window is too short."""
    test = sessions.sessions_between(test_start, test_end)
    if len(test) < MIN_TEST_SESSIONS:
        raise ValueError(f"the test window {test_start}..{test_end} has {len(test)} sessions; at least "
                         f"{MIN_TEST_SESSIONS} are needed")
    before = sessions.sessions_between(test[0] - dt.timedelta(days=10), test[0])
    tune_end = before[-2]                                    # the session just before the test window
    try:
        first = tune_end.replace(year=tune_end.year - tune_years)
    except ValueError:                                       # 29 February
        first = tune_end.replace(year=tune_end.year - tune_years, day=28)
    first += dt.timedelta(days=1)
    tune = sessions.sessions_between(first, tune_end)
    if len(tune) < MIN_TUNING_SESSIONS:
        raise ValueError(f"the tuning window has {len(tune)} sessions; at least {MIN_TUNING_SESSIONS} are needed")
    return Windows((tune[0], tune[-1]), (test[0], test[-1]))


def _levels(base: PolicyParams, stop_atr: float, target_atr: float) -> PolicyParams:
    lv = dict(base.levels)
    lv.update(stop_atr=stop_atr, target_atr=target_atr)
    return dataclasses.replace(base, levels=tuple(lv.items()))


def _key(stop: float, target: float) -> str:
    return f"stop_atr={stop},target_atr={target}"


def select(uni: dict[str, SymbolSeries], symbol: str, strategy: str, tuning: tuple[dt.date, dt.date],
           cost: CostProfile, base: PolicyParams, initial: float) -> dict:
    """Backtest every grid pair over the tuning window and pick one using tuning-window data only."""
    irx = uni["^IRX"]
    default = dict(base.levels)
    default_key = _key(default["stop_atr"], default["target_atr"])
    metrics, trades, params = {}, {}, {}
    cash = None
    for stop in GRID["stop_atr"]:
        for target in GRID["target_atr"]:
            key = _key(stop, target)
            p = _levels(base, stop, target)
            r = run_backtest(uni, [symbol], irx, strategy, tuning[0], tuning[1], cost, params=p, initial=initial)
            if cash is None:
                cash = baselines.cash_daily_returns(irx, r.dates)
            eq = np.asarray(r.equity, dtype=float)
            metrics[key] = _metrics(eq[1:] / eq[:-1] - 1, cash)
            trades[key] = len(r.trades)
            params[key] = {"stop_atr": stop, "target_atr": target}
    scores = rank_scores(metrics)
    ranked = sorted(scores)            # max() keeps the first of equal keys: the lowest key breaks remaining ties
    chosen = max(ranked, key=lambda k: (scores[k], k == default_key))
    return {
        "method": "grid search over the tuning window; rank-normalized score of Sharpe (excess over T-bills), CAGR "
                  "and max drawdown; an exact tie goes to the default parameters",
        "weights": WEIGHTS, "grid": {k: list(v) for k, v in GRID.items()},
        "chosen": params[chosen], "default": params.get(default_key) or {"stop_atr": default["stop_atr"],
                                                                          "target_atr": default["target_atr"]},
        "chosen_is_default": chosen == default_key,
        "tuning_trades_total": sum(trades.values()),
        "candidates": [{**params[k], "score": scores[k], "trades": trades[k], **metrics[k]} for k in sorted(scores)],
    }


def evaluate_forward(uni: dict[str, SymbolSeries], symbol: str, r: BacktestResult) -> dict:
    """The forward run against buy-and-hold of the same ticker over the same sessions and capital."""
    irx = uni["^IRX"]
    cash_r = baselines.cash_daily_returns(irx, r.dates)
    hold = baselines.buy_and_hold(uni[symbol], r.dates, irx, r.initial)
    diff = stats.daily_returns(r.equity) - stats.daily_returns(hold)
    mean, lo, hi = stats.block_bootstrap_mean_ci(diff)
    closed = r.trades
    return {
        "strategy": {**stats.summarize(r.equity, cash_r), "final_equity": r.equity[-1], "trades": len(closed),
                     "win_rate": float(np.mean([t.net_return > 0 for t in closed])) if closed else None,
                     "open_at_end": r.open_at_end, "not_filled": r.not_filled,
                     "avg_exposure": float(np.mean(r.exposure))},
        "benchmark": {"name": f"buy and hold {symbol}", "symbol": symbol, "start": r.dates[0], "end": r.dates[-1],
                      **stats.summarize(hold, cash_r), "final_equity": hold[-1]},
        "excess_vs_benchmark": {"annual_mean": mean, "ci95": [lo, hi],
                                "note": "annualized mean of the daily return difference (strategy minus buy and hold), "
                                        "with a block-bootstrap 95% interval"},
    }
