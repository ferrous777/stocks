"""Performance tab, recommendation detail page and regular reports, on the recorded real-market world."""

import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from stocks_service import learner, reports, scoring
from stocks_service.api.app import create_app
from stocks_service.outlook import build
from stocks_service.settings import Settings
from stocks_service.web import perf

from .test_paper import EVENING, LATER, world  # noqa: F401  (fixture)


def _client(db):
    s = Settings(mongo_url="x", api_keys="k", admin_password="pw", session_secret="s" * 40)
    c = TestClient(create_app(s, db=db), base_url="https://testserver")
    return c


@pytest.fixture
def scored(db, world, monkeypatch):  # noqa: F811
    """Replayed history, a trained learner, a rated outlook, its live log and the market's answer."""
    scoring.replay(db, start=dt.date(2023, 1, 3), end=None, now=EVENING, log=None, symbols=["NVDA", "SPY", "QQQ"])
    monkeypatch.setattr(learner, "MIN_TRAIN", 100)
    learner.update(db, EVENING)
    o = build.build_outlook(db, now=EVENING + dt.timedelta(minutes=5))
    scoring.log_live_decisions(db, EVENING + dt.timedelta(minutes=6))
    db.bars.insert_many(world)
    scoring.resolve_pending(db, LATER)
    scoring.mark_open(db, LATER)
    learner.evaluate(db, LATER)
    return o


def test_chart_geometry():
    c = perf.line_chart([{"key": "a", "label": "A", "slot": 1, "points": [("2025-01-02", 0.0), ("2025-01-03", 1.0)]},
                         {"key": "b", "label": "B", "slot": 2, "points": [("2025-01-02", -1.0), ("2025-01-03", 0.5)]}],
                        width=400, height=200, pad=(10, 10, 20, 40))   # (top, right, bottom, left)
    a, b = c["series"]
    xs = [float(p.split(",")[0]) for p in a["path"].split()]
    assert xs == [40.0, 390.0]                                     # first and last session span the plot width
    ya = [float(p.split(",")[1]) for p in a["path"].split()]
    assert ya[1] == 10.0 and c["zero_y"] == pytest.approx(10 + 170 * (1 - (0 - -1) / 2))   # one y-axis for all series
    assert c["yticks"][0]["v"] <= -1.0 and c["yticks"][-1]["v"] >= 1.0 - 1e-9
    assert perf.line_chart([{"key": "a", "label": "A", "slot": 1, "points": [("2025-01-02", 1.0)]}]) is None
    bars = perf.diverging_bars([{"label": "up", "value": 0.2, "title": ""}, {"label": "down", "value": -0.1, "title": ""}])
    up, down = bars["rows"]
    assert up["x"] == bars["zero"] and down["x"] + down["w"] == pytest.approx(bars["zero"])
    assert all(r["vx"] > bars["zero"] + max(x["w"] for x in bars["rows"]) for r in bars["rows"])   # values never overlap bars
    assert up["w"] == pytest.approx(2 * down["w"]) and (up["tone"], down["tone"]) == ("pos", "neg")


def test_performance_page_shows_scores_proof_weights_and_grid(db, scored):
    with _client(db) as c:
        c.post("/login", data={"password": "pw"})
        for h in ("21", "63", "126"):
            for src in ("", "&source=live", "&source=replay"):
                assert c.get(f"/performance?h={h}{src}").status_code == 200
        page = c.get("/performance?h=21").text
    assert 'aria-current="page">Performance<' in page
    assert "<polyline" in page and "Equal-weight ensemble" in page             # accumulated score chart
    assert "Learner vs the equal-weight ensemble" in page and "unproven" in page
    for r in scoring.ledger(db, "21"):                                           # every source is in the table
        assert f"<td data-label=\"Source\">{r['recommender']}</td>" in page or f">{r['recommender']}</td>" in page
    assert 'class="bar bar--' in page                                          # strategy weights
    assert "heatmap__cell" in page and re.search(r'heatmap__cell--(pos|neg)" role="cell" style="--pct: \d+%"', page)
    assert "No paper orders have closed" in page
    assert "What the learner has learned about market structure" in page          # structure weights (learner@2)


