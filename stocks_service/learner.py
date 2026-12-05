"""Self-improving recommendation learner (``learner@1``, pre-registered; nothing here is tuned on results).

Production reference: the Microsoft Decision Service / Azure Personalizer loop (log -> join -> learn ->
deploy) on Vowpal Wabbit. ``scoring`` logs each recommendation's context and joins its rewards; this
module learns from them and deploys ratings into the outlook.

Model. The market reveals every action's reward (``scoring``: full information), so for each horizon
h in {21, 63, 126} a VW linear regression learns ``reward(context, action)`` from all three actions of
every resolved decision -- the model VW's cost-sensitive ``csoaa_ldf`` reduction builds, fitted
directly (that reduction is unreliable in the macOS wheel). Features: the context namespace ``c``
(each strategy's signed call x strength, market regime and volatility, trailing paper-account reward),
the action namespace ``a`` (the action and its calibrated estimate when one exists) and their
interactions (``-q ca``). VW's online gradient descent (adaptive, normalized, invariant updates) makes
the weights accumulate with every reward; a constant step size (``--power_t 0``) keeps tracking a
changing market (exponential recency weighting: Sutton & Barto, "tracking a nonstationary problem").

Uncertainty. 16 bootstrap members per horizon, each seeing every example with a Poisson(1) importance
weight seeded by (decision, horizon, member) -- online bagging (Oza & Russell 2001; VW's
``--bootstrap``) -- so the members' agreement gives a conviction.

Rating of a side: the blended predicted reward 0.5*r126 + 0.3*r63 + 0.2*r21 over the horizons that
have at least ``MIN_TRAIN`` decisions (weights renormalized), conviction = share of members whose
blended prediction is above 0, grade A >= 0.75, B >= 0.60, C >= 0.50, else D. Ratings are
"unproven" until the proof test (``evaluate``) passes on live data.

Every update is atomic (models, marks and state in one transaction) and every rating names the learner
state that produced it, whose model bytes are stored, so any rating can be replayed exactly.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import os
import tempfile
from dataclasses import dataclass

import numpy as np
from pymongo.database import Database

from . import scoring

HORIZONS = tuple(str(h) for h in scoring.HORIZONS)
BLEND = {"126": 0.5, "63": 0.3, "21": 0.2}
MEMBERS = 16
MIN_TRAIN = 300          # decisions a horizon must have learned from before it contributes to ratings
GRADES = ((0.75, "A"), (0.60, "B"), (0.50, "C"))
BOOST_SESSIONS = 21      # after detected drift, rewards count double for this many sessions


@dataclass(frozen=True)
class LearnerProfile:
    id: str = "learner"
    version: int = 2      # 2: market-structure features (structure.features) in the context
    vw_args: str = "--quiet -q ca -b 18 --power_t 0 -l 0.05 --loss_function squared --save_resume"

    @property
    def key(self) -> str:
        return f"{self.id}@{self.version}"


PROFILE = LearnerProfile()


class LearnerError(RuntimeError):
    pass


# --- features ---------------------------------------------------------------------------------------

def _num(x) -> float | None:
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else float(x)


def _name(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_." else "_" for ch in s)


def context_namespace(doc: dict) -> dict[str, float]:
    """Point-in-time context of one logged decision as VW features (zero/absent features are skipped)."""
    f: dict[str, float] = {"bias": 1.0}
    for key, call in sorted((doc.get("calls") or {}).items()):
        sign = 1.0 if call["direction"] == "long" else -1.0 if call["direction"] == "short" else 0.0
        if sign:
            f[f"s_{_name(key)}"] = sign * max(0.05, float(call["strength"]))   # a call of strength 0 still counts
    ctx = doc.get("context") or {}
    for k, scale in (("atr_pct", 20.0), ("atr_pct_rank", 1.0), ("adx14", 1 / 50), ("ret_21", 5.0),
                     ("ret_63", 2.0), ("vol_21", 1.0)):
        v = _num(ctx.get(k))
        if v is not None:
            f[k] = v * scale
    if ctx.get("regime"):
        f[f"regime_{_name(ctx['regime'])}"] = 1.0
    for k in sorted(ctx):                      # market structure (structure.FEATURE_LABELS), already scaled
        if k.startswith("ms_"):
            v = _num(ctx[k])
            if v is not None:
                f[k] = v
    v = _num(doc.get("paper_recent"))
    if v is not None:
        f["paper_recent"] = v
    return f


def action_namespace(doc: dict, action: str) -> dict[str, float]:
    f = {f"act_{action}": 1.0}
    est = ((doc.get("estimates") or {}).get(action)) if action in scoring.SIDES else None
    if est:
        for k, scale in (("exp_excess_6m", 5.0), ("p_win", 1.0)):
            v = _num(est.get(k))
            if v is not None:
                f[f"est_{k}"] = v * scale
    return f


def _fmt(ns: str, feats: dict[str, float]) -> str:
    return f"|{ns} " + " ".join(f"{k}:{v:.6g}" for k, v in feats.items() if v != 0)


def example(doc: dict, action: str, reward: float | None = None, weight: float = 1.0) -> str:
    head = "" if reward is None else f"{reward:.6f} {weight:.6g} "
    return f"{head}{_fmt('c', context_namespace(doc))} {_fmt('a', action_namespace(doc, action))}"


_P1 = [math.exp(-1) / math.factorial(k) for k in range(12)]
_CDF = np.cumsum(_P1)


def _poisson(doc_id: str, h: str, member: int) -> int:
    """Deterministic Poisson(1) draw for online bagging (inverse CDF of a hash-derived uniform)."""
    u = int.from_bytes(hashlib.sha256(f"{doc_id}|{h}|{member}".encode()).digest()[:8], "big") / 2 ** 64
    return int(np.searchsorted(_CDF, u, side="right"))


# --- model state --------------------------------------------------------------------------------------

class Models:
    """The 3 x 16 VW workspaces, loaded from (and saved to) bytes."""

    def __init__(self, blobs: dict[str, list[bytes]] | None = None):
        import vowpalwabbit
        self._vw = vowpalwabbit
        self.ws: dict[str, list] = {}
        self._tmp = tempfile.mkdtemp(prefix="learner-")
        for h in HORIZONS:
            self.ws[h] = []
            for m in range(MEMBERS):
                args = f"{PROFILE.vw_args} --random_seed {1000 + m}"
                blob = (blobs or {}).get(h, [None] * MEMBERS)[m]
                if blob:
                    p = os.path.join(self._tmp, f"in-{h}-{m}.vw")
                    with open(p, "wb") as fh:
                        fh.write(blob)
                    args += f" -i {p}"
                self.ws[h].append(vowpalwabbit.Workspace(args))

    def learn(self, doc: dict, h: str, rewards: dict[str, float], boost: float = 1.0) -> None:
        ctx = _fmt("c", context_namespace(doc))                       # built once, reused by every member
        acts = {a: _fmt("a", action_namespace(doc, a)) for a in rewards}
        for m, w in enumerate(self.ws[h]):
            k = _poisson(doc["_id"], h, m)
            if k == 0:
                continue
            for action, r in rewards.items():
                w.learn(f"{r:.6f} {k * boost:.6g} {ctx} {acts[action]}")

    def predict(self, doc: dict, h: str, action: str) -> np.ndarray:
        e = example(doc, action)
        return np.array([w.predict(e) for w in self.ws[h]])

    def blobs(self) -> dict[str, list[bytes]]:
        out = {}
        for h in HORIZONS:
            out[h] = []
            for m, w in enumerate(self.ws[h]):
                p = os.path.join(self._tmp, f"out-{h}-{m}.vw")
                w.save(p)
                with open(p, "rb") as fh:
                    out[h].append(fh.read())
        return out

    def close(self) -> None:
        for ws in self.ws.values():
            for w in ws:
                w.finish()
        for f in os.listdir(self._tmp):
            os.remove(os.path.join(self._tmp, f))
        os.rmdir(self._tmp)


def latest_state(db: Database) -> dict | None:
    return db.learner_states.find_one({"profile": PROFILE.key}, sort=[("version", -1)])


def load_models(db: Database, state: dict | None = None) -> tuple[Models, dict | None]:
    state = state if state is not None else latest_state(db)
    blobs = None
    if state is not None:
        blobs = {h: [db.learner_blobs.find_one({"_id": bid})["data"] for bid in ids] for h, ids in state["blobs"].items()}
    return Models(blobs), state


# --- training -----------------------------------------------------------------------------------------

def _paper_recent(db: Database, symbol: str, asof: str, window: int = 63) -> float | None:
    """Mean reward of this symbol's paper orders that *exited* in the ``window`` sessions before asof."""
    from . import sessions
    d = dt.date.fromisoformat(asof)
    lo = sessions.session_after_n(d, -window) if sessions.is_session(d) else None
    q = {"symbol": symbol, "exit_session": {"$lt": asof}}
    if lo:
        q["exit_session"]["$gte"] = lo.isoformat()
    xs = [p["reward"] for p in db.paper_rewards.find(q, {"reward": 1})]
    return float(np.mean(xs)) if xs else None


