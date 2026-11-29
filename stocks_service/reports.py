"""Regular performance reports: daily (each new data session) and weekly (the first session of a week).

Each report states, from stored results only: the learner's status and proof per horizon, the
leaderboard at 1, 3 and 6 months, the retros that completed since the previous report (decisions whose
21-, 63- or 126-session reward was joined), paper orders held to exit, safeguards that fired, and whether
the current algorithms are sufficient (otherwise it points at docs/algorithms_backlog.md).
"""

from __future__ import annotations

import datetime as dt

import numpy as np
from pymongo.database import Database

from . import learner, scoring


def _fmt(x, spec="+.3f"):
    return "—" if x is None else format(x, spec)


def _retros(db: Database, since: dt.datetime | None, now: dt.datetime) -> dict:
    out = {}
    for h in learner.HORIZONS:
        q = {f"rewards.{h}.resolved_at": {"$lte": now, **({"$gt": since} if since else {})}}
        docs = list(db.decision_log.find(q, {"asof": 1, "symbol": 1, "source": 1, "recommenders": 1, "rewards": 1, "site": 1}))
        recs: dict[str, list[float]] = {}
        for d in docs:
            for rec in d["recommenders"]:
                v = scoring.recommender_reward(d, rec, h)
                if v is not None:
                    recs.setdefault(rec, []).append(v)
        out[h] = {"decisions": len(docs), "live": sum(d["source"] == scoring.LIVE for d in docs),
                  "by_recommender": {k: {"n": len(v), "mean": float(np.mean(v))} for k, v in sorted(recs.items())}}
    return out


def build(db: Database, now: dt.datetime, kind: str, data_session: str | None = None) -> dict:
    prev = db.performance_reports.find_one({"kind": kind}, sort=[("created_at", -1)])
    since = prev["created_at"] if prev else None
    ev = db.learner_evaluations.find_one(sort=[("created_at", -1)]) or {}
    state = learner.latest_state(db) or {}
    boards = {h: scoring.ledger(db, h) for h in learner.HORIZONS}
    proven = sorted({r["recommender"] for b in boards.values() for r in b if r["verdict"] == "proven_good"})
    sufficient = bool(proven) if any(boards.values()) else None
    retros = _retros(db, since, now)
    events = list(db.learner_events.find({"at": {"$gt": since}} if since else {}, {"_id": 0}))
    lines = [f"# {kind.capitalize()} performance report — {now:%Y-%m-%d %H:%M} UTC", ""]
    lines += [f"**Learner ({learner.PROFILE.key}):** {ev.get('status', 'unproven')} · version {state.get('version', '—')} · "
              f"learned from " + ", ".join(f"{h}-session: {(state.get('trained') or {}).get(h, 0)}" for h in learner.HORIZONS),
              ""]
    lines += ["| Horizon | Proof status | Sessions | Records | Mean (learner − ensemble) | 95% CI |",
              "|---|---|---|---|---|---|"]
    for h in learner.HORIZONS:
        p = (ev.get("horizons") or {}).get(h) or {}
        ci = p.get("ci")
        lines.append(f"| {h} | {p.get('status', 'unproven')} | {p.get('sessions', 0)} | {p.get('records', 0)} | "
                     f"{_fmt(p.get('mean'))} | {f'{ci[0]:+.3f} … {ci[1]:+.3f}' if ci else '—'} |")
    lines += ["", "## Retros completed since the last report", ""]
    for h, r in retros.items():
        lines.append(f"- **{h} sessions:** {r['decisions']} decision(s) scored ({r['live']} live).")
        for rec, s in r["by_recommender"].items():
            lines.append(f"  - {rec}: mean reward {s['mean']:+.3f} over {s['n']}")
    for h, b in boards.items():
        lines += ["", f"## Leaderboard — {h} sessions", "",
                  "| Recommender | n | Total | Recent (EW) | Hit rate | Abstained | Verdict |", "|---|---|---|---|---|---|---|"]
        for r in b:
            lines.append(f"| {r['recommender']} | {r['n']} | {r['total']:+.1f} | {r['ew_mean']:+.3f} | "
                         f"{r['hit_rate']:.0%} | {r['abstain_share']:.0%} | {r['verdict'].replace('_', ' ')} |")
        if not b:
            lines.append("| (no resolved rewards yet) | | | | | | |")
    paper = scoring.paper_ledger(db)
    lines += ["", "## Paper orders (held to exit)", ""]
    lines += [f"- {r['recommender']}: {r['n']} order(s), mean reward {r['mean']:+.3f}, hit rate {r['hit_rate']:.0%}"
              for r in paper] or ["- none closed yet"]
    lines += ["", "## Safeguards", ""]
    lines += [f"- {e['type']} at {e['at']:%Y-%m-%d}: {e.get('detail', '')}" for e in events] or ["- none fired"]
    lines += ["", "## Are the algorithms sufficient?", ""]
    if sufficient is None:
        lines.append("Not yet measurable: no rewards have resolved.")
    elif sufficient:
        lines.append("Proven good at some horizon: " + ", ".join(proven) + ".")
    else:
        lines.append("No recommendation source is proven good at any horizon yet. Candidate algorithms and how to "
                     "admit them: docs/algorithms_backlog.md.")
    md = "\n".join(lines) + "\n"
    doc = {"kind": kind, "created_at": now, "status": ev.get("status", "unproven"), "sufficient": sufficient,
           "proven": proven, "retros": retros, "markdown": md, "data_session": data_session,
           "iso_week": list(dt.date.fromisoformat(data_session).isocalendar()[:2]) if data_session else None}
    # one write: the report and the session it covers land together, so a crash can never make it re-issue
    db.performance_reports.insert_one(doc)
    return doc


def due(db: Database, now: dt.datetime, data_session: str | None) -> list[str]:
    """Which reports this run owes: daily once per data session, weekly on the first session of an ISO week."""
    if data_session is None:
        return []
    kinds = []
    last = db.performance_reports.find_one({"kind": "daily"}, sort=[("created_at", -1)])
    if not last or last.get("data_session") != data_session:
        kinds.append("daily")
    wk = dt.date.fromisoformat(data_session).isocalendar()[:2]
    lastw = db.performance_reports.find_one({"kind": "weekly"}, sort=[("created_at", -1)])
    if not lastw or tuple(lastw.get("iso_week") or ()) != tuple(wk):
        kinds.append("weekly")
    return kinds


def run(db: Database, now: dt.datetime, data_session: str | None) -> list[str]:
    made = []
    for kind in due(db, now, data_session):
        build(db, now, kind, data_session)
        made.append(kind)
    return made


def latest_markdown(db: Database, kind: str | None = None) -> str | None:
    d = db.performance_reports.find_one({"kind": kind} if kind else {}, sort=[("created_at", -1)])
    return d["markdown"] if d else None
