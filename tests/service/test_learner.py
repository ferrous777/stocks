"""The recommendation learner: accumulation, determinism, ratings in the outlook, proof, drift, fallback.

Controlled decision logs (known right answers) test the learning rules; the recorded real-market world
of ``test_paper`` tests the end-to-end path (replay -> learn -> outlook ratings -> MCP)."""

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient

from stocks_service import learner, scoring
from stocks_service.api.app import create_app
from stocks_service.outlook import build
from stocks_service.settings import Settings

from .test_paper import EVENING, world  # noqa: F401  (fixture)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 1, 5, 23, 0, tzinfo=UTC)


def _doc(i: int, macd: str, rewards: dict, asof: str | None = None, source: str = "replay") -> dict:
    """A logged decision whose only context is one strategy call; rewards given for all actions."""
    asof = asof or (dt.date(2020, 1, 1) + dt.timedelta(days=i)).isoformat()
    calls = {"macd@1": {"direction": macd, "strength": 1.0}, "ensemble@1": {"direction": "hold", "strength": 0.0}}
    resolved = {a: {"status": "resolved", "reward": r} for a, r in rewards.items()}
    return {"_id": f"{asof}:T{i}", "asof": asof, "symbol": f"T{i}", "source": source, "calls": calls, "context": {},
            "plans": {"long": {}, "short": {}}, "recommenders": {"signal:macd@1": scoring.strategy_action(macd)},
            "due": {h: asof for h in learner.HORIZONS}, "pending": [], "context_version": scoring.CONTEXT_VERSION,
            "rewards": {h: dict(resolved) for h in learner.HORIZONS}}


def _teach(db, n=420):
    """macd long -> long pays +0.5, short -0.5; macd short -> the reverse. Abstain is always -1."""
    docs = []
    for i in range(n):
        d = "long" if i % 2 == 0 else "short"
        good = 0.5
        docs.append(_doc(i, d, {"long": good if d == "long" else -good, "short": -good if d == "long" else good,
                                "abstain": -1.0}))
    db.decision_log.insert_many(docs)


def test_features_are_point_in_time_fields_only():
    doc = {"calls": {"macd@1": {"direction": "short", "strength": 0.5}, "x@1": {"direction": "hold", "strength": 0}},
           "context": {"atr_pct": 0.02, "regime": "trending/high_vol", "adx14": 30.0, "ret_21": None},
           "paper_recent": 0.2, "estimates": {"long": {"exp_excess_6m": 0.04, "p_win": 0.6}}}
    c = learner.context_namespace(doc)
    assert c == {"bias": 1.0, "s_macd_1": -0.5, "atr_pct": pytest.approx(0.4), "adx14": pytest.approx(0.6),
                 "regime_trending_high_vol": 1.0, "paper_recent": 0.2}          # holds and missing values are absent
    assert learner.action_namespace(doc, "long") == {"act_long": 1.0, "est_exp_excess_6m": pytest.approx(0.2),
                                                     "est_p_win": 0.6}
    assert learner.action_namespace(doc, "short") == {"act_short": 1.0}       # no estimate for this side


def test_weights_accumulate_toward_what_the_market_rewarded(db):
    _teach(db)
    out = learner.update(db, NOW)
    assert out["learned"] == 3 * 420 and out["version"] == 1
    assert learner.update(db, NOW)["learned"] == 0                            # each reward is learned once
    assert db.decision_log.count_documents({learner._learned_field(): {"$all": list(learner.HORIZONS)}}) == 420
    st = learner.latest_state(db)
    assert st["trained"] == {h: 420 for h in learner.HORIZONS}
    w = st["weights"]["macd@1"]
    assert w["long"]["long"] > 0.3 and w["long"]["short"] < -0.3              # its long calls are rewarded on long
    assert w["short"]["short"] > 0.3 and w["short"]["long"] < -0.3
    models, state = learner.load_models(db)
    try:
        r = learner.rate(models, state, {**_doc(9999, "long", {}), "_id": "probe"})
    finally:
        models.close()
    assert r["status"] == "rated" and r["action"] == "long"
    assert r["sides"]["long"]["score"] > 0.3 > r["sides"]["short"]["score"]
    assert r["sides"]["long"]["conviction"] >= 75 and r["sides"]["long"]["grade"] == "A"
    assert r["sides"]["short"]["grade"] == "D"
    top = r["sides"]["long"]["contributions"][0]
    assert top["feature"] == "macd@1" and top["effect"] > 0.3                # the reason is the macd call