def _boost(db: Database, now: dt.datetime) -> float:
    ev = db.learner_events.find_one({"type": "drift", "until": {"$gt": now}, "profile": PROFILE.key})
    return 2.0 if ev else 1.0


def _learned_field() -> str:
    """Per-profile record of which horizons a decision was learned from, so a new learner version learns from
    every outcome on file instead of skipping those an earlier version consumed."""
    return f"learned_by.{PROFILE.key.replace('.', '_')}"


def update(db: Database, now: dt.datetime, limit: int = 200_000) -> dict:
    """Learn from every newly resolved (decision, horizon), in the order the rewards became known."""
    todo = []
    for h in HORIZONS:
        q = {f"rewards.{h}.abstain.status": "resolved", _learned_field(): {"$ne": h},
             # live records keep the frozen snapshot the rating used; replayed ones must carry the current inputs
             "$or": [{"source": scoring.LIVE}, {"context_version": scoring.CONTEXT_VERSION}]}
        for doc in db.decision_log.find(q).sort([(f"due.{h}", 1), ("asof", 1), ("symbol", 1)]).limit(limit):
            rewards = {a: doc["rewards"][h][a]["reward"] for a in scoring.ACTIONS
                       if (doc["rewards"][h].get(a) or {}).get("status") == "resolved"}
            if len(rewards) >= 2:   # the abstain reward and at least one side
                todo.append((doc["due"][h], h, doc, rewards))
    if not todo:
        return {"learned": 0}
    todo.sort(key=lambda t: (t[0], t[2]["asof"], t[2]["symbol"], t[1]))
    models, prev = load_models(db)
    boost = _boost(db, now)
    counts = dict((prev or {}).get("trained", {h: 0 for h in HORIZONS}))
    try:
        for _, h, doc, rewards in todo:
            models.learn(doc, h, rewards, boost)
            counts[h] = counts.get(h, 0) + 1
        blobs = models.blobs()
        weights = algorithm_weights(models)
        sweights = structure_weights(models)
    finally:
        models.close()
    version = ((prev or {}).get("version") or 0) + 1
    marks: dict[str, list[str]] = {}
    for _, h, doc, _ in todo:
        marks.setdefault(h, []).append(doc["_id"])

    def txn(session):
        ids = {}
        for h, bl in blobs.items():
            ids[h] = [db.learner_blobs.insert_one({"data": b, "created_at": now}, session=session).inserted_id
                      for b in bl]
        db.learner_states.insert_one({"profile": PROFILE.key, "version": version, "created_at": now,
                                      "blobs": ids, "trained": counts, "boost": boost,
                                      "learned_now": {h: len(v) for h, v in marks.items()}, "weights": weights,
                                      "structure_weights": sweights},
                                     session=session)
        for h, doc_ids in marks.items():
            db.decision_log.update_many({"_id": {"$in": doc_ids}}, {"$addToSet": {_learned_field(): h}}, session=session)

    with db.client.start_session() as s:
        s.with_transaction(txn)
    _prune(db)
    return {"learned": len(todo), "version": version, "trained": counts}


