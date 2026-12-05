"""Read models for the Performance tab and the recommendation detail page.

Everything is read from what scoring and the learner stored; nothing is estimated here. Chart geometry
is computed server-side (inline SVG): positions are plain arithmetic on the stored values.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
from pymongo.database import Database

from .. import learner, scoring

COMPARE = (("learned", "Learner"), ("signal:ensemble@1", "Equal-weight ensemble"), ("site", "Site's pick"))


def _label(rec: str) -> str:
    return dict(COMPARE).get(rec) or rec.removeprefix("signal:").removeprefix("paper:")


# --- chart geometry ------------------------------------------------------------------------------------

def line_chart(series: list[dict], *, width: int = 720, height: int = 240, pad=(16, 64, 26, 52)) -> dict | None:
    """series: [{"key", "label", "slot", "points": [(iso_date, value), ...]}] -> SVG geometry (one y-axis)."""
    pts = [p for s in series for p in s["points"]]
    dates = sorted({p[0] for p in pts})
    if len(dates) < 2:          # a line needs at least two dates; the page says so instead of drawing dots
        return None
    ys = [p[1] for p in pts] + [0.0]
    lo, hi = min(ys), max(ys)
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    t, r, b, left = pad
    x0 = {d: i for i, d in enumerate(dates)}
    sx = lambda d: left + (width - left - r) * (x0[d] / max(1, len(dates) - 1))      # noqa: E731
    sy = lambda v: t + (height - t - b) * (1 - (v - lo) / (hi - lo))                # noqa: E731
    out = []
    for s in series:
        if not s["points"]:
            continue
        coords = [(round(sx(d), 1), round(sy(v), 1), d, v) for d, v in s["points"]]
        last = coords[-1]
        out.append({**{k: s[k] for k in ("key", "label", "slot")}, "path": " ".join(f"{x},{y}" for x, y, _, _ in coords),
                    "dots": coords[-1:], "label_x": last[0] + 6, "label_y": last[1], "last": last[3],
                    "hover": coords if len(coords) <= 400 else coords[:: max(1, len(coords) // 400)]})
    step = _nice((hi - lo) / 4)
    ticks = [round(v, 6) + 0.0 for v in np.arange(np.ceil(lo / step) * step, hi + step / 2, step)]   # +0.0: no "-0.00"
    return {"w": width, "h": height, "series": out, "zero_y": round(sy(0.0), 1),
            "yticks": [{"y": round(sy(v), 1), "v": v} for v in ticks],
            "xticks": [{"x": round(sx(d), 1), "d": d} for d in dates[:: max(1, len(dates) // 5)]],
            "left": left, "right": width - r, "top": t, "bottom": height - b}


def _nice(raw: float) -> float:
    if raw <= 0:
        return 1.0
    mag = 10 ** np.floor(np.log10(raw))
    return float(next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw))


def diverging_bars(items: list[dict], *, width: int = 560, row: int = 26, label_w: int = 190,
                   value_w: int = 64) -> dict | None:
    """items: [{"label", "value", "title"}] -> horizontal bars around a zero line, labels on the left and
    values in their own column on the right (so neither ever collides with a bar)."""
    if not items:
        return None
    m = max(abs(i["value"]) for i in items) or 1.0
    span = (width - label_w - value_w - 16) / 2
    zero = label_w + 8 + span
    rows = []
    for k, i in enumerate(items):
        w = abs(i["value"]) / m * span
        x = zero if i["value"] >= 0 else zero - w
        rows.append({**i, "y": k * row + 4, "x": round(x, 1), "w": round(max(w, 1.0), 1),
                     "tone": "pos" if i["value"] >= 0 else "neg", "vx": width - 2, "anchor": "end"})
    return {"w": width, "h": len(items) * row + 8, "zero": zero, "rows": rows, "label_w": label_w}


# --- the Performance tab ---------------------------------------------------------------------------------

def _cumulative(db: Database, h: str, recs: tuple[str, ...], source: str | None) -> dict[str, list]:
    """Cumulative sum of each recommender's mean reward per session (the accumulated score over time)."""
    q = {f"rewards.{h}.abstain.status": "resolved"}
    if source:
        q["source"] = source
    per: dict[str, dict[str, list[float]]] = {r: {} for r in recs}
    for doc in db.decision_log.find(q, {"asof": 1, "recommenders": 1, "rewards": 1, "site": 1}).sort("asof", 1):
        for rec in recs:
            v = scoring.recommender_reward(doc, rec, h)
            if v is not None:
                per[rec].setdefault(doc["asof"], []).append(v)
    out = {}
    for rec, by_day in per.items():
        tot, pts = 0.0, []
        for d in sorted(by_day):
            tot += float(np.mean(by_day[d]))
            pts.append((d, tot))
        out[rec] = pts
    return out


