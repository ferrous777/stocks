"""Recommendation scoring: rewards, the decision log, retros, replay and paper rewards.

Uses the recorded real-market world of ``test_paper`` (bars through 2025-03-31, an outlook built that
evening, later bars held back) and hand-computed cases.
"""

import datetime as dt
import math

import pytest

from stocks_service import lifecycle, scoring
from stocks_service.paper import baseline, broker
from stocks_service.research.series import SymbolSeries
from stocks_service.sim import Bar

from .test_paper import ASOF, EVENING, LATER, world  # noqa: F401  (fixture)

UTC = dt.timezone.utc
P = scoring.PROFILE


# --- the reward ------------------------------------------------------------------------------------

def test_utility_matches_the_formula_by_hand():
    # z = 0.06 / 0.04 = 1.5; u = 1.5 - 0.05 * 2.25 - 0.25 * max(0, 0.05/0.04 - 1) = 1.3875 - 0.0625 = 1.325
    assert scoring.utility(0.06, 0.05, 0.04) == pytest.approx(1.325)
    # no penalty while the adverse excursion stays within one sigma
    assert scoring.utility(-0.02, 0.03, 0.04) == pytest.approx(-0.5 - 0.05 * 0.25)
    with pytest.raises(scoring.ScoringError):
        scoring.utility(0.01, 0.0, 0.0)


def test_rewards_are_strictly_ordered_abstain_worst():
    worst_trade = scoring.squash(scoring.utility(-5.0, 5.0, 0.01))     # a catastrophic loss
    assert P.abstain == -1.0 < worst_trade < 0
    assert scoring.squash(-1e300) > -1.0 and scoring.squash(1e300) < 1.0
    assert scoring.squash(0.0) == 0.0                                    # a plan that never fills
    assert 0 < scoring.squash(scoring.utility(0.001, 0.0, 0.05)) < scoring.squash(scoring.utility(0.05, 0.0, 0.05)) < 1


def test_brier_bonus_rewards_honest_probabilities():
    assert scoring.brier_bonus(0.5, True) == 0.0
    assert scoring.brier_bonus(0.8, True) == pytest.approx(0.25 * (0.25 - 0.04))
    assert scoring.brier_bonus(0.8, False) == pytest.approx(0.25 * (0.25 - 0.64))   # confident and wrong costs


def test_max_adverse_excursion():
    b = [Bar(dt.date(2025, 1, 2), 100, 101, 97, 99), Bar(dt.date(2025, 1, 3), 99, 100, 94, 96),
         Bar(dt.date(2025, 1, 6), 96, 110, 95, 109)]
    # long filled at 100 on the 2nd, exits at 108 on the 6th: worst low 94 before the exit bar; the exit
    # bar contributes only its open (intrabar order unknown after the open)
    assert scoring.max_adverse_excursion("long", 100, b, dt.date(2025, 1, 2), dt.date(2025, 1, 6), 108) == pytest.approx(0.06)
    assert scoring.max_adverse_excursion("short", 100, b, dt.date(2025, 1, 2), dt.date(2025, 1, 3), 99) == pytest.approx(0.01)
    assert scoring.max_adverse_excursion("long", 100, b, dt.date(2025, 1, 2), dt.date(2025, 1, 2), 104) == pytest.approx(0.03)


# --- the decision log and retros on real data ----------------------------------------------------------

def test_live_decisions_are_logged_once_with_every_recommender(db, world):  # noqa: F811
    out = scoring.log_live_decisions(db, EVENING)
    assert out["logged"] == db.decision_log.count_documents({}) > 0
    assert scoring.log_live_decisions(db, EVENING)["logged"] == 0                      # once per session
    doc = db.decision_log.find_one({"symbol": "NVDA"})
    assert doc["asof"] == ASOF.isoformat() and doc["source"] == "live" and doc["profile"] == P.key
    assert doc["sigma1"] == pytest.approx(doc["atr"] / doc["close"])
    keys = set(doc["recommenders"])
    assert {"site", "base_rate"} <= keys and any(k.startswith("signal:") for k in keys)
    assert set(doc["recommenders"].values()) <= set(scoring.ACTIONS)
    # each strategy's action is its live decision (hold/exit -> abstain)
    for k, call in doc["calls"].items():
        assert doc["recommenders"][f"signal:{k}"] == scoring.strategy_action(call["direction"])
    assert doc["pending"] == ["21", "63", "126"] and doc["rewards"] == {}
    assert doc["context"]["regime"] is None or "/" in doc["context"]["regime"]
    assert doc["due"]["21"] < doc["due"]["63"] < doc["due"]["126"]