def _prune(db: Database, keep: int = 60) -> None:
    """Keep the model bytes of the latest ``keep`` states and of every state an outlook names."""
    named = set(db.outlook_runs.distinct("learner_state"))
    old = list(db.learner_states.find({"profile": PROFILE.key}, {"blobs": 1, "version": 1})
               .sort("version", -1).skip(keep))
    for st in old:
        if st["_id"] in named or not st.get("blobs"):
            continue
        ids = [b for bl in st["blobs"].values() for b in bl]
        db.learner_blobs.delete_many({"_id": {"$in": ids}})
        db.learner_states.update_one({"_id": st["_id"]}, {"$set": {"blobs": None, "pruned": True}})


def algorithm_weights(models: Models) -> dict:
    """Each strategy's accumulated weight: the blended change in predicted reward for each action when
    that strategy calls long (or short) at full strength, all else absent (exact for a linear model)."""
    from .strategies import all_specs
    empty = {"_id": "probe", "calls": {}, "context": {}}
    out = {}
    for spec in all_specs():
        row = {}
        for direction in scoring.SIDES:
            probe = {**empty, "calls": {spec.key: {"direction": direction, "strength": 1.0}}}
            eff = {}
            for action in scoring.ACTIONS:
                tot = 0.0
                for h, wgt in BLEND.items():
                    tot += wgt * float(np.mean(models.predict(probe, h, action) - models.predict(empty, h, action)))
                eff[action] = tot
            row[direction] = eff
        out[spec.key] = row
    return out


