"""Recommendation scoring: a decision log and risk-adjusted rewards at 1-, 3- and 6-month retros.

Follows the log -> join -> learn loop of production contextual-decision systems (Agarwal et al.,
"Making Contextual Decisions with Low Technical Debt", the Microsoft Decision Service): every
recommendation is logged with its context the moment it is made, and its reward is joined later,
when the market has answered.

Full information. For each (asof, symbol) the actions are long, short and abstain, and the market
reveals the reward of every action (each side's plan is simulated), not only the one a recommender
chose. Every recommender is therefore scored exactly: its reward is the reward of the action it took.

Reward of an action at horizon h (sessions), ``scoring_profile@1`` (pre-registered, never tuned):

* The action's plan is simulated with the shared simulator (``sim.simulate_trade``), cost model and
  T-bill accrual -- the same code as the backtests, labels and paper broker -- with the position
  closed at the open after the h-th session if it is still open (``ExecutionPolicy(timeout_sessions=h)``).
* ``z = excess / sigma_h``: net excess over T-bills divided by the ex-ante volatility over h sessions,
  ``sigma_h = ATR14/close * sqrt(h)`` known at asof -- a risk-adjusted return comparable across
  tickers and horizons.
* ``u = z - gamma/2 * z^2 - lambda * max(0, MAE/sigma_h - 1)``: quadratic utility (Sharpe 2007, as in
  the Moody-Saffell line of trading RL) minus a penalty for going deep against the position first
  (MAE: maximum adverse excursion; the fill bar's extreme counts, since intrabar order is unknown).
* ``reward = tanh(u)``: bounded in (-1, 1) and strictly increasing, so a plan that never fills earns 0
  and **abstaining earns -1, strictly worse than any trade** (the owner's rule: no recommendation is
  worse than a bad one; a hard clip would let a disastrous trade tie with abstaining).
* Recommenders that state a win probability (the site's published row) add a Brier term
  ``kappa * (Brier(0.5) - Brier(p))`` to u before squashing, rewarding honest probabilities.

Nothing is invented: a horizon without enough bars stays ``pending``; a missing session is a
``data_gap`` and is reported, never resolved across an unknown price path.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import asdict, dataclass

import numpy as np
from pymongo import UpdateOne
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from . import sessions
from .levels import LevelsUnavailable, atr_levels
from .outlook.build import cost_profile_from_doc, latest_cost_profile
from .research.backtest import _irx_rate
from .research.series import SymbolSeries
from .sim import DataGapError, ExecutionPolicy, Outcome, TradePlan, net_trade, simulate_trade
from .sim.costs import CostProfile
from .strategies import all_specs
from .strategies.indicators import true_range
from .strategies.runner import decide

HORIZONS = (21, 63, 126)
ACTIONS = ("long", "short", "abstain")
SIDES = ("long", "short")
REFERENCE_NOTIONAL = 10_000.0
LIVE, REPLAY = "live", "replay"


class ScoringError(ValueError):
    """Scoring cannot proceed; the message says what is missing."""


@dataclass(frozen=True)
class ScoringProfile:
    id: str = "scoring_profile"
    version: int = 1
    gamma: float = 0.1     # quadratic risk aversion on z
    lam: float = 0.25      # penalty per sigma of adverse excursion beyond one sigma
    kappa: float = 0.25    # weight of the Brier improvement for stated win probabilities
    abstain: float = -1.0  # the worst possible reward

    @property
    def key(self) -> str:
        return f"{self.id}@{self.version}"


PROFILE = ScoringProfile()


# --- reward ---------------------------------------------------------------------------------------

def utility(excess: float, mae: float, sigma: float, profile: ScoringProfile = PROFILE) -> float:
    """Unclipped risk-adjusted utility of a filled trade."""
    if not sigma > 0:
        raise ScoringError(f"sigma must be positive, got {sigma}")
    z = excess / sigma
    return z - 0.5 * profile.gamma * z * z - profile.lam * max(0.0, mae / sigma - 1.0)


U_BOUND = 10.0   # tanh is saturated well before this; bounding keeps -1 unreachable in floating point


def squash(u: float) -> float:
    """Map utility to a reward in (-1, 1), increasing; abstaining's -1 stays strictly worst even in
    floating point (tanh of a huge negative utility would otherwise round to exactly -1.0)."""
    return math.tanh(max(-U_BOUND, min(U_BOUND, u)))


def brier_bonus(p_win: float, win: bool, profile: ScoringProfile = PROFILE) -> float:
    """Improvement of the stated probability over an uninformative 0.5, weighted by kappa."""
    y = 1.0 if win else 0.0
    return profile.kappa * ((0.5 - y) ** 2 - (p_win - y) ** 2)


def max_adverse_excursion(side: str, fill: float, bars, fill_session: dt.date, exit_session: dt.date,
                          exit_price: float, *, last_bar_complete: bool = False) -> float:
    """Worst move against the position from the fill bar up to the exit (fraction of the fill price).

    For a realized exit the exit bar contributes only its open and the exit price (what happened after
    the exit is not the position's). For a mark at the latest close (``last_bar_complete``) the whole
    last session was held, so its full adverse extreme counts."""
    worst = exit_price
    for b in bars:
        if b.session < fill_session or b.session > exit_session:
            continue
        if b.session == exit_session and b.session != fill_session and not last_bar_complete:
            worst = min(worst, b.o) if side == "long" else max(worst, b.o)
            continue
        worst = min(worst, b.l) if side == "long" else max(worst, b.h)
    move = (fill - worst) / fill if side == "long" else (worst - fill) / fill
    return max(0.0, move)


def horizon_outcome(series: SymbolSeries, irx: SymbolSeries, side: str, plan: dict, decided: dt.date, h: int,
                    cost: CostProfile, sigma1: float, profile: ScoringProfile = PROFILE) -> dict:
    """Simulate one side's plan to horizon ``h``. Returns ``{"status": "pending"|"data_gap"|"resolved", ...}``."""
    policy = ExecutionPolicy(timeout_sessions=h)
    bars = series.bars_after(decided, h + 3)
    if not bars:
        return {"status": "pending"}
    tp = TradePlan(side, decided, plan["entry_limit"], plan["stop"], plan["target"])
    try:
        oc = simulate_trade(tp, bars, sessions.next_session(decided), policy)
    except DataGapError as e:
        return {"status": "data_gap", "error": str(e)}
    if oc.result == "unresolved":
        return {"status": "pending"}
    sigma = sigma1 * math.sqrt(h)
    if oc.result == "not_filled":
        return {"status": "resolved", "result": "not_filled", "excess": 0.0, "net_return": 0.0, "mae": 0.0,
                "sigma": sigma, "z": 0.0, "utility": 0.0, "reward": 0.0, "win": False}
    nt = net_trade(oc, side, REFERENCE_NOTIONAL / oc.fill_price, cost, series.dividends_on_basis(decided))
    days = (oc.exit_session - oc.fill_session).days
    excess = nt.net_return - _irx_rate(irx, decided) * days / 360
    mae = max_adverse_excursion(side, oc.fill_price, bars, oc.fill_session, oc.exit_session, oc.exit_price)
    u = utility(excess, mae, sigma, profile)
    return {"status": "resolved", "result": oc.result, "fill_session": oc.fill_session.isoformat(),
            "exit_session": oc.exit_session.isoformat(), "sessions_held": oc.sessions_held,
            "net_return": nt.net_return, "excess": excess, "mae": mae, "sigma": sigma, "z": excess / sigma,
            "utility": u, "reward": squash(u), "win": excess > 0}


def mark_to_market(series: SymbolSeries, irx: SymbolSeries, side: str, plan: dict, decided: dt.date,
                   cost: CostProfile, sigma1: float, profile: ScoringProfile = PROFILE) -> dict | None:
    """Provisional reward of an open recommendation today: the plan's result if it has exited, or its
    position valued **as if closed at the latest close** -- net of entry and estimated exit costs,
    dividends and borrow accrued so far, over T-bills (the shared ``net_trade`` conventions).
    sigma scales with the sessions actually elapsed: through the exit for an exited plan, through the
    latest close for an open one. None when no session has traded since the decision."""
    bars = series.bars_after(decided, 10_000)
    if not bars:
        return None
    tp = TradePlan(side, decided, plan["entry_limit"], plan["stop"], plan["target"])
    try:
        oc = simulate_trade(tp, bars, sessions.next_session(decided), ExecutionPolicy())
    except DataGapError as e:
        return {"status": "data_gap", "error": str(e)}
    if oc.result == "not_filled":
        return {"session": bars[0].session.isoformat(), "state": "not_filled", "reward": 0.0}
    divs = series.dividends_on_basis(decided)
    qty = REFERENCE_NOTIONAL / oc.fill_price
    if oc.result != "unresolved":
        elapsed = next(i for i, b in enumerate(bars) if b.session == oc.exit_session) + 1
        nt = net_trade(oc, side, qty, cost, divs)
        excess = nt.net_return - _irx_rate(irx, decided) * (oc.exit_session - oc.fill_session).days / 360
        mae = max_adverse_excursion(side, oc.fill_price, bars, oc.fill_session, oc.exit_session, oc.exit_price)
        return {"session": oc.exit_session.isoformat(), "state": oc.result, "elapsed": elapsed, "excess": excess,
                "reward": squash(utility(excess, mae, sigma1 * math.sqrt(elapsed), profile))}
    last = bars[-1]
    held = Outcome("timeout", oc.fill_session, oc.fill_price, last.session, last.c, len(bars) - 1)
    nt = net_trade(held, side, qty, cost, divs)          # includes the estimated cost of closing at this price
    excess = nt.net_return - _irx_rate(irx, decided) * (last.session - oc.fill_session).days / 360
    mae = max_adverse_excursion(side, oc.fill_price, bars, oc.fill_session, last.session, last.c,
                                last_bar_complete=True)
    return {"session": last.session.isoformat(), "state": "open", "elapsed": len(bars), "excess": excess,
            "includes_estimated_exit_costs": True,
            "reward": squash(utility(excess, mae, sigma1 * math.sqrt(len(bars)), profile))}


# --- context ----------------------------------------------------------------------------------------

def _adx(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> float | None:
    """Wilder's ADX; None without 2n+1 bars."""
    if len(c) < 2 * n + 1:
        return None
    up, down = h[1:] - h[:-1], l[:-1] - l[1:]
    plus = np.where((up > down) & (up > 0), up, 0.0)
    minus = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(h, l, c)

    def wilder(x):
        out = np.empty(len(x) - n + 1)
        out[0] = x[:n].sum()
        for i in range(1, len(out)):
            out[i] = out[i - 1] - out[i - 1] / n + x[n - 1 + i]
        return out
    atr_s, p_s, m_s = wilder(tr), wilder(plus), wilder(minus)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi, mdi = 100 * p_s / atr_s, 100 * m_s / atr_s
        dx = np.where(pdi + mdi > 0, 100 * np.abs(pdi - mdi) / (pdi + mdi), 0.0)
    if len(dx) < n:
        return None
    adx = dx[:n].mean()
    for v in dx[n:]:
        adx = (adx * (n - 1) + v) / n
    return float(adx)


def context_features(view) -> dict:
    """Point-in-time market context at the view's close (no look-ahead: the view ends at asof)."""
    c, h, l = view.c, view.h, view.l
    out: dict = {}
    tr = true_range(h, l, c) if len(c) >= 2 else np.array([])
    if len(tr) >= 14:
        atr_series = np.convolve(tr, np.ones(14) / 14, mode="valid") / c[14:]
        out["atr_pct"] = float(atr_series[-1])
        window = atr_series[-252:]
        out["atr_pct_rank"] = float((window <= window[-1]).mean()) if len(window) >= 63 else None
    out["adx14"] = _adx(h, l, c)
    for n in (21, 63):
        out[f"ret_{n}"] = float(c[-1] / c[-1 - n] - 1) if len(c) > n else None
    if len(c) > 21:
        r = np.diff(np.log(c[-22:]))
        out["vol_21"] = float(r.std(ddof=1) * math.sqrt(252))
    adx, rank = out.get("adx14"), out.get("atr_pct_rank")
    if adx is not None and rank is not None:
        trend = "trending" if adx > 25 else "ranging" if adx < 20 else "neutral"
        vol = "high_vol" if rank > 0.75 else "low_vol" if rank < 0.25 else "mid_vol"
        out["regime"] = f"{trend}/{vol}"
    else:
        out["regime"] = None
    return out


# Version of the learner's input context (``learner_context``). Replayed records carry it; the learner only
# trains on replayed records whose context is current, and a replay re-run refreshes old records' context
# (point-in-time recomputation; rewards untouched). Live records keep their frozen snapshot.
CONTEXT_VERSION = "context@2"      # 2: market-structure features


def learner_context(series: SymbolSeries, d: dt.date) -> dict:
    """Everything the learner sees about the market at ``d``'s close: ``context_features`` on the usual
    400-session view, plus the market-structure features (``structure.features``) on a longer view. Both are
    point-in-time. Live builds, live logging and replay all use this one function."""
    from . import structure
    ctx = context_features(series.view_at(d))
    ctx.update(structure.features(series.view_at(d, lookback=structure.LOOKBACK)))
    return ctx


def strategy_action(direction: str) -> str:
    return direction if direction in SIDES else "abstain"


def site_action(rows_by_side: dict) -> dict:
    """The published recommendation for one ticker: the side with the higher positive expected excess
    return over T-bills among rows with an estimate; otherwise abstain."""
    best = None
    for side in SIDES:
        r = rows_by_side.get(side)
        if not r or r.get("exp_excess_6m") is None or not r.get("plan"):
            continue
        if r["exp_excess_6m"] > 0 and (best is None or r["exp_excess_6m"] > best["exp_excess_6m"]):
            best = r
    if best is None:
        return {"action": "abstain", "p_win": None, "grade": None, "source": None}
    est = best.get("estimate") or {}
    return {"action": best["side"], "p_win": est.get("p_win"), "grade": best.get("grade"), "source": best.get("source")}


# --- decision log ---------------------------------------------------------------------------------

def _doc_id(source: str, asof: str, symbol: str) -> str:
    """Live and replayed records are separate documents: replaying a session never blocks (or replaces)
    the snapshot that was actually published, and holdout exclusions stay on the replay side."""
    return f"{source}:{asof}:{symbol}"


def _pending_due(asof: dt.date) -> dict:
    """The first session on which each horizon can be resolved (the timeout exits at the next open)."""
    start = sessions.next_session(asof)
    out = {}
    for h in HORIZONS:
        due = sessions.session_after_n(start, h + 1)
        out[str(h)] = due.isoformat() if due else None
    return out


def log_live_decisions(db: Database, now: dt.datetime, recent_sessions: int = 10) -> dict:
    """Log each ticker of the latest outlook build of each recent session, once per (session, ticker).

    Checked per ticker, so a ticker that arrives late (the tick rebuilds the session's outlook when a
    missing close comes in) is logged from the rebuilt outlook; tickers already logged keep their first,
    immutable snapshot. What is logged is what was published: the build's rows with the strategy
    statuses applied as the website and MCP show them (``apply_current_status``), at logging time --
    which is the same tick as the build in normal operation."""
    from .outlook.build import apply_current_status
    runs: dict = {}
    for r in db.outlook_runs.find({}, {"asof": 1, "created_at": 1}).sort([("created_at", 1), ("_id", 1)]):
        runs[r["asof"]] = r
    statuses = {v["_id"]: v.get("status", "research") for v in db.strategy_versions.find({}, {"status": 1})}
    logged = skipped = 0
    cache: dict[str, SymbolSeries] = {}
    for asof in sorted(runs)[-recent_sessions:]:
        meta = runs[asof]
        have = set(db.decision_log.distinct("symbol", {"asof": asof, "source": LIVE}))
        run = db.outlook_runs.find_one({"_id": meta["_id"]}, {"rows": 1, "cost": 1, "asof": 1, "cash_return_6m": 1,
                                                              "learner_inputs": 1})
        run = apply_current_status(run, statuses)
        d = dt.date.fromisoformat(asof)
        by_symbol: dict = {}
        for row in run["rows"]:
            if row["symbol"] not in have:
                by_symbol.setdefault(row["symbol"], {})[row["side"]] = row
        ops = []
        for sym, rows in sorted(by_symbol.items()):
            plans = {s: rows[s]["plan"] for s in SIDES if rows.get(s) and rows[s].get("plan")}
            if not plans:
                skipped += 1
                continue
            any_row = next(iter(rows.values()))
            close = any_row.get("last_close")
            atr = next(iter(plans.values()))["atr"]
            calls = {x["strategy"]: {"direction": x["direction"], "strength": x["strength"]}
                     for x in db.signals.find({"symbol": sym, "asof": dt.datetime.combine(d, dt.time(), dt.timezone.utc),
                                               "source": LIVE}, {"strategy": 1, "direction": 1, "strength": 1})}
            site = site_action(rows)
            recommenders = {f"signal:{k}": strategy_action(v["direction"]) for k, v in calls.items()}
            recommenders["site"] = site["action"]
            base = {s: (rows[s].get("base_rate") or {}).get("mean_excess") for s in SIDES if rows.get(s)}
            pos = {s: v for s, v in base.items() if v is not None and v > 0}
            recommenders["base_rate"] = max(pos, key=pos.get) if pos else "abstain"
            series = cache.get(sym) or cache.setdefault(sym, SymbolSeries.from_db(db, sym))
            st_id = run.get("learner_state")
            learner_profile = ((db.learner_states.find_one({"_id": st_id}, {"profile": 1}) or {}).get("profile")
                               if st_id else None)
            ctx = learner_context(series, d) if series.has_bar(d) else {}
            inputs = (run.get("learner_inputs") or {}).get(sym)
            if inputs:   # exactly what the learner saw when it rated this build (see build_outlook)
                estimates = inputs.get("estimates") or {}
                ctx = inputs.get("context") or ctx
            else:        # builds from before learner inputs were stored
                estimates = {s: {"exp_excess_6m": rows[s].get("exp_excess_6m"),
                                 "p_win": (rows[s].get("estimate") or {}).get("p_win")}
                             for s in SIDES if rows.get(s) and rows[s].get("exp_excess_6m") is not None}
            rating = (rows.get("long") or any_row).get("learned") or {}
            extra = {}
            if rating.get("status") == "rated":
                recommenders["learned"] = rating["action"]
                extra["learner_profile"] = learner_profile   # which learner version made the pick (its proof)
                pred = ((rating.get("sides") or {}).get(rating["action"]) or {}).get("by_horizon", {}).get("21")
                if pred is not None:
                    extra["learned_prediction"] = pred
            from .learner import _paper_recent
            doc = _decision_doc(asof, sym, LIVE, now, close, atr, plans, calls, recommenders, run["cost"], ctx,
                                run_id=run["_id"], site=site, status_snapshot_at=now, estimates=estimates,
                                paper_recent=(inputs["paper_recent"] if inputs else _paper_recent(db, sym, asof)),
                                umpires={s: rows[s].get("umpires") for s in SIDES if rows.get(s)}, **extra)
            ops.append(UpdateOne({"_id": doc["_id"]}, {"$setOnInsert": doc}, upsert=True))
        if ops:
            db.decision_log.bulk_write(ops, ordered=False)
            logged += len(ops)
    return {"logged": logged, "skipped_no_plan": skipped}


def _decision_doc(asof: str, sym: str, source: str, now, close, atr, plans, calls, recommenders, cost: dict,
                  ctx: dict, **extra) -> dict:
    if not (close and close > 0 and atr and atr > 0):
        raise ScoringError(f"{sym} {asof}: close {close} and ATR {atr} must be positive to scale rewards")
    d = dt.date.fromisoformat(asof)
    return {"_id": _doc_id(source, asof, sym), "asof": asof, "symbol": sym, "source": source, "created_at": now,
            "profile": PROFILE.key, "close": close, "atr": atr, "sigma1": atr / close, "plans": plans,
            "calls": calls, "recommenders": recommenders, "cost": cost, "context": ctx, "context_version": CONTEXT_VERSION,
            "due": _pending_due(d), "pending": [str(h) for h in HORIZONS], "rewards": {}, **extra}


# --- resolving --------------------------------------------------------------------------------------

def _rewards_for(doc: dict, h: int, series: SymbolSeries, irx: SymbolSeries) -> dict:
    cost = cost_profile_from_doc(doc["cost"])
    d = dt.date.fromisoformat(doc["asof"])
    out = {"abstain": {"status": "resolved", "reward": PROFILE.abstain}}
    for side in SIDES:
        plan = doc["plans"].get(side)
        out[side] = (horizon_outcome(series, irx, side, plan, d, h, cost, doc["sigma1"]) if plan
                     else {"status": "unavailable", "reason": "no plan for this side"})
    return out


def resolve_pending(db: Database, now: dt.datetime, limit: int = 20_000) -> dict:
    """Join rewards for every horizon now due. Idempotent; a horizon resolves once."""
    spy = db.bars.find_one({"symbol": "SPY", "interval": "1d"}, {"session": 1}, sort=[("session", -1)])
    if spy is None:
        return {"resolved": 0, "pending": 0, "data_gaps": 0}
    last = spy["session"].date().isoformat()
    cache: dict[str, SymbolSeries] = {}
    irx = SymbolSeries.from_db(db, "^IRX")
    resolved = still = gaps = 0
    q = {"pending.0": {"$exists": True}}
    for doc in db.decision_log.find(q).sort([("asof", 1), ("symbol", 1)]).limit(limit):
        due_now = [h for h in doc["pending"] if doc["due"].get(h) and doc["due"][h] <= last]
        if not due_now:
            continue
        series = cache.get(doc["symbol"]) or cache.setdefault(doc["symbol"], SymbolSeries.from_db(db, doc["symbol"]))
        sets, done = {}, []
        for h in due_now:
            r = _rewards_for(doc, int(h), series, irx)
            states = {r[s]["status"] for s in SIDES if s in doc["plans"]}
            if "pending" in states:
                still += 1
                continue
            if "data_gap" in states:   # keep it pending: it resolves once the missing session's bar arrives
                gaps += 1
                sets[f"gaps.{h}"] = {"at": now, "errors": [r[s].get("error") for s in SIDES
                                                           if r.get(s, {}).get("status") == "data_gap"]}
                continue
            sets[f"rewards.{h}"] = {**r, "resolved_at": now}
            done.append(h)
        if sets:
            upd = {"$set": sets}
            if done:
                upd["$pull"] = {"pending": {"$in": done}}
                upd["$unset"] = {f"gaps.{h}": "" for h in done if (doc.get("gaps") or {}).get(h)}
                if not upd["$unset"]:
                    del upd["$unset"]
            db.decision_log.update_one({"_id": doc["_id"]}, upd)
            resolved += len(done)
    return {"resolved": resolved, "pending": still, "data_gaps": gaps}


def _data_version(db: Database, symbol: str) -> str:
    """Changes whenever the ticker's daily bars change: a new close, or a late bar filling a gap."""
    last = db.bars.find_one({"symbol": symbol, "interval": "1d"}, {"session": 1}, sort=[("session", -1)])
    n = db.bars.count_documents({"symbol": symbol, "interval": "1d"})
    return f"{last['session'].date().isoformat() if last else None}:{n}"


def mark_open(db: Database, now: dt.datetime, limit: int = 5_000) -> dict:
    """Refresh the provisional (mark-to-market) reward of each live decision still awaiting a horizon,
    only when that ticker's bars (or ^IRX) changed since its last mark."""
    cache: dict[str, SymbolSeries] = {}
    versions: dict[str, str] = {}
    irx_v = _data_version(db, "^IRX")
    irx = None
    n = skipped = 0
    for doc in db.decision_log.find({"source": LIVE, "pending.0": {"$exists": True}}).limit(limit):
        sym = doc["symbol"]
        v = f"{versions.get(sym) or versions.setdefault(sym, _data_version(db, sym))}|{irx_v}"
        if (doc.get("mark") or {}).get("data_version") == v:
            skipped += 1
            continue
        irx = irx or SymbolSeries.from_db(db, "^IRX")
        series = cache.get(sym) or cache.setdefault(sym, SymbolSeries.from_db(db, sym))
        cost = cost_profile_from_doc(doc["cost"])
        d = dt.date.fromisoformat(doc["asof"])
        mark = {side: mark_to_market(series, irx, side, doc["plans"][side], d, cost, doc["sigma1"])
                for side in SIDES if side in doc["plans"]}
        db.decision_log.update_one({"_id": doc["_id"]}, {"$set": {"mark": {**mark, "abstain": {"reward": PROFILE.abstain},
                                                                             "at": now, "data_version": v}}})
        n += 1
    return {"marked": n, "unchanged": skipped}


def recommender_reward(doc: dict, recommender: str, h: str) -> float | None:
    """Reward a recommender earned on one decision at horizon h (None if unresolved/unavailable)."""
    action = doc["recommenders"].get(recommender)
    r = (doc.get("rewards") or {}).get(h)
    if action is None or r is None:
        return None
    a = r.get(action) or {}
    if a.get("status") != "resolved":
        return None
    reward = a["reward"]
    site = doc.get("site")
    if (recommender == "site" and action in SIDES and site and site.get("p_win") is not None
            and a.get("result") != "not_filled"):
        reward = squash(a["utility"] + brier_bonus(site["p_win"], a["win"]))
    return reward


# --- paper accounts ----------------------------------------------------------------------------------

def order_net_return(db: Database, o: dict) -> float:
    """Net return the paper account booked on a closed order: its executions (fees included) plus its
    ledger events (dividends, borrow), over the entry notional -- ``paper.report._closed``'s method, so
    minimum commissions and split-adjusted quantities are exactly as booked."""
    flows = 0.0
    for x in db.executions.find({"order_id": o["_id"]}):
        flows += (-1 if x["side"] in ("buy", "cover") else 1) * x["qty"] * x["price"] - x["fees"]
    flows += sum(e["amount"] for e in db.ledger_events.find({"account_id": o["account_id"],
                                                             "ref": {"$regex": f":{o['_id']}:"}}))
    return flows / (o["fill_price"] * o["qty"])


def score_paper_orders(db: Database, now: dt.datetime) -> dict:
    """Score every closed paper order on its actual fills (recommender ``paper:<account>``)."""
    irx = SymbolSeries.from_db(db, "^IRX")
    cache: dict[str, SymbolSeries] = {}
    done = set(db.paper_rewards.distinct("_id"))
    scored = skipped = 0
    for o in db.orders.find({"status": {"$in": ["closed", "not_filled"]}}).sort("placed_at", 1):
        if o["_id"] in done:
            continue
        log = db.decision_log.find_one({"_id": _doc_id(LIVE, o["outlook_asof"], o["symbol"])}, {"sigma1": 1})
        if log is None and o.get("sigma1"):
            log = {"sigma1": o["sigma1"]}    # an agent's custom order carries its own ATR/close at decision
        if log is None:
            skipped += 1   # the decision was never logged (e.g. placed before scoring existed): no sigma at asof
            continue
        base = {"_id": o["_id"], "account_id": o["account_id"], "recommender": f"paper:{o['account_id']}",
                "symbol": o["symbol"], "side": o["side"], "asof": o["outlook_asof"], "scored_at": now,
                "profile": PROFILE.key}
        if o["status"] == "not_filled":
            rs = o.get("resolved_session")
            db.paper_rewards.insert_one({**base, "result": "not_filled", "excess": 0.0, "reward": 0.0,
                                         "exit_session": (rs.date().isoformat() if rs else sessions.next_session(
                                             dt.date.fromisoformat(o["outlook_asof"])).isoformat())})
            scored += 1
            continue
        series = cache.get(o["symbol"]) or cache.setdefault(o["symbol"], SymbolSeries.from_db(db, o["symbol"]))
        fs, xs = o["fill_session"].date(), o["exit_session"].date()
        d = dt.date.fromisoformat(o["outlook_asof"])
        net = order_net_return(db, o)      # what the account actually booked, as the paper report computes it
        held = len(sessions.sessions_between(fs, xs))
        sigma = log["sigma1"] * math.sqrt(max(1, held))
        excess = net - _irx_rate(irx, d) * (xs - fs).days / 360
        bars = series.bars_after(d, len(sessions.sessions_between(d, xs)) + 2)   # covers late (rolled) fills
        mae = max_adverse_excursion(o["side"], o["fill_price"], bars, fs, xs, o["exit_price"])
        u = utility(excess, mae, sigma)
        try:
            db.paper_rewards.insert_one({**base, "result": o["result"], "sessions_held": held, "net_return": net,
                                         "excess": excess, "exit_session": xs.isoformat(),
                                         "mae": mae, "sigma": sigma, "utility": u, "reward": squash(u)})
            scored += 1
        except DuplicateKeyError:
            pass
    return {"scored": scored, "skipped": skipped}


# --- ledger -------------------------------------------------------------------------------------------

def ledger(db: Database, h: str, *, source: str | None = None, half_life: float = 63.0) -> list[dict]:
    """Accumulated score of every recommender at horizon h: total, mean, exponentially weighted mean
    (by session), hit rate, abstentions, and a verdict from a moving-block bootstrap over sessions."""
    q = {f"rewards.{h}": {"$exists": True}}
    if source:
        q["source"] = source
    per: dict[str, dict[str, list[float]]] = {}
    abstained: dict[str, int] = {}
    for doc in db.decision_log.find(q, {"asof": 1, "recommenders": 1, "rewards": 1, "site": 1}).sort("asof", 1):
        for rec, action in doc["recommenders"].items():
            r = recommender_reward(doc, rec, h)
            if r is not None:
                per.setdefault(rec, {}).setdefault(doc["asof"], []).append(r)
                abstained[rec] = abstained.get(rec, 0) + (action == "abstain")
    return _summarize(per, abstained, int(h), half_life)


def paper_ledger(db: Database, half_life: float = 63.0) -> list[dict]:
    """Paper accounts scored on their actual orders, each held to its own exit (not a fixed horizon):
    a separate population from the horizon ledger, reported alongside it, never mixed into it."""
    per: dict[str, dict[str, list[float]]] = {}
    for p in db.paper_rewards.find({}, {"recommender": 1, "asof": 1, "reward": 1}):
        per.setdefault(p["recommender"], {}).setdefault(p["asof"], []).append(p["reward"])
    rows = _summarize(per, {}, 21, half_life)
    for r in rows:
        r["horizon"] = "held to exit"
    return rows


def _summarize(per: dict, abstained: dict, block: int, half_life: float) -> list[dict]:
    out = []
    for rec, by_day in per.items():
        days = sorted(by_day)
        flat = [x for d in days for x in by_day[d]]
        daily = np.array([np.mean(by_day[d]) for d in days])
        w = 0.5 ** (np.arange(len(daily))[::-1] / half_life)
        row = {"recommender": rec, "horizon": block, "n": len(flat), "sessions": len(days),
               "total": float(np.sum(flat)), "mean": float(np.mean(flat)),
               "ew_mean": float(np.sum(w * daily) / np.sum(w)),
               "hit_rate": float(np.mean([x > 0 for x in flat])),
               "abstain_share": abstained.get(rec, 0) / len(flat)}
        row.update(_verdict(daily, block=block))
        out.append(row)
    out.sort(key=lambda r: -r["ew_mean"])
    return out


def _verdict(daily: np.ndarray, block: int, n_boot: int = 2000, seed: int = 11) -> dict:
    """Mean daily reward with a moving-block bootstrap CI (blocks span the horizon's overlap)."""
    T = len(daily)
    if T < 2 * block:
        return {"verdict": "undetermined", "ci": None, "reason": f"needs {2 * block} sessions, has {T}"}
    rng = np.random.default_rng(seed)
    k = math.ceil(T / block)
    starts = rng.integers(0, T - block + 1, size=(n_boot, k))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(n_boot, -1)[:, :T]
    means = daily[idx].mean(axis=1)
    lo, hi = (float(x) for x in np.percentile(means, [2.5, 97.5]))
    verdict = "proven_good" if lo > 0 else "proven_bad" if hi < 0 else "undetermined"
    return {"verdict": verdict, "ci": [lo, hi]}


# --- replay (warm start) -----------------------------------------------------------------------------

def replay(db: Database, *, start: dt.date, end: dt.date | None, now: dt.datetime, log=print,
           symbols: list[str] | None = None) -> dict:
    """Log point-in-time decisions for past sessions and resolve their rewards.

    Never reads the sealed holdout: decisions are taken only before it, and a horizon whose outcome
    window reaches it (its resolution session is on or after the holdout start) is recorded as
    ``excluded`` and never resolved -- the same rule as the calibration labels' ``resolved_before``.
    Only strategy recommenders are replayed: the site's and base rate's estimates come from a
    calibration that saw this history, so their replayed scores would be in-sample and are not produced.
    """
    from .research.protocol import holdout_window, load_universe
    hw = holdout_window(db)
    if hw is None:
        raise ScoringError("the research holdout is not sealed; replay would not know which dates to avoid")
    stop = hw[0] - dt.timedelta(days=1)
    end = min(end or stop, stop)
    if end < start:
        raise ScoringError(f"nothing to replay: {start}..{end} (the holdout starts {hw[0]})")
    cost = latest_cost_profile(db, "market")
    if cost is None:
        raise ScoringError("no 'market' cost profile")
    uni, tradable = load_universe(db)
    syms = [s for s in tradable if symbols is None or s in symbols]
    specs = list(all_specs())
    cost_doc = {**asdict(cost)}
    days = [d for d in uni["SPY"].sessions if start <= d <= end]
    written = 0
    for i, d in enumerate(days):
        ops = []
        for sym in syms:
            s = uni[sym]
            if not s.has_bar(d):
                continue
            view = s.view_at(d)
            plans = {}
            for side in SIDES:
                if side == "short" and cost.borrow_rate_annual is None:
                    continue
                try:
                    lv = atr_levels(view, side)
                except LevelsUnavailable:
                    continue
                plans[side] = {"entry_limit": lv.entry_limit, "stop": lv.stop, "target": lv.target, "atr": lv.atr}
            if not plans:
                continue
            calls = {}
            for spec in specs:
                if len(view) < spec.min_bars:      # the live builder's rule: not enough history, no decision
                    continue
                dec = decide(view, spec)
                calls[spec.key] = {"direction": dec.direction, "strength": dec.strength}
            recommenders = {f"signal:{k}": strategy_action(v["direction"]) for k, v in calls.items()}
            doc = _decision_doc(d.isoformat(), sym, REPLAY, now, float(view.c[-1]), next(iter(plans.values()))["atr"],
                                plans, calls, recommenders, cost_doc, learner_context(s, d))
            for hz in list(doc["pending"]):
                if doc["due"][hz] is None or doc["due"][hz] >= hw[0].isoformat():
                    doc["pending"].remove(hz)
                    doc["rewards"][hz] = {"status": "excluded",
                                          "reason": f"the outcome window reaches the sealed holdout ({hw[0]})"}
            # Strategy calls are pure point-in-time functions of (version, view), so they are (re)set: a strategy
            # registered after an earlier replay gets its calls on already-replayed sessions, and is scored
            # immediately from the stored full-information rewards. Everything else is set once.
            first = {k: v for k, v in doc.items() if k not in ("calls", "recommenders", "context", "context_version")}
            calls_set = {f"calls.{k}": v for k, v in calls.items()}
            # the learner's inputs are point-in-time too: refreshed to the current context version
            calls_set.update({"context": doc["context"], "context_version": CONTEXT_VERSION})
            calls_set.update({f"recommenders.signal:{k}": a for k, a in
                              ((k, strategy_action(v["direction"])) for k, v in calls.items())})
            ops.append(UpdateOne({"_id": doc["_id"]}, {"$setOnInsert": first, "$set": calls_set}, upsert=True))
        if ops:
            res = db.decision_log.bulk_write(ops, ordered=False)
            written += res.upserted_count
        if log and (i % 250 == 0 or i == len(days) - 1):
            log(f"replay {d} ({i + 1}/{len(days)}), {written} decisions logged")
    res = resolve_pending(db, now, limit=10_000_000)
    return {"sessions": len(days), "logged": written, "window": [start.isoformat(), end.isoformat()],
            "holdout_start": hw[0].isoformat(), **res}


def run(db: Database, now: dt.datetime) -> dict:
    """The tick step: log new live decisions, join due rewards, mark open ones, score paper orders."""
    return {"logged": log_live_decisions(db, now), "resolved": resolve_pending(db, now),
            "marked": mark_open(db, now), "paper": score_paper_orders(db, now)}