def test_rewards_wait_for_the_market_then_match_the_forecast_tracker(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    assert scoring.resolve_pending(db, EVENING)["resolved"] == 0          # no bars after the decision yet
    db.bars.insert_many(world)                                             # the market answers (through 2025-06-02)
    out = scoring.resolve_pending(db, LATER)
    assert out["resolved"] > 0
    nvda = db.decision_log.find_one({"symbol": "NVDA"})
    assert "21" in nvda["rewards"] and nvda["pending"] == ["63", "126"]    # 63 sessions have not passed yet
    r = nvda["rewards"]["21"]
    assert r["abstain"]["reward"] == -1.0
    for side in ("long", "short"):
        x = r[side]
        assert x["status"] == "resolved" and -1 < x["reward"] < 1
        if x["result"] != "not_filled":
            assert x["reward"] == pytest.approx(scoring.squash(scoring.utility(x["excess"], x["mae"], x["sigma"])))
            assert x["sigma"] == pytest.approx(nvda["sigma1"] * math.sqrt(21))
            assert x["sessions_held"] <= 21
    # The 6-month retro uses the plan's own 126-session timeout: wherever it has resolved (stopped or hit its
    # target early), its excess must equal the existing forecast tracker's realized excess exactly.
    lifecycle.track_forecasts(db, LATER)
    matched = 0
    for f in db.forecast_outcomes.find():
        d = db.decision_log.find_one({"asof": f["asof"], "symbol": f["symbol"]})
        series = SymbolSeries.from_db(db, f["symbol"])
        irx = SymbolSeries.from_db(db, "^IRX")
        o = scoring.horizon_outcome(series, irx, f["side"], d["plans"][f["side"]], ASOF, 126,
                                    scoring.cost_profile_from_doc(d["cost"]), d["sigma1"])
        assert o["status"] == "resolved"
        assert o["excess"] == pytest.approx(f["realized_excess"], abs=1e-12)
        matched += 1
    assert matched > 0


def test_resolved_rewards_never_change_when_more_history_arrives(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    held = [b for b in world if b["session"] <= dt.datetime(2025, 5, 15, tzinfo=UTC)]
    db.bars.insert_many(held)
    scoring.resolve_pending(db, LATER)
    before = {d["_id"]: d["rewards"].get("21") for d in db.decision_log.find()}
    assert any(before.values())
    db.bars.insert_many([b for b in world if b["session"] > dt.datetime(2025, 5, 15, tzinfo=UTC)])
    scoring.resolve_pending(db, LATER)
    after = {d["_id"]: d["rewards"].get("21") for d in db.decision_log.find()}
    for k, v in before.items():
        if v:
            assert {s: after[k][s] for s in scoring.ACTIONS} == {s: v[s] for s in scoring.ACTIONS}   # resolved once


def test_marks_value_open_recommendations_daily(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    db.bars.insert_many(world)
    out = scoring.mark_open(db, LATER)
    assert out["marked"] == db.decision_log.count_documents({"source": "live"})
    m = db.decision_log.find_one({"symbol": "NVDA"})["mark"]
    assert m["abstain"]["reward"] == -1.0
    for side in ("long", "short"):
        assert -1 < m[side]["reward"] < 1 and m[side]["session"] <= "2025-06-02"


def test_ledger_accumulates_per_recommender(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    db.bars.insert_many(world)
    scoring.resolve_pending(db, LATER)
    rows = {r["recommender"]: r for r in scoring.ledger(db, "21")}
    assert "site" in rows and any(k.startswith("signal:") for k in rows)
    assert not any(k.startswith("paper:") for k in rows)                # actual orders are their own population
    # recompute one recommender by hand from the log
    rec = next(k for k in rows if k.startswith("signal:"))
    vals = [scoring.recommender_reward(d, rec, "21") for d in db.decision_log.find()]
    vals = [v for v in vals if v is not None]
    assert rows[rec]["n"] == len(vals) and rows[rec]["total"] == pytest.approx(sum(vals))
    assert rows[rec]["verdict"] == "undetermined"          # one session is far too little evidence
    acts = [d["recommenders"][rec] for d in db.decision_log.find() if scoring.recommender_reward(d, rec, "21") is not None]
    assert rows[rec]["abstain_share"] == pytest.approx(acts.count("abstain") / len(acts))


def test_paper_orders_are_scored_on_their_actual_fills(db, world):  # noqa: F811
    broker.create_paper_account(db, account_id="base", name="Baseline", starting_cash=100_000.0,
                                risk_profile="default@1", policy=baseline.POLICY_ID, now=EVENING)
    baseline.run_baseline(db, "base", EVENING)
    assert scoring.score_paper_orders(db, EVENING)["scored"] == 0          # nothing closed yet
    db.bars.insert_many(world)
    broker.process_account(db, "base", LATER)
    closed = db.orders.count_documents({"status": {"$in": ["closed", "not_filled"]}})
    assert closed > 0
    assert scoring.score_paper_orders(db, LATER) == {"scored": 0, "skipped": closed}   # no logged context yet
    scoring.log_live_decisions(db, EVENING)
    out = scoring.score_paper_orders(db, LATER)
    assert out["scored"] == closed and scoring.score_paper_orders(db, LATER)["scored"] == 0
    from stocks_service.paper.report import _closed
    booked = sorted(_closed(db, "base"))                                  # what the account actually booked
    assert sorted(p["net_return"] for p in db.paper_rewards.find({"result": {"$ne": "not_filled"}})) == pytest.approx(booked)
    for p in db.paper_rewards.find({"result": {"$ne": "not_filled"}}):
        assert p["recommender"] == "paper:base" and -1 < p["reward"] < 1
        assert p["reward"] == pytest.approx(scoring.squash(scoring.utility(p["excess"], p["mae"], p["sigma"])))
    assert [r["recommender"] for r in scoring.paper_ledger(db)] == ["paper:base"]


# --- replay -------------------------------------------------------------------------------------------

def test_replay_never_reads_the_holdout_and_is_deterministic(db, world):  # noqa: F811
    hw = scoring.__dict__  # noqa: F841
    from stocks_service.research.protocol import holdout_window
    start, _ = holdout_window(db)
    with pytest.raises(scoring.ScoringError, match="nothing to replay"):
        scoring.replay(db, start=start, end=None, now=EVENING, log=None)
    out = scoring.replay(db, start=dt.date(2024, 8, 1), end=dt.date(2025, 3, 1), now=EVENING, log=None,
                         symbols=["NVDA", "SPY"])
    assert out["window"][1] < start.isoformat()                                       # clipped before the holdout
    asofs = db.decision_log.distinct("asof", {"source": "replay"})
    assert asofs and max(asofs) < start.isoformat()
    doc = db.decision_log.find_one({"source": "replay", "symbol": "NVDA", "asof": "2024-08-01"})
    assert "site" not in doc["recommenders"] and "base_rate" not in doc["recommenders"]   # in-sample, so not replayed
    # Its 6-month window (resolves 2025-02) reaches the holdout (from 2024-11-18): excluded, never resolved.
    assert doc["rewards"]["126"]["status"] == "excluded" and "126" not in doc["pending"]
    for d in db.decision_log.find({"source": "replay"}):
        for hz, r in d["rewards"].items():
            if r.get("status") != "excluded":
                exits = [r[s].get("exit_session") for s in ("long", "short") if s in r and r[s].get("exit_session")]
                assert all(e < start.isoformat() for e in exits), (d["_id"], hz)   # outcomes end before the holdout
            else:
                assert d["due"][hz] >= start.isoformat()
    first = {d["_id"]: d["rewards"] for d in db.decision_log.find({"source": "replay"})}
    db.decision_log.delete_many({"source": "replay"})
    scoring.replay(db, start=dt.date(2024, 8, 1), end=dt.date(2025, 3, 1), now=EVENING, log=None, symbols=["NVDA", "SPY"])
    again = {d["_id"]: d["rewards"] for d in db.decision_log.find({"source": "replay"})}
    strip = lambda r: {h: {a: v for a, v in x.items() if a != "resolved_at"} for h, x in r.items()}   # noqa: E731
    assert {k: strip(v) for k, v in first.items()} == {k: strip(v) for k, v in again.items()}


def test_replay_decisions_equal_live_decisions(db, world):  # noqa: F811
    """The replayed strategy calls for the outlook's session equal the live ones (same point-in-time code)."""
    scoring.log_live_decisions(db, EVENING)
    live = db.decision_log.find_one({"symbol": "NVDA"})
    from stocks_service.research.protocol import load_universe
    from stocks_service.strategies import all_specs
    from stocks_service.strategies.runner import decide
    uni, _ = load_universe(db)
    view = uni["NVDA"].view_at(ASOF)
    replayed = {s.key: {"direction": decide(view, s).direction, "strength": decide(view, s).strength} for s in all_specs()}
    assert replayed == live["calls"]
    assert scoring.learner_context(uni["NVDA"], ASOF) == live["context"]      # incl. market structure


def test_scoring_is_a_timed_tick_step():
    from stocks_service import ops
    assert list(ops.STEPS)[-1] == "scoring"


# --- review fixes -------------------------------------------------------------------------------------

def test_live_and_replayed_records_never_collide(db, world):  # noqa: F811
    from stocks_service.research.protocol import holdout_window
    hs, _ = holdout_window(db)
    # the outlook's session is after the holdout start, so replay cannot reach it; use a direct collision
    # check on the ids instead: same session and ticker, different sources, different documents
    assert scoring._doc_id("live", "2024-08-01", "NVDA") != scoring._doc_id("replay", "2024-08-01", "NVDA")
    scoring.replay(db, start=dt.date(2024, 8, 1), end=dt.date(2024, 8, 2), now=EVENING, log=None, symbols=["NVDA"])
    db.decision_log.insert_one({**db.decision_log.find_one({"source": "replay"}), "_id": "live:2024-08-01:NVDA",
                                "source": "live"})
    assert db.decision_log.count_documents({"asof": "2024-08-01", "symbol": "NVDA"}) == 2
    assert hs.isoformat() > "2024-08-01"


def test_a_late_ticker_is_logged_from_the_rebuilt_outlook(db, world):  # noqa: F811
    run = db.outlook_runs.find_one(sort=[("created_at", -1)])
    late = "INTC"
    first = {**run, "_id": None}
    first.pop("_id")
    first["rows"] = [r for r in run["rows"] if r["symbol"] != late]
    first["created_at"] = EVENING - dt.timedelta(minutes=30)
    db.outlook_runs.delete_many({})
    db.outlook_runs.insert_one(first)
    scoring.log_live_decisions(db, EVENING)
    assert late not in db.decision_log.distinct("symbol")
    before = {d["_id"]: d["created_at"] for d in db.decision_log.find()}
    rebuilt = {**run}
    rebuilt.pop("_id")
    db.outlook_runs.insert_one(rebuilt)                                   # the session rebuilt with INTC's close
    out = scoring.log_live_decisions(db, EVENING + dt.timedelta(hours=1))
    assert out["logged"] == 1 and late in db.decision_log.distinct("symbol")
    assert {d["_id"]: d["created_at"] for d in db.decision_log.find({"symbol": {"$ne": late}})} == before   # immutable


def test_the_logged_pick_is_what_was_published_after_a_pause(db, world):  # noqa: F811
    """A row sourced from a strategy that is paused before logging is logged as the website shows it:
    with the strategy's estimate withheld (base rate or nothing), not the stale signal estimate."""
    run = db.outlook_runs.find_one(sort=[("created_at", -1)])
    row = next(r for r in run["rows"] if r["symbol"] == "NVDA" and r["side"] == "long")
    i = run["rows"].index(row)
    est = {**(row.get("estimate") or row["base_rate"]), "mean_excess": 0.2, "p_win": 0.9}
    db.outlook_runs.update_one({"_id": run["_id"]}, {"$set": {f"rows.{i}.source": "signal:macd@1", f"rows.{i}.grade": "B",
                                                              f"rows.{i}.estimate": est,
                                                              f"rows.{i}.exp_excess_6m": 0.2}})
    db.strategy_versions.update_one({"_id": "macd@1"}, {"$set": {"status": "paused"}}, upsert=True)
    scoring.log_live_decisions(db, EVENING)
    doc = db.decision_log.find_one({"symbol": "NVDA", "source": "live"})
    assert doc["site"]["source"] != "signal:macd@1" and doc["site"].get("p_win") != 0.9
    assert doc["status_snapshot_at"] == EVENING


def test_a_data_gap_stays_pending_until_the_bar_arrives(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    missing = dt.datetime(2025, 4, 1, tzinfo=UTC)          # the entry session itself: every plan needs it
    db.bars.insert_many([b for b in world if not (b["symbol"] == "NVDA" and b["session"] == missing)])
    out = scoring.resolve_pending(db, LATER)
    assert out["data_gaps"] >= 1
    nvda = db.decision_log.find_one({"symbol": "NVDA"})
    assert "21" in nvda["gaps"] and "21" in nvda["pending"] and "21" not in nvda["rewards"]
    db.bars.insert_many([b for b in world if b["symbol"] == "NVDA" and b["session"] == missing])
    scoring.resolve_pending(db, LATER)
    nvda = db.decision_log.find_one({"symbol": "NVDA"})
    assert "21" in nvda["rewards"] and "21" not in nvda.get("gaps", {}) and "21" not in nvda["pending"]


def test_marks_recompute_only_when_prices_change_and_include_costs(db, world):  # noqa: F811
    scoring.log_live_decisions(db, EVENING)
    db.bars.insert_many([b for b in world if b["session"] <= dt.datetime(2025, 4, 15, tzinfo=UTC)])
    first = scoring.mark_open(db, LATER)
    assert first["marked"] > 0
    assert scoring.mark_open(db, LATER) == {"marked": 0, "unchanged": first["marked"]}
    db.bars.insert_many([b for b in world if b["session"] > dt.datetime(2025, 4, 15, tzinfo=UTC)])
    assert scoring.mark_open(db, LATER)["marked"] == first["marked"]
    for d in db.decision_log.find({"source": "live"}):
        for side in scoring.SIDES:
            m = (d.get("mark") or {}).get(side)
            if m and m.get("state") == "open":
                assert m["includes_estimated_exit_costs"] and m["elapsed"] >= 1


def test_replay_matches_live_eligibility_and_takes_new_strategies(db, world):  # noqa: F811
    from stocks_service.strategies import all_specs
    scoring.replay(db, start=dt.date(2024, 8, 1), end=dt.date(2024, 9, 3), now=EVENING, log=None, symbols=["NVDA"])
    specs = {s.key: s for s in all_specs()}
    for d in db.decision_log.find({"source": "replay"}):
        assert set(d["calls"]) <= set(specs)                                # only eligible strategies decided
    # a strategy registered after the replay: drop one strategy's calls, replay again -> its calls come back,
    # and the stored rewards (full information) are untouched
    key = next(iter(specs))
    before = {d["_id"]: d["rewards"] for d in db.decision_log.find({"source": "replay"})}
    db.decision_log.update_many({"source": "replay"}, {"$unset": {f"calls.{key}": "", f"recommenders.signal:{key}": ""}})
    scoring.replay(db, start=dt.date(2024, 8, 1), end=dt.date(2024, 9, 3), now=EVENING, log=None, symbols=["NVDA"])
    for d in db.decision_log.find({"source": "replay"}):
        assert key in d["calls"] and f"signal:{key}" in d["recommenders"]
        assert d["rewards"] == before[d["_id"]]


def test_score_endpoints_over_http(db, world):  # noqa: F811
    from fastapi.testclient import TestClient
    from stocks_service.api.app import create_app
    from stocks_service.settings import Settings
    scoring.log_live_decisions(db, EVENING)
    db.bars.insert_many(world)
    scoring.resolve_pending(db, LATER)
    with TestClient(create_app(Settings(mongo_url="x", api_keys="k"), db=db)) as c:
        h = {"X-API-Key": "k"}
        for hz in (21, 63, 126):
            r = c.get(f"/api/v1/scores/ledger?horizon={hz}", headers=h)
            assert r.status_code == 200 and r.json()["horizon"] == hz
        assert any(x["recommender"] == "site" for x in c.get("/api/v1/scores/ledger?horizon=21", headers=h).json()["recommenders"])
        assert c.get("/api/v1/scores/ledger?horizon=5", headers=h).status_code == 422
        assert c.get("/api/v1/scores/ledger?horizon=21&source=live", headers=h).status_code == 200
        rows = c.get("/api/v1/scores/NVDA", headers=h).json()
        assert rows and rows[0]["symbol"] == "NVDA" and "rewards" in rows[0] and "cost" not in rows[0]
        assert c.get("/api/v1/scores/ZZZZ", headers=h).status_code == 404
        assert c.get("/api/v1/scores/ledger?horizon=21").status_code == 401