def structure_weights(models: Models) -> dict:
    """What the learner has accumulated for each market-structure feature: the blended change in predicted
    reward for each action when that feature is +1 (scaled units), all else absent (exact for a linear model)."""
    from .structure import FEATURE_LABELS
    empty = {"_id": "probe", "calls": {}, "context": {}}
    out = {}
    for key in FEATURE_LABELS:
        probe = {**empty, "context": {key: 1.0}}
        out[key] = {a: sum(w * float(np.mean(models.predict(probe, h, a) - models.predict(empty, h, a)))
                           for h, w in BLEND.items()) for a in scoring.ACTIONS}
    return out


# --- rating -------------------------------------------------------------------------------------------

def _grade(conviction: float) -> str:
    for cut, g in GRADES:
        if conviction >= cut:
            return g
    return "D"


def rate(models: Models, state: dict | None, doc: dict) -> dict:
    """Ratings of long and short for one ticker's decision context (doc as ``scoring`` logs it)."""
    trained = (state or {}).get("trained") or {}
    usable = {h: w for h, w in BLEND.items() if trained.get(h, 0) >= MIN_TRAIN}
    if not usable:
        why = (f"the learner has not learned from enough outcomes yet (needs {MIN_TRAIN} per horizon; has "
               + ", ".join(f"{h}: {trained.get(h, 0)}" for h in HORIZONS) + ")")
        return {"status": "insufficient", "reason": why, "sides": {}}
    total = sum(usable.values())
    blended = {}
    for action in scoring.ACTIONS:
        blended[action] = sum(w / total * models.predict(doc, h, action) for h, w in usable.items())
    out = {}
    for side in scoring.SIDES:
        if side not in (doc.get("plans") or {}):
            continue
        members = blended[side]
        score = float(members.mean())
        conviction = float((members > 0).mean())
        out[side] = {"score": score, "spread": float(members.std(ddof=1)), "conviction": round(100 * conviction),
                     "grade": _grade(conviction), "contributions": contributions(models, doc, side, usable),
                     "by_horizon": {h: float(models.predict(doc, h, side).mean()) for h in usable}}
    best = max(out, key=lambda s: out[s]["score"]) if out else None
    action = best if best and out[best]["score"] > blended["abstain"].mean() else "abstain"
    return {"status": "rated", "horizons": sorted(usable, key=int), "sides": out, "action": action,
            "abstain_score": float(blended["abstain"].mean())}


