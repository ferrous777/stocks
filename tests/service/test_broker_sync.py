"""Real-account synchronization: broker evidence is not an order or a ledger reset."""

import datetime as dt

import pytest

from stocks_service.accounts import service
from stocks_service.accounts.schemas import BrokerExecution, UnclassifiedCash
from .conftest import NOW
from .test_mcp import IDENT, _call, _client


FILL = dict(exec_id="broker-fill-1", symbol="SPY", side="buy", qty=2, price=100.0,
            fees=0.5, ts="2024-06-04T15:00:00.123456Z", source="broker_statement")
OPENING = dict(account_id="broker", account_name="Brokerage", as_of="2024-06-03T21:00:00Z",
               cash=1000, positions=[dict(symbol="SPY", qty=1, avg_cost=100)])
OBSERVATION = dict(security_id="source-currency-row", instrument_type="currency", symbol="CUR:USD",
                   quantity=123.45, institution_value=123.45, currency="USD", institution_price_as_of="2024-06-03")
LEGACY_CURRENCY = dict(symbol="CUR:USD", qty=123.45, institution_price=1,
                       institution_value=123.45, institution_price_as_of="2024-06-03")


def test_cached_upload_schema_preserves_plaid_currency_without_promoting_it(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        out, err = _call(c, "upload_holdings", **IDENT,
                        **{k: v for k, v in OPENING.items() if k not in ("cash", "positions")},
                        positions=[*OPENING["positions"], LEGACY_CURRENCY], source="plaid",
                        available_to_withdraw=123.45)
        assert not err
        h = out["holdings"]
        assert h["cash"] is None and h["equity"] is None and h["cash_status"] == "unknown"
        assert h["available_to_withdraw"]["amount"] == 123.45
        assert h["reported_snapshot"]["unclassified_cash"] == [{
            "instrument_type": "currency", "symbol": "CUR:USD", "currency": "USD", "quantity": 123.45,
            "institution_price": 1.0, "institution_value": 123.45, "institution_price_as_of": "2024-06-03"}]
        assert not h["reconciliation"]["complete"]
        assert [p["symbol"] for p in h["positions"]] == ["SPY"]
        assert db.ledger_events.count_documents({"symbol": None}) == 0
        assert db.executions.count_documents({}) == 0


@pytest.mark.parametrize("change", [{"institution_value": None}, {"avg_cost": 1}, {"symbol": "NOT:CASH"}])
def test_cached_schema_currency_requires_explicit_source_values(db, change):
    with _client(db) as c:
        _, err = _call(c, "upload_holdings", **IDENT, **{k: v for k, v in OPENING.items() if k != "positions"},
                       positions=[{**LEGACY_CURRENCY, **change}], source="plaid")
        assert err
        assert db.accounts.count_documents({}) == 0 and db.portfolio_snapshots.count_documents({}) == 0


def test_cash_observation_needs_source_identity_or_explicit_currency():
    for row in [{"instrument_type": "cash", "institution_value": 10},
                {"instrument_type": "currency", "symbol": "CUR:USD", "currency": "EUR", "institution_value": 10}]:
        with pytest.raises(ValueError):
            UnclassifiedCash.model_validate(row)


def test_snapshot_readback_then_confirmed_import_is_idempotent_and_audited(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        first, err = _call(c, "upload_holdings", **IDENT, **OPENING)
        assert not err and first["holdings"]["reconciliation"]["complete"]
        uploaded, err = _call(c, "upload_holdings", **IDENT, account_id="broker",
                              as_of="2024-06-05T21:00:00Z", cash=799.5,
                              positions=[dict(symbol="SPY", qty=3, avg_cost=100)])
        assert not err and uploaded["open_breaks"]
        assert not uploaded["holdings"]["reconciliation"]["complete"]
        assert db.executions.count_documents({}) == 0
        read, err = _call(c, "get_account", **IDENT, account_id="broker")
        assert not err and read["positions"][0]["qty"] == 1
        assert read["reported_snapshot"]["positions"][0]["qty"] == 3
        snapshot, err = _call(c, "get_reconciliation", **IDENT, account_id="broker",
                              snapshot_id=uploaded["snapshot_id"])
        assert not err and snapshot["reported_snapshot"]["id"] == uploaded["snapshot_id"]
        assert {b["symbol"] for b in snapshot["breaks"]} == {"SPY", "$CASH"}
        imported, err = _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[FILL])
        assert not err and imported["inserted"] == 1 and imported["reconciled_snapshots"] == 1
        assert imported["holdings"]["reconciliation"]["complete"]
        assert imported["holdings"]["positions"][0]["qty"] == 3
        assert imported["holdings"]["cash"] == 799.5
        repeated, err = _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[FILL])
        assert not err and repeated["duplicates"] == 1 and repeated["inserted"] == 0
        after, err = _call(c, "get_reconciliation", **IDENT, account_id="broker", snapshot_id=uploaded["snapshot_id"])
        assert not err and all(b["status"] == "resolved" for b in after["breaks"])
        tx, err = _call(c, "list_transactions", **IDENT, account_id="broker")
        assert not err and tx["transactions"]
    assert db.orders.count_documents({}) == 0
    assert db.executions.count_documents({}) == 1
    logs = list(db.agent_decisions.find({"tool": "import_broker_executions"}))
    assert len(logs) == 2 and all(x["agent_id"] == IDENT["agent_id"] for x in logs)