def test_learning_is_deterministic_and_resumable(db, mongo_client):
    _teach(db, 400)
    learner.update(db, NOW)
    once = learner.latest_state(db)
    other = mongo_client[db.name + "_b"]
    try:
        _teach(other, 200)
        learner.update(other, NOW)
        other.decision_log.insert_many([d for d in db.decision_log.find({"_id": {"$nin": other.decision_log.distinct("_id")}},
                                                                        {"learned_by": 0})])
        learner.update(other, NOW)                                             # two steps instead of one
        twice = learner.latest_state(other)
        probe = {**_doc(5000, "short", {}), "_id": "probe"}
        m1, _ = learner.load_models(db, once)
        m2, _ = learner.load_models(other, twice)
        try:
            for h in learner.HORIZONS:
                for a in scoring.ACTIONS:
                    assert m1.predict(probe, h, a) == pytest.approx(m2.predict(probe, h, a), abs=1e-6)
        finally:
            m1.close()
            m2.close()
    finally:
        mongo_client.drop_database(other.name)


def test_no_ratings_until_enough_outcomes(db):
    _teach(db, 100)
    learner.update(db, NOW)
    models, state = learner.load_models(db)
    try:
        r = learner.rate(models, state, {**_doc(1, "long", {}), "_id": "p"})
    finally:
        models.close()
    assert r["status"] == "insufficient" and "300" in r["reason"]


# --- proof, fallback, drift ---------------------------------------------------------------------------

def _live(db, n_days: int, per_day: int, learned_reward: float, ensemble_reward: float, start=dt.date(2026, 1, 2)):
    docs = []
    d = start
    for i in range(n_days):
        for j in range(per_day):
            asof = d.isoformat()
            rewards = {"long": {"status": "resolved", "reward": learned_reward + 0.01 * ((i + j) % 3 - 1)},
                       "short": {"status": "resolved", "reward": ensemble_reward + 0.01 * ((i * j) % 3 - 1)},
                       "abstain": {"status": "resolved", "reward": -1.0}}
            docs.append({"_id": f"{asof}:S{j}", "asof": asof, "symbol": f"S{j}", "source": "live",
                         "learner_profile": learner.PROFILE.key,
                         "recommenders": {"learned": "long", "signal:ensemble@1": "short"},
                         "rewards": {h: rewards for h in learner.HORIZONS}, "pending": [],
                         "learned_by": {learner._learned_field().split(".", 1)[1]: list(learner.HORIZONS)}})
        d += dt.timedelta(days=1)
    db.decision_log.insert_many(docs)


def test_proof_needs_enough_live_evidence(db):
    _live(db, 20, 5, 0.3, 0.0)
    ev = learner.evaluate(db, NOW)
    assert ev["status"] == "unproven" and all(r["status"] == "unproven" for r in ev["horizons"].values())


def test_every_horizon_can_be_disproven(db):
    _live(db, 300, 5, -0.3, 0.0)
    ev = learner.evaluate(db, NOW)
    assert {h: ev["horizons"][h]["status"] for h in learner.HORIZONS} == {h: "disproven" for h in learner.HORIZONS}
    assert ev["horizons"]["126"]["disproof_window"] == 252 and ev["horizons"]["21"]["disproof_window"] == 126


def test_recent_disproof_overrides_an_old_proof(db):
    _live(db, 600, 5, 0.3, 0.0)                                                  # a long good stretch...
    _live(db, 260, 5, -0.3, 0.0, start=dt.date(2026, 1, 2) + dt.timedelta(days=600))   # ...then it fails
    ev = learner.evaluate(db, NOW)
    h = ev["horizons"]["21"]
    assert h["ci"][0] > 0 and h["recent_ci"][1] < 0                               # cumulatively good, recently bad
    assert h["status"] == "disproven" and ev["status"] == "fallback"