def contributions(models: Models, doc: dict, side: str, usable: dict, top: int = 4) -> list[dict]:
    """Exact per-feature effect on the side's blended prediction (linear model: remove one feature)."""
    total = sum(usable.values())

    def pred(d):
        return sum(w / total * float(models.predict(d, h, side).mean()) for h, w in usable.items())
    full = pred(doc)
    out = []
    for key in list((doc.get("calls") or {})):
        if doc["calls"][key]["direction"] not in scoring.SIDES:
            continue
        d = {**doc, "calls": {k: v for k, v in doc["calls"].items() if k != key}}
        c = doc["calls"][key]
        out.append({"feature": key, "label": f"{key} says {c['direction']} (strength {c['strength']:.2f})",
                    "effect": full - pred(d)})
    for key in ("atr_pct", "atr_pct_rank", "adx14", "ret_21", "ret_63", "vol_21", "regime"):
        if (doc.get("context") or {}).get(key) is None:
            continue
        d = {**doc, "context": {k: v for k, v in doc["context"].items() if k != key}}
        val = doc["context"][key]
        label = f"market regime {val}" if key == "regime" else f"{key.replace('_', ' ')} = {val:.3g}"
        out.append({"feature": key, "label": label, "effect": full - pred(d)})
    from .structure import FEATURE_LABELS
    for key, label in FEATURE_LABELS.items():
        val = (doc.get("context") or {}).get(key)
        if val is None:
            continue
        d = {**doc, "context": {k: v for k, v in doc["context"].items() if k != key}}
        out.append({"feature": key, "label": f"{label} = {val:+.2f}", "effect": full - pred(d)})
    if doc.get("paper_recent") is not None:
        out.append({"feature": "paper_recent", "label": f"recent paper results on this ticker ({doc['paper_recent']:+.2f})",
                    "effect": full - pred({**doc, "paper_recent": None})})
    est = (doc.get("estimates") or {}).get(side)
    if est:
        out.append({"feature": "estimate", "label": "the calibrated six-month estimate for this side",
                    "effect": full - pred({**doc, "estimates": {k: v for k, v in doc["estimates"].items() if k != side}})})
    out.sort(key=lambda x: -abs(x["effect"]))
    return out[:top]


def rate_outlook(db: Database, contexts: dict[str, dict], status: dict) -> tuple[dict, dict | None]:
    """Ratings for every ticker of an outlook being built. ``contexts``: symbol -> decision context."""
    models, state = load_models(db)
    try:
        return {sym: {**rate(models, state, doc), "status_overall": status} for sym, doc in contexts.items()}, state
    finally:
        models.close()


# --- proof, drift, fallback -----------------------------------------------------------------------------

PROOF = {"baseline": "signal:ensemble@1", "min_sessions": 60, "min_records": 300, "window_disproof": 126,
         "disproof_rule": "trailing max(126, 2 x horizon) sessions (the bootstrap needs two blocks of the horizon)"}


def disproof_window(h: str) -> int:
    return max(PROOF["window_disproof"], 2 * int(h))


def evaluate(db: Database, now: dt.datetime) -> dict:
    """Pre-registered proof test per horizon on live decisions only: the learned recommendation's reward
    minus the equal-weight ensemble's, paired by (session, ticker), averaged per session, with a
    moving-block bootstrap CI over sessions (blocks span the horizon's overlap)."""
    out = {}
    for h in HORIZONS:
        per_day: dict[str, list[float]] = {}
        n = 0
        for doc in db.decision_log.find({"source": scoring.LIVE, f"rewards.{h}": {"$exists": True},
                                         "recommenders.learned": {"$exists": True},
                                         "learner_profile": PROFILE.key}).sort("asof", 1):   # this version's picks only
            a = scoring.recommender_reward(doc, "learned", h)
            b = scoring.recommender_reward(doc, PROOF["baseline"], h)
            if a is None or b is None:
                continue
            per_day.setdefault(doc["asof"], []).append(a - b)
            n += 1
        days = sorted(per_day)
        diff = np.array([np.mean(per_day[d]) for d in days])
        res = {"sessions": len(days), "records": n}
        if len(days) < PROOF["min_sessions"] or n < PROOF["min_records"]:
            res.update(status="unproven", reason=f"needs {PROOF['min_sessions']} sessions and "
                                                 f"{PROOF['min_records']} paired records")
        else:
            v = scoring._verdict(diff, block=int(h))
            w = disproof_window(h)
            recent = scoring._verdict(diff[-w:], block=int(h)) if len(diff) >= w else {"verdict": "undetermined", "ci": None}
            # recent disproof takes precedence: a learner that used to work but is failing now is suspended
            res.update(mean=float(diff.mean()), ci=v["ci"], recent_ci=recent["ci"], disproof_window=w,
                       status="disproven" if recent["verdict"] == "proven_bad"
                       else "proven" if v["verdict"] == "proven_good" else "unproven")
        out[h] = res
    statuses = [r["status"] for r in out.values()]
    overall = ("fallback" if "disproven" in statuses else "proven" if "proven" in statuses else "unproven")
    doc = {"created_at": now, "profile": PROFILE.key, "horizons": out, "status": overall, "proof": PROOF}
    prev = latest_evaluation(db)
    db.learner_evaluations.insert_one(doc)
    if prev is None or prev.get("status") != overall:
        _notify(db, now, f"learner_{overall}", f"The recommendation learner is now {overall}.", doc)
    return doc