def test_conflicting_execution_id_rolls_back_whole_batch(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        _call(c, "upload_holdings", **IDENT, **OPENING)
        _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[FILL])
        msg, err = _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[
            {**FILL, "exec_id": "new-fill"}, {**FILL, "price": 101}])
        assert err and "different fill details" in msg
    assert db.executions.count_documents({}) == 1
    log = db.agent_decisions.find_one({"tool": "import_broker_executions"}, sort=[("_id", -1)])
    assert "error" in log["result"]


def test_unclassified_cash_preserved_without_fabricating_core_cash_or_basis(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        result, err = _call(c, "upload_holdings", **IDENT, **{k: v for k, v in OPENING.items() if k != "cash"},
                            unclassified_cash=[OBSERVATION], source="plaid", available_to_withdraw=500)
        assert not err
        h = result["holdings"]
        assert h["cash"] is None and h["cash_status"] == "unknown" and h["equity"] is None
        assert h["available_to_withdraw"]["amount"] == 500
        assert h["reported_snapshot"]["unclassified_cash"] == [OBSERVATION]
        assert not h["reconciliation"]["complete"] and "cash classification" in h["reconciliation"]["missing"]
        assert len(h["positions"]) == 1 and h["positions"][0]["symbol"] == "SPY"
        assert db.ledger_events.count_documents({"symbol": None}) == 0
        saved, err = _call(c, "get_reconciliation", **IDENT, account_id="broker", snapshot_id=result["snapshot_id"])
        assert not err and saved["reported_snapshot"]["unclassified_cash"] == [OBSERVATION]
        # Another source observation at the same effective cutoff must be the latest readback.
        second, err = _call(c, "upload_holdings", **IDENT, **{k: v for k, v in OPENING.items() if k != "account_name"})
        assert not err and second["holdings"]["reported_snapshot"]["id"] == second["snapshot_id"]
        assert second["holdings"]["reconciliation"]["complete"]
        # Original evidence is immutable.
        old, _ = _call(c, "get_reconciliation", **IDENT, account_id="broker", snapshot_id=result["snapshot_id"])
        assert old["reported_snapshot"]["unclassified_cash"] == [OBSERVATION]


def test_basis_difference_is_not_hidden_by_matching_quantities(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        _call(c, "upload_holdings", **IDENT, **OPENING)
        out, err = _call(c, "upload_holdings", **IDENT, account_id="broker", as_of="2024-06-05T21:00:00Z",
                         cash=1000, positions=[dict(symbol="SPY", qty=1, avg_cost=110)])
        assert not err and not out["open_breaks"]
        rec = out["holdings"]["reconciliation"]
        assert not rec["complete"] and rec["basis_differences"][0]["diff"] == 10
        assert out["holdings"]["positions"][0]["avg_cost"] == 100
    assert db.executions.count_documents({}) == 0


def test_reconciliation_uses_snapshot_cutoff_not_later_fills(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        _call(c, "upload_holdings", **IDENT, **OPENING)
        out, err = _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[FILL])
        assert not err and out["holdings"]["reconciliation"]["complete"]
        assert out["holdings"]["positions"][0]["qty"] == 3
        assert out["holdings"]["reported_snapshot"]["positions"][0]["qty"] == 1


@pytest.mark.parametrize("change", [{"fees": None}, {"qty": 0}, {"price": float("inf")},
                                     {"exec_id": ""}, {"ts": "2024-06-04T15:00:00"}])
def test_broker_execution_rejects_incomplete_or_invalid_fill(change):
    with pytest.raises(ValueError):
        BrokerExecution.model_validate({**FILL, **change})


@pytest.mark.parametrize("change", [{"instrument_type": "equity"}, {"institution_value": float("nan")},
                                     {"avg_cost": 1}])
def test_unclassified_cash_cannot_hide_unsupported_securities_or_invent_basis(change):
    with pytest.raises(ValueError):
        UnclassifiedCash.model_validate({**OBSERVATION, **change})


@pytest.mark.parametrize("stamp", ["2024-06-03", "2024-06-03T00:00:00Z", "2024-06-03T17:00:00-07:00"])
def test_cash_observation_preserves_source_timestamp_precision(stamp):
    row = UnclassifiedCash.model_validate({**OBSERVATION, "institution_price_as_of": stamp})
    assert row.model_dump()["institution_price_as_of"] == stamp


@pytest.mark.parametrize("stamp", ["2024-06-03", "2024-06-03T17:00:00-07:00"])
def test_position_price_date_is_not_promoted_to_an_invented_time(db, stamp):
    with _client(db) as c:
        out, err = _call(c, "upload_holdings", **IDENT,
                        **{**OPENING, "positions": [{**OPENING["positions"][0], "institution_price_as_of": stamp}]})
        assert not err and out["holdings"]["reported_snapshot"]["positions"][0]["institution_price_as_of"] == stamp
        response = c.post("/api/v1/accounts/broker/snapshots", headers={"X-API-Key": "k"}, json={
            "positions": [{**OPENING["positions"][0], "institution_price_as_of": stamp}], "source": "plaid"})
        assert response.status_code == 201
        assert response.json()["snapshot"]["positions"][0]["institution_price_as_of"] == stamp


def test_import_refuses_paper_preopening_future_and_cross_account_snapshot(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    db.accounts.insert_one(dict(_id="paper", kind="paper"))
    with _client(db) as c:
        first, _ = _call(c, "upload_holdings", **IDENT, **OPENING)
        for account_id, fill, reason in [("paper", FILL, "simulator"),
                ("broker", {**FILL, "ts": OPENING["as_of"]}, "opening balance"),
                ("broker", {**FILL, "ts": (NOW + dt.timedelta(days=1)).isoformat()}, "future")]:
            msg, err = _call(c, "import_broker_executions", **IDENT, account_id=account_id, executions=[fill])
            assert err and reason in msg
        service.create_account(db, account_id="other", name="Other", now=NOW)
        msg, err = _call(c, "get_reconciliation", **IDENT, account_id="other", snapshot_id=first["snapshot_id"])
        assert err and "not found in this account" in msg
    assert db.executions.count_documents({}) == 0


def test_rest_snapshot_preserves_date_only_cash_observation(db):
    service.create_account(db, account_id="broker", name="Brokerage", now=NOW)
    with _client(db) as c:
        response = c.post("/api/v1/accounts/broker/snapshots", headers={"X-API-Key": "k"}, json={
            "positions": OPENING["positions"], "unclassified_cash": [OBSERVATION], "source": "plaid"})
        assert response.status_code == 201, response.text
        assert response.json()["snapshot"]["unclassified_cash"] == [OBSERVATION]
        assert response.json()["snapshot"]["cash"] is None


def test_cash_observations_do_not_waive_opening_basis_or_allow_duplicate_rows(db):
    with _client(db) as c:
        msg, err = _call(c, "upload_holdings", **IDENT, **{**OPENING, "positions": [dict(symbol="SPY", qty=1)]},
                         unclassified_cash=[OBSERVATION])
        assert err and "avg_cost" in msg
        assert db.accounts.count_documents({}) == 0
        msg, err = _call(c, "upload_holdings", **IDENT, **OPENING,
                         unclassified_cash=[OBSERVATION, OBSERVATION])
        assert err and "once per snapshot" in msg
        assert db.portfolio_snapshots.count_documents({}) == 0 and db.accounts.count_documents({}) == 0


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("fill_time", ["2024-06-04T15:00:00Z", "2024-06-05T21:00:00Z"])
def test_first_known_cash_is_invariant_to_late_execution_import(db, monkeypatch, legacy, fill_time):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    monkeypatch.setattr(service, "_last_close", lambda *args: (100.0, dt.date(2024, 6, 5)))
    results = []
    with _client(db) as c:
        for aid, import_first in [("early", True), ("late", False)]:
            _, err = _call(c, "upload_holdings", **IDENT,
                          **{**{k: v for k, v in OPENING.items() if k != "cash"}, "account_id": aid})
            assert not err
            fill = {**FILL, "qty": 1, "fees": 0, "ts": fill_time}
            if import_first:
                _, err = _call(c, "import_broker_executions", **IDENT, account_id=aid, executions=[fill])
                assert not err
            _, err = _call(c, "upload_holdings", **IDENT, account_id=aid, as_of="2024-06-05T21:00:00Z",
                          cash=900, positions=[dict(symbol="SPY", qty=2, avg_cost=100)])
            assert not err
            if legacy:
                db.ledger_events.update_many({"account_id": aid, "kind": "cash_baseline"},
                                             {"$unset": {"cash_balance": ""}})
            baseline = db.ledger_events.find_one({"account_id": aid, "kind": "cash_baseline"})
            if not import_first:
                _, err = _call(c, "import_broker_executions", **IDENT, account_id=aid, executions=[fill])
                assert not err
            h, err = _call(c, "get_account", **IDENT, account_id=aid)
            assert not err and h["reconciliation"]["complete"]
            assert h["cash"] == 900 and h["equity"] == 1100
            assert h["open_breaks"] == h["pending_breaks"] == 0
            assert db.ledger_events.find_one({"_id": baseline["_id"]}) == baseline
            results.append((h["cash"], h["equity"], h["positions"]))
            # A later fill still reduces cash; the anchor must not swallow future flows.
            out, err = _call(c, "import_broker_executions", **IDENT, account_id=aid,
                            executions=[{**fill, "exec_id": "later", "ts": "2024-06-06T15:00:00Z"}])
            assert not err and out["holdings"]["cash"] == 800
        assert results[0] == results[1]


def test_opening_guard_uses_bson_precision_and_rolls_back_batch(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    stamp = "2024-06-03T21:00:00.123456Z"
    with _client(db) as c:
        _, err = _call(c, "upload_holdings", **IDENT, **{**OPENING, "as_of": stamp})
        assert not err
        version = db.accounts.find_one({"_id": "broker"})["ledger_version"]
        accepted = {**FILL, "ts": "2024-06-03T21:00:00.124000Z"}
        msg, err = _call(c, "import_broker_executions", **IDENT, account_id="broker",
                        executions=[accepted, {**FILL, "exec_id": "opening-fill", "ts": stamp}])
        assert err and "opening balance" in msg
        assert db.executions.count_documents({}) == 0
        assert db.accounts.find_one({"_id": "broker"})["ledger_version"] == version
        out, err = _call(c, "import_broker_executions", **IDENT, account_id="broker", executions=[accepted])
        assert not err and out["inserted"] == 1


def test_backfill_resolves_feed_delays_in_snapshot_cutoff_order(db, monkeypatch):
    monkeypatch.setattr("stocks_service.mcp_server._now", lambda: NOW)
    with _client(db) as c:
        for aid, import_first in [("early", True), ("late", False)]:
            _, err = _call(c, "upload_holdings", **IDENT, **{**OPENING, "account_id": aid})
            assert not err
            if import_first:
                _, err = _call(c, "import_broker_executions", **IDENT, account_id=aid, executions=[FILL])
                assert not err
            snapshots = [("2024-06-04T21:00:00Z", 1000, 1), ("2024-06-05T21:00:00Z", 799.5, 3)]
            # The backfill must use cutoff order, not Mongo insertion order.
            for stamp, cash, qty in (snapshots if import_first else reversed(snapshots)):
                _, err = _call(c, "upload_holdings", **IDENT, account_id=aid, as_of=stamp, cash=cash,
                              positions=[dict(symbol="SPY", qty=qty, avg_cost=100)])
                assert not err
            if not import_first:
                _, err = _call(c, "import_broker_executions", **IDENT, account_id=aid, executions=[FILL])
                assert not err
            h, err = _call(c, "get_account", **IDENT, account_id=aid)
            assert not err and h["reconciliation"]["complete"]
            assert h["cash"] == 799.5 and h["positions"][0]["qty"] == 3
            assert h["open_breaks"] == h["pending_breaks"] == 0
            lag = db.portfolio_snapshots.find_one({"account_id": aid,
                "as_of": dt.datetime(2024, 6, 4, 21, tzinfo=dt.timezone.utc)})
            breaks = list(db.reconciliation_breaks.find({"snapshot_id": lag["_id"]}))
            assert len(breaks) == 2
            assert all(b["status"] == "resolved" and b["resolution"]["type"] == "caught_up" for b in breaks)