def test_proven_when_it_beats_the_ensemble_and_fallback_when_it_loses(db):
    _live(db, 300, 5, 0.3, 0.0)
    ev = learner.evaluate(db, NOW)
    assert ev["horizons"]["21"]["status"] == "proven" and ev["status"] == "proven"
    assert ev["horizons"]["21"]["ci"][0] > 0
    assert db.notifications.find_one({"type": "learner_proven"})
    db.decision_log.delete_many({})
    _live(db, 300, 5, -0.3, 0.0)
    ev = learner.evaluate(db, NOW + dt.timedelta(days=1))
    assert ev["status"] == "fallback" and learner.current_status(db) == "fallback"
    assert db.notifications.find_one({"type": "learner_fallback"})


def _drift_docs(db, start: int, n: int, err_fn, t0=dt.datetime(2026, 2, 1, tzinfo=UTC)):
    docs = []
    for i in range(start, start + n):
        asof = (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat()
        docs.append({"_id": f"{asof}:Z", "asof": asof, "symbol": "Z", "source": "live", "learner_profile": learner.PROFILE.key,
                     "recommenders": {"learned": "long"}, "learned_prediction": 0.1,
                     "rewards": {"21": {"long": {"status": "resolved", "reward": 0.1 + err_fn(i)},
                                        "resolved_at": t0 + dt.timedelta(hours=i)}}, "pending": []})
    db.decision_log.insert_many(docs)


def test_drift_doubles_new_rewards_and_needs_new_evidence_to_fire_again(db):
    _drift_docs(db, 0, 80, lambda i: 0.05 if i < 40 else 0.9)                 # predictions go badly wrong
    out = learner.detect_drift(db, NOW)
    assert out["status"] == "drift"
    ev = db.learner_events.find_one({"type": "drift"})
    assert ev and ev["until"] > NOW and learner._boost(db, NOW) == 2.0
    assert learner._boost(db, ev["until"] + dt.timedelta(minutes=1)) == 1.0
    later = ev["until"] + dt.timedelta(days=1)                                   # boost expired, no new rewards
    assert learner.detect_drift(db, later)["consumed"] == 0
    assert db.learner_events.count_documents({}) == 1                            # the same evidence never re-fires
    _drift_docs(db, 200, 40, lambda i: 0.05)                                     # new, accurate evidence: stable
    assert learner.detect_drift(db, later)["status"] in ("stable", "insufficient")
    assert db.learner_events.count_documents({}) == 1


# --- end to end on real data ---------------------------------------------------------------------------

def _settings():
    return Settings(mongo_url="x", api_keys="k", admin_password="pw", session_secret="s" * 40)


def test_outlook_rows_carry_ratings_end_to_end(db, world, monkeypatch):  # noqa: F811
    o = build.latest_outlook(db)
    assert all(r["rating"]["status"] == "insufficient" for r in o["rows"] if r.get("plan"))   # nothing learned yet
    scoring.replay(db, start=dt.date(2023, 1, 3), end=None, now=EVENING, log=None, symbols=["NVDA", "SPY", "QQQ"])
    monkeypatch.setattr(learner, "MIN_TRAIN", 100)
    up = learner.update(db, EVENING)
    assert up["learned"] > 0 and up["trained"]["21"] >= 100
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    rated = [r for r in o["rows"] if r["rating"]["status"] == "unproven"]
    assert rated and o["learner_state"] == learner.latest_state(db)["_id"]
    for r in rated:
        rt = r["rating"]
        assert rt["grade"] in "ABCD" and 0 <= rt["conviction"] <= 100 and rt["reasons"]
        assert r["grade"] in build.GRADE_ORDER                                 # the evidence grade is kept as is
    scores = [r["rating"]["score"] for r in o["rows"] if r["rating"]["status"] == "unproven"]
    assert scores == sorted(scores, reverse=True)                               # ranked by the rating
    # the live log records the learned pick and its 21-session prediction (for the proof test and drift)
    scoring.log_live_decisions(db, EVENING + dt.timedelta(minutes=6))
    doc = db.decision_log.find_one({"source": "live", "symbol": rated[0]["symbol"], "asof": o["asof"]})
    assert doc["recommenders"]["learned"] in scoring.ACTIONS and "learned_prediction" in doc
    assert "estimates" in doc
    # MCP: get_outlook carries the rating; get_recommendation explains it; get_scoreboard summarises
    with TestClient(create_app(_settings(), db=db), base_url="https://testserver") as c:
        H = {"Authorization": "Bearer k", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        idn = {"agent_id": "t", "model_id": "unknown", "prompt_version": "v1"}

        def call(name, **args):
            r = c.post("/mcp/", headers=H, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                                 "params": {"name": name, "arguments": {**idn, **args}}}))
            res = r.json()["result"]
            assert not res.get("isError"), res
            return json.loads(res["content"][0]["text"])
        rows = call("get_outlook", limit=200)["rows"]
        assert any((x.get("rating") or {}).get("status") == "unproven" for x in rows)
        rec = call("get_recommendation", symbol=rated[0]["symbol"], side=rated[0]["side"])
        assert rec["prediction"]["contributions"] and rec["learner"]["status"] == "unproven"
        board = call("get_scoreboard", horizon=21)
        assert board["all"] and board["learner"]["trained"]["21"] >= 100 and "paper_orders" in board
        # the website shows the rating that now orders the rows, marked unproven
        c.post("/login", data={"password": "pw"})
        page = c.get("/outlook").text
        top = rated[0]["rating"]
        assert f'{top["grade"]} · {top["conviction"]}' in page and ">unproven<" in page
        assert 'data-label="Rating" data-key' in page                           # the headline on phone cards