def detect_drift(db: Database, now: dt.datetime, delta: float = 0.05, threshold: float = 2.0,
                 min_n: int = 30) -> dict:
    """Page-Hinkley test on the absolute error of the learned pick's 21-session prediction (live).

    Incremental: only rewards joined since the last run are consumed (cursor and statistics persist in
    ``learner_drift``), and the statistics reset after an alarm, so only new evidence can raise another."""
    key = f"ph21:{PROFILE.key}"                 # per learner version: an older version's errors are not ours
    st = db.learner_drift.find_one({"_id": key}) or {"_id": key, "cursor": None, "n": 0, "m": 0.0, "cum": 0.0,
                                                      "low": 0.0}
    q = {"source": scoring.LIVE, "rewards.21.resolved_at": {"$exists": True}, "learned_prediction": {"$exists": True},
         "learner_profile": PROFILE.key}
    if st["cursor"] is not None:
        q["rewards.21.resolved_at"] = {"$gt": st["cursor"]}
    fired = False
    seen = 0
    for doc in db.decision_log.find(q, {"recommenders": 1, "rewards": 1, "learned_prediction": 1, "site": 1}
                                    ).sort([("rewards.21.resolved_at", 1), ("asof", 1), ("symbol", 1)]):
        st["cursor"] = doc["rewards"]["21"]["resolved_at"]
        a = doc["recommenders"].get("learned")
        r = scoring.recommender_reward(doc, "learned", "21")
        if a not in scoring.SIDES or r is None:
            continue
        seen += 1
        e = abs(r - doc["learned_prediction"])
        st["n"] += 1
        st["m"] += (e - st["m"]) / st["n"]
        st["cum"] += e - st["m"] - delta
        st["low"] = min(st["low"], st["cum"])
        if st["n"] >= min_n and st["cum"] - st["low"] > threshold:
            fired = True
            st.update(n=0, m=0.0, cum=0.0, low=0.0)      # only new evidence can raise the next alarm
            from . import sessions
            today = sessions.exchange_date(now)
            start = today if sessions.is_session(today) else sessions.next_session(today)
            until = dt.datetime.combine(sessions.session_after_n(start, BOOST_SESSIONS), dt.time(23, 59), dt.timezone.utc)
            db.learner_events.insert_one({"type": "drift", "at": now, "until": until, "profile": PROFILE.key,
                                          "detail": "prediction error rose (Page-Hinkley); new rewards count double"})
            _notify(db, now, "learner_drift", "Recommendation learner: market drift detected; adapting faster for "
                                              f"{BOOST_SESSIONS} sessions.", {"until": until.date().isoformat()})
    db.learner_drift.replace_one({"_id": key}, st, upsert=True)
    if fired:
        return {"status": "drift", "consumed": seen}
    return {"status": "stable" if st["n"] >= min_n else "insufficient", "consumed": seen, "n": st["n"]}


def _notify(db: Database, now: dt.datetime, kind: str, message: str, detail: dict) -> None:
    from pymongo.errors import DuplicateKeyError
    try:
        db.notifications.insert_one({"type": kind, "message": message, "detail": {k: v for k, v in detail.items()
                                                                                    if k != "_id"},
                                     "created_at": now, "acknowledged": False,
                                     "dedupe_key": f"{kind}:{now.date().isoformat()}"})
    except DuplicateKeyError:
        pass


def latest_evaluation(db: Database, projection: dict | None = None) -> dict | None:
    """The latest proof evaluation of the current learner version (an older version's proof never carries over)."""
    return db.learner_evaluations.find_one({"profile": PROFILE.key}, projection, sort=[("created_at", -1)])


def current_status(db: Database) -> str:
    ev = latest_evaluation(db)
    return ev["status"] if ev else "unproven"


def run(db: Database, now: dt.datetime) -> dict:
    """Tick work after scoring: learn from new rewards, re-test the proof, watch for drift."""
    return {"update": update(db, now), "evaluation": evaluate(db, now)["status"], "drift": detect_drift(db, now)}