def heatmap(db: Database, sessions_back: int = 30) -> dict:
    """Ticker x session grid of the day's score of the learner's pick (resolved 21-session reward if known,
    otherwise today's mark), for the most recent live sessions."""
    days = sorted(db.decision_log.distinct("asof", {"source": scoring.LIVE}))[-sessions_back:]
    if not days:
        return {"days": [], "rows": []}
    grid: dict[str, dict[str, dict]] = {}
    for doc in db.decision_log.find({"source": scoring.LIVE, "asof": {"$in": days}},
                                    {"asof": 1, "symbol": 1, "recommenders": 1, "rewards": 1, "mark": 1, "site": 1}):
        rec = "learned" if "learned" in doc["recommenders"] else "site"
        action = doc["recommenders"].get(rec)
        v = scoring.recommender_reward(doc, rec, "21")
        kind = "21-session reward"
        if v is None and action:
            v = ((doc.get("mark") or {}).get(action) or {}).get("reward")
            kind = "mark to market (provisional)"
        grid.setdefault(doc["symbol"], {})[doc["asof"]] = {"v": v, "action": action, "kind": kind, "rec": rec}
    rows = []
    for sym in sorted(grid):
        cells = []
        for d in days:
            c = grid[sym].get(d)
            if not c or c["v"] is None:
                cells.append({"d": d, "v": None})
                continue
            v = c["v"]
            cells.append({"d": d, "v": v, "pct": round(min(100, abs(v) * 100)), "tone": "pos" if v >= 0 else "neg",
                          "title": f"{sym} {d}: {_label(c['rec'])} picked {c['action']}; {c['kind']} {v:+.2f}"})
        rows.append({"symbol": sym, "cells": cells})
    return {"days": days, "rows": rows}


def performance(db: Database, horizon: str, source: str | None) -> dict:
    if horizon not in learner.HORIZONS:
        horizon = "21"
    state = learner.latest_state(db)
    ev = db.learner_evaluations.find_one(sort=[("created_at", -1)])
    board = scoring.ledger(db, horizon, source=source)
    proven = [r for r in board if r["verdict"] == "proven_good"]
    cum = _cumulative(db, horizon, tuple(k for k, _ in COMPARE), source)
    chart = line_chart([{"key": k, "label": lbl, "slot": i + 1, "points": cum.get(k, [])}
                        for i, (k, lbl) in enumerate(COMPARE)])
    weights = []
    if state and state.get("weights"):
        for key, w in sorted(state["weights"].items()):
            follow = (w["long"]["long"] + w["short"]["short"]) / 2      # reward added by acting on its call
            weights.append({"label": key, "value": follow,
                            "title": f"{key}: following its long calls adds {w['long']['long']:+.3f}, its short calls "
                                     f"{w['short']['short']:+.3f} to the predicted reward"})
        weights.sort(key=lambda x: -x["value"])
    sweights = []
    if state and state.get("structure_weights"):
        from ..structure import FEATURE_LABELS
        for key, w in state["structure_weights"].items():
            tilt = w["long"] - w["short"]          # + favours long, - favours short
            sweights.append({"label": key.removeprefix("ms_").replace("_", " "), "value": tilt,
                             "title": f"{FEATURE_LABELS.get(key, key)}: at +1 it adds {w['long']:+.3f} to long, "
                                      f"{w['short']:+.3f} to short, {w['abstain']:+.3f} to abstain"})
        sweights.sort(key=lambda x: -abs(x["value"]))
    events = list(db.learner_events.find({}, {"_id": 0}).sort("at", -1).limit(20))
    evals = list(db.learner_evaluations.find({}, {"_id": 0, "created_at": 1, "status": 1}).sort("created_at", -1).limit(10))
    report = db.performance_reports.find_one(sort=[("created_at", -1)], projection={"_id": 0, "markdown": 0})
    return {"horizon": horizon, "source": source, "board": board, "paper": scoring.paper_ledger(db),
            "status": (ev or {}).get("status", "unproven"), "proof": (ev or {}).get("horizons") or {},
            "proof_rule": learner.PROOF, "state": state, "trained": (state or {}).get("trained") or {},
            "min_train": learner.MIN_TRAIN, "chart": chart, "compare": COMPARE,
            "weights": diverging_bars(weights), "structure_weights": diverging_bars(sweights[:12], label_w=200),
            "heatmap": heatmap(db), "events": events, "evaluations": evals,
            "sufficient": bool(proven) if board else None, "report": report,
            "counts": {"live": db.decision_log.count_documents({"source": scoring.LIVE}),
                       "replay": db.decision_log.count_documents({"source": scoring.REPLAY})}}