def test_a_learner_failure_never_blocks_the_outlook(db, world, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("model store unreachable")
    monkeypatch.setattr(learner, "rate_outlook", boom)
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    assert o["rows"] and all(r["rating"]["status"] == "error" and "model store unreachable" in r["rating"]["reason"]
                             for r in o["rows"])


def test_a_cached_outlook_follows_the_current_learner_status(db, world, monkeypatch):  # noqa: F811
    scoring.replay(db, start=dt.date(2023, 1, 3), end=None, now=EVENING, log=None, symbols=["NVDA", "SPY"])
    monkeypatch.setattr(learner, "MIN_TRAIN", 100)
    learner.update(db, EVENING)
    built = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    assert any(r["rating"]["status"] == "unproven" for r in built["rows"])
    served = build.latest_outlook(db)
    assert isinstance(served["learner_state"], str)                                 # JSON-safe
    json.dumps(served, default=str)
    with TestClient(create_app(_settings(), db=db)) as c:
        assert c.get("/api/v1/outlook", headers={"X-API-Key": "k"}).status_code == 200
    db.learner_evaluations.insert_one({"created_at": EVENING + dt.timedelta(hours=1), "status": "fallback", "horizons": {},
                                       "profile": learner.PROFILE.key})
    served = build.latest_outlook(db)                                              # same cached build, no rebuild
    assert {r["rating"]["status"] for r in served["rows"] if r.get("plan")} == {"fallback"}
    stored = db.outlook_runs.find_one({"_id": built["_id"]})
    assert any(r["rating"]["status"] == "unproven" for r in stored["rows"])        # the immutable record is kept
    db.learner_evaluations.insert_one({"created_at": EVENING + dt.timedelta(hours=2), "status": "proven", "horizons": {},
                                       "profile": learner.PROFILE.key})
    assert any(r["rating"]["status"] == "proven" for r in build.latest_outlook(db)["rows"])


def test_the_log_keeps_the_inputs_the_learner_actually_saw(db, world, monkeypatch):  # noqa: F811
    scoring.replay(db, start=dt.date(2023, 1, 3), end=None, now=EVENING, log=None, symbols=["NVDA", "SPY"])
    monkeypatch.setattr(learner, "MIN_TRAIN", 100)
    learner.update(db, EVENING)
    built = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    for v in db.strategy_versions.find():                                          # a pause between build and logging
        db.strategy_versions.update_one({"_id": v["_id"]}, {"$set": {"status": "paused"}})
    scoring.log_live_decisions(db, EVENING + dt.timedelta(minutes=6))
    for sym, inp in built["learner_inputs"].items():
        doc = db.decision_log.find_one({"source": "live", "symbol": sym})
        if doc:
            assert doc["estimates"] == (inp["estimates"] or {}) and doc["context"] == inp["context"]
            assert doc["paper_recent"] == inp["paper_recent"]


def test_a_paper_lookup_failure_never_blocks_the_outlook(db, world, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("paper rewards unreachable")
    monkeypatch.setattr(learner, "_paper_recent", boom)
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    assert o["rows"] and all(r["rating"]["status"] == "error" for r in o["rows"])


def test_fallback_suspends_ratings_in_the_outlook(db, world, monkeypatch):  # noqa: F811
    scoring.replay(db, start=dt.date(2023, 1, 3), end=None, now=EVENING, log=None, symbols=["NVDA", "SPY"])
    monkeypatch.setattr(learner, "MIN_TRAIN", 100)
    learner.update(db, EVENING)
    db.learner_evaluations.insert_one({"created_at": EVENING, "status": "fallback", "horizons": {},
                                       "profile": learner.PROFILE.key})
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    assert {r["rating"]["status"] for r in o["rows"] if r.get("plan")} == {"fallback"}


# --- market structure feeds the learner (structure.features) -----------------------------------------------

def test_structure_features_enter_the_learner_context():
    doc = {"calls": {}, "context": {"ms_trend_daily": -1.0, "ms_support_atr": 0.4, "ms_reg63_r2": None, "atr_pct": 0.02}}
    c = learner.context_namespace(doc)
    assert c["ms_trend_daily"] == -1.0 and c["ms_support_atr"] == 0.4 and "ms_reg63_r2" not in c


def test_learner_learns_what_market_structure_was_worth(db):
    """TEST-ONLY decision log: when the daily structure is up, long paid; when down, short paid; strategies
    say nothing. Gradient descent must put the weight on the structure feature."""
    docs = []
    for i in range(420):
        up = i % 2 == 0
        d = _doc(i, "hold", {"long": 0.5 if up else -0.5, "short": -0.5 if up else 0.5, "abstain": -1.0})
        d["context"] = {"ms_trend_daily": 1.0 if up else -1.0, "ms_support_atr": 0.2}
        docs.append(d)
    db.decision_log.insert_many(docs)
    learner.update(db, NOW)
    sw = learner.latest_state(db)["structure_weights"]
    from stocks_service.structure import FEATURE_LABELS
    assert set(sw) == set(FEATURE_LABELS)
    assert sw["ms_trend_daily"]["long"] > 0.3 and sw["ms_trend_daily"]["short"] < -0.3     # up -> long pays
    assert abs(sw["ms_trend_monthly"]["long"]) < 1e-9                                     # never seen: no weight
    models, state = learner.load_models(db)
    try:
        probe = {**_doc(9999, "hold", {}), "_id": "probe", "context": {"ms_trend_daily": -1.0}}
        r = learner.rate(models, state, probe)
    finally:
        models.close()
    assert r["action"] == "short"
    top = r["sides"]["short"]["contributions"][0]
    assert top["feature"] == "ms_trend_daily" and top["label"].startswith("daily swing structure")


def test_a_new_learner_version_learns_from_outcomes_an_older_one_consumed(db):
    _teach(db, 400)
    db.decision_log.update_many({}, {"$set": {"learned_by.learner@1": list(learner.HORIZONS)}})   # older version
    assert learner.update(db, NOW)["learned"] == 3 * 400


def test_live_replay_and_outlook_share_one_context_with_structure(db, world):  # noqa: F811
    from stocks_service.research.series import SymbolSeries
    s = SymbolSeries.from_db(db, "NVDA")
    d = s.sessions[-1]
    ctx = scoring.learner_context(s, d)
    assert {"atr_pct", "adx14"} <= set(ctx)
    ms = {k: v for k, v in ctx.items() if k.startswith("ms_")}
    from stocks_service.structure import FEATURE_LABELS
    assert ms and set(ms) <= set(FEATURE_LABELS) and all(-2 <= v <= 2 for v in ms.values())
    assert "ms_trend_daily" in ms and "ms_reg63_change" in ms
    # point-in-time: the context for an earlier day is unchanged when every later bar is deleted
    early = s.sessions[-30]
    before = scoring.learner_context(s, early)
    later = list(db.bars.find({"symbol": "NVDA", "session": {"$gt": dt.datetime.combine(early, dt.time(), UTC)}}))
    db.bars.delete_many({"_id": {"$in": [b["_id"] for b in later]}})
    assert scoring.learner_context(SymbolSeries.from_db(db, "NVDA"), early) == before
    db.bars.insert_many(later)
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    run = db.outlook_runs.find_one({"run_id": o["run_id"]}) if o.get("run_id") else db.outlook_runs.find_one(sort=[("created_at", -1)])
    assert any(k.startswith("ms_") for k in run["learner_inputs"]["NVDA"]["context"])



def test_a_new_learner_version_does_not_inherit_the_old_proof(db):
    """learner@1's live picks and its "proven" evaluation must not make learner@2 proven (or suspended)."""
    db.learner_evaluations.insert_one({"created_at": NOW, "profile": "learner@1", "status": "proven", "horizons": {}})
    assert learner.current_status(db) == "unproven"
    docs = []
    for i in range(80):
        asof = (dt.date(2025, 1, 1) + dt.timedelta(days=i)).isoformat()
        for j in range(5):
            r = {"long": {"status": "resolved", "reward": 0.5}, "short": {"status": "resolved", "reward": -0.5},
                 "abstain": {"status": "resolved", "reward": -1.0}}
            docs.append({"_id": f"{asof}:O{j}", "asof": asof, "symbol": f"O{j}", "source": "live",
                         "learner_profile": "learner@1", "recommenders": {"learned": "long", "signal:ensemble@1": "short"},
                         "rewards": {h: r for h in learner.HORIZONS}, "pending": []})
    db.decision_log.insert_many(docs)
    ev = learner.evaluate(db, NOW)
    assert ev["profile"] == learner.PROFILE.key and ev["status"] == "unproven"
    assert all(r["records"] == 0 for r in ev["horizons"].values())


def test_replayed_records_are_refreshed_to_the_current_inputs_before_learning(db, world):  # noqa: F811
    """Old replay records (no market-structure inputs) are not learned from; re-running replay recomputes their
    point-in-time context, keeps their rewards, and then they are learned."""
    scoring.replay(db, start=dt.date(2023, 1, 3), end=dt.date(2023, 6, 30), now=EVENING, log=None, symbols=["NVDA"])
    ids = [d["_id"] for d in db.decision_log.find({"source": scoring.REPLAY, "rewards.21.abstain.status": "resolved"})]
    assert ids
    before = {d["_id"]: d["rewards"] for d in db.decision_log.find({"_id": {"$in": ids}})}
    for d in db.decision_log.find({"_id": {"$in": ids}}):          # make them look like pre-upgrade records
        old = {k: v for k, v in d["context"].items() if not k.startswith("ms_")}
        db.decision_log.update_one({"_id": d["_id"]}, {"$set": {"context": old}, "$unset": {"context_version": ""}})
    assert learner.update(db, EVENING)["learned"] == 0
    scoring.replay(db, start=dt.date(2023, 1, 3), end=dt.date(2023, 6, 30), now=EVENING, log=None, symbols=["NVDA"])
    after = {d["_id"]: d for d in db.decision_log.find({"_id": {"$in": ids}})}
    assert all(any(k.startswith("ms_") for k in d["context"]) for d in after.values())
    assert all(d["context_version"] == scoring.CONTEXT_VERSION for d in after.values())
    assert {k: d["rewards"] for k, d in after.items()} == before                        # rewards untouched
    assert learner.update(db, EVENING)["learned"] > 0