def test_recommendation_page_explains_the_rating(db, scored):
    row = next(r for r in scored["rows"] if (r.get("rating") or {}).get("status") == "unproven")
    with _client(db) as c:
        c.post("/login", data={"password": "pw"})
        outlook = c.get("/outlook").text
        link = f'/recommendation/{scored["asof"]}/{row["symbol"]}/{row["side"]}'
        assert f'href="{link}"' in outlook                                      # every rating links to its explanation
        page = c.get(link).text
        assert c.get(f'/recommendation/{scored["asof"]}/ZZZZ/long').status_code == 404
        assert c.get(f'/recommendation/not-a-date/{row["symbol"]}/long').status_code == 404
        assert c.get(f'/recommendation/{scored["asof"]}/{row["symbol"]}/sideways').status_code == 404
    rt = row["rating"]
    assert f'{rt["grade"]} · {rt["conviction"]}' in page and "Unproven." in page
    assert 'class="bar bar--' in page                                          # what moved the prediction
    for c in row["learned"]["sides"][row["side"]]["contributions"]:
        assert c["label"][:20] in page
    assert "Model complexity" in page and learner.PROFILE.vw_args in page
    assert 'aria-current="page">Performance<' in page


def test_reports_are_written_daily_and_weekly_once(db, scored):
    ds = "2025-06-02"
    assert reports.run(db, LATER, ds) == ["daily", "weekly"]
    assert reports.run(db, LATER, ds) == []                                    # once per data session / week
    assert reports.run(db, LATER + dt.timedelta(days=1), "2025-06-03") == ["daily"]   # same ISO week: no second weekly
    md = reports.latest_markdown(db, "weekly")
    for section in (f"Learner ({learner.PROFILE.key})", "Retros completed since the last report", "Leaderboard — 21 sessions",
                    "Leaderboard — 126 sessions", "Paper orders (held to exit)", "Safeguards", "Are the algorithms sufficient?"):
        assert section in md
    first = db.performance_reports.find_one({"kind": "daily", "data_session": ds})
    assert first["retros"]["21"]["decisions"] > 0                              # the 21-session retros that completed
    with _client(db) as c:
        c.post("/login", data={"password": "pw"})
        assert c.get("/performance/report.md").text.startswith("# Daily performance report")
        assert c.get("/performance/report.md?kind=weekly").text.startswith("# Weekly performance report")
        api = c.get("/api/v1/performance/report?kind=weekly", headers={"X-API-Key": "k"}).json()
        assert api["kind"] == "weekly" and "markdown" in api


def test_report_pages_say_when_there_is_nothing_yet(db):
    with _client(db) as c:
        c.post("/login", data={"password": "pw"})
        assert c.get("/performance/report.md").status_code == 404
        assert c.get("/api/v1/performance/report", headers={"X-API-Key": "k"}).status_code == 404
        page = c.get("/performance").text
        assert "No resolved rewards for these sources" in page and "has not learned anything yet" in page


def test_performance_is_in_the_navigation_and_link_catalog():
    from stocks_service.web import links
    assert links.performance(63) == "/performance?h=63" and links.performance() == "/performance"
    assert links.recommendation("2025-03-31", "NVDA", "long") == "/recommendation/2025-03-31/NVDA/long"
    with pytest.raises(ValueError):
        links.recommendation("2025-03-31", "NVDA", "up")
    assert {"performance", "recommendation"} <= {p["page"] for p in links.CATALOG}


def test_weight_history_is_in_version_order_past_v9(db, scored):
    base = learner.latest_state(db)
    day = dt.datetime(2025, 6, 2, 1, tzinfo=dt.timezone.utc)
    w = lambda v: {"ma_crossover": {"long": {"long": v}, "short": {"short": v}}}   # noqa: E731
    db.learner_states.delete_many({})
    for ver in (9, 10):
        db.learner_states.insert_one({**{k: base[k] for k in ("profile", "trained")}, "_id": f"s{ver}", "version": ver,
                                      "created_at": day + dt.timedelta(minutes=ver), "weights": w(float(ver))})
    d = perf.recommendation(db, scored["asof"], scored["rows"][0]["symbol"], scored["rows"][0]["side"])
    s = d["weight_chart"]["series"][0]
    assert [p[3] for p in s["hover"]] == [9.0, 10.0]
    assert s["hover"][0][0] < s["hover"][1][0]                 # v10 sits to the right of v9, not before it
    assert s["last"] == 10.0


def test_report_records_its_session_in_the_same_write(db, scored):
    reports.build(db, LATER, "daily", "2025-06-02")
    d = db.performance_reports.find_one({"kind": "daily"})
    assert d["data_session"] == "2025-06-02" and d["iso_week"] == [2025, 23]
    assert reports.due(db, LATER, "2025-06-02") == ["weekly"]