# --- the recommendation detail page -------------------------------------------------------------------------

def recommendation(db: Database, asof: str, symbol: str, side: str) -> dict | None:
    """The rating of one published row and how it was reached."""
    run = db.outlook_runs.find_one({"asof": asof}, sort=[("created_at", -1)])
    if run is None or side not in scoring.SIDES:
        return None
    row = next((r for r in run["rows"] if r["symbol"] == symbol and r["side"] == side), None)
    if row is None:
        return None
    learned = row.get("learned") or {}
    detail = (learned.get("sides") or {}).get(side)
    state = db.learner_states.find_one({"_id": run.get("learner_state")}) if run.get("learner_state") else None
    contrib = diverging_bars([{"label": c["label"], "value": c["effect"],
                               "title": f"{c['label']}: {c['effect']:+.3f} on the blended predicted reward"}
                              for c in (detail or {}).get("contributions", [])], label_w=260)
    hist = []
    for d in db.decision_log.find({"symbol": symbol}, {"asof": 1, "source": 1, "rewards": 1, "mark": 1}).sort("asof", 1):
        r = ((d.get("rewards") or {}).get("21") or {}).get(side) or {}
        if r.get("status") == "resolved":
            hist.append((d["asof"], r["reward"]))
    history = line_chart([{"key": side, "label": f"{side} 21-session reward", "slot": 1, "points": hist[-250:]}])
    # how each strategy's accumulated weight evolved, version by version
    wh: dict[str, list] = {}
    for st in db.learner_states.find({"profile": learner.PROFILE.key}, {"version": 1, "created_at": 1, "weights": 1}
                                     ).sort("version", 1):
        for key, w in (st.get("weights") or {}).items():
            follow = (w["long"]["long"] + w["short"]["short"]) / 2
            # keyed by the full timestamp so points sort in time order (not "v10" < "v9"); ticks show the date
            wh.setdefault(key, []).append((f"{st['created_at']:%Y-%m-%dT%H:%M:%S} v{st['version']}", follow))
    keys = sorted(wh)[:8]                     # at most 8 categorical series (there are 8 strategies)
    weight_chart = line_chart([{"key": k, "label": k, "slot": i + 1, "points": wh[k]} for i, k in enumerate(keys)])
    ev = db.learner_evaluations.find_one(sort=[("created_at", -1)])
    from ..strategies import all_specs
    strategies = len(all_specs())
    return {"asof": asof, "symbol": symbol, "side": side, "row": row, "rating": row.get("rating") or {},
            "detail": detail, "learned": learned, "contrib": contrib, "history": history,
            "weight_chart": weight_chart, "weight_keys": keys, "state": state,
            "status": (ev or {}).get("status", "unproven"), "proof": (ev or {}).get("horizons") or {},
            "proof_rule": learner.PROOF, "blend": learner.BLEND, "members": learner.MEMBERS,
            "min_train": learner.MIN_TRAIN, "vw_args": learner.PROFILE.vw_args, "strategies": strategies,
            "profile": learner.PROFILE.key, "scoring_profile": scoring.PROFILE}
