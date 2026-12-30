"""Operations behind the MCP tools that go beyond paper trading: the watch list, uploading a real
account's holdings, detailed per-symbol predictions, account read models, and the two-step
confirmation used by the watch-list changes (holdings uploads apply directly, after validation).

Two-step confirmation: a changing tool called without ``confirm_token`` only *previews* — it
validates everything, describes exactly what would happen, and issues a single-use token bound to
those exact arguments (15 minutes). The agent shows the preview to the user and, once they agree,
calls again with the same arguments and the token. Different arguments, an expired or a used
token are refused.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import secrets

from pymongo import ReturnDocument
from pymongo.database import Database

from . import ingestion, sessions
from .models import SYMBOL_PATTERN, AssetClass
from .accounts.schemas import BrokerExecution, UnclassifiedCash, source_timestamp

UTC = dt.timezone.utc
CONFIRM_TTL = dt.timedelta(minutes=15)
INSTRUMENT_TYPES = {"EQUITY": AssetClass.equity, "ETF": AssetClass.etf, "MUTUALFUND": AssetClass.mutual_fund,
                    "INDEX": AssetClass.index, "FUTURE": AssetClass.future, "CURRENCY": AssetClass.fx}
TRADABLE_CLASSES = (AssetClass.equity, AssetClass.etf)   # the outlook covers equities and ETFs
# Inputs the service itself needs, whatever the watch list: SPY's bars are the session clock for the
# outlook and paper accounts, ^IRX is the cash rate, SPY/QQQ/QQQM are the research benchmarks.
REQUIRED_SYMBOLS = ("SPY", "^IRX", "QQQ", "QQQM")


class OpError(ValueError):
    """A refused operation; the message says why and what to do."""


# --- confirmation ------------------------------------------------------------------------------

def _args_hash(tool: str, args: dict) -> str:
    return hashlib.sha256(json.dumps([tool, args], sort_keys=True, default=str).encode()).hexdigest()


def issue_token(db: Database, tool: str, args: dict, ident: dict, now: dt.datetime) -> dict:
    token = secrets.token_urlsafe(16)
    db.mcp_confirmations.insert_one({"_id": token, "tool": tool, "args_hash": _args_hash(tool, args), "args": args,
                                     **ident, "created_at": now, "expires_at": now + CONFIRM_TTL, "used_at": None})
    return {"confirm_token": token, "expires_at": (now + CONFIRM_TTL).isoformat(),
            "next_step": "Show this preview to the user. Only if they confirm, call the same tool again with the "
                         "same arguments plus confirm_token."}


def redeem_token(db: Database, token: str, tool: str, args: dict, now: dt.datetime) -> dict:
    """Mark the token used (atomically) if it matches this tool and these exact arguments."""
    doc = db.mcp_confirmations.find_one_and_update(
        {"_id": token, "used_at": None, "expires_at": {"$gt": now}},
        {"$set": {"used_at": now}}, return_document=ReturnDocument.AFTER)
    if doc is None:
        raise OpError("confirm_token is unknown, expired or already used; call without it for a new preview")
    if doc["tool"] != tool or doc["args_hash"] != _args_hash(tool, args):
        db.mcp_confirmations.update_one({"_id": token}, {"$set": {"used_at": None}})
        raise OpError("confirm_token was issued for different arguments; call without it for a new preview")
    return doc


def release_token(db: Database, token: str) -> None:
    """The confirmed operation failed: let the user retry with the same token while it is valid."""
    db.mcp_confirmations.update_one({"_id": token}, {"$set": {"used_at": None}})


# --- watch list --------------------------------------------------------------------------------

def normalize_symbol(symbol: str) -> str:
    import re
    s = (symbol or "").strip().upper()
    if not re.fullmatch(SYMBOL_PATTERN, s):
        raise OpError(f"{symbol!r} is not a valid ticker (letters, digits, '.', '-', '=' or a leading '^')")
    return s


def _last_bar(db: Database, symbol: str) -> dict | None:
    return db.bars.find_one({"symbol": symbol, "interval": "1d"}, {"session": 1, "c": 1}, sort=[("session", -1)])


def watchlist(db: Database) -> dict:
    rows, removed = [], []
    for s in db.symbols.find().sort("_id", 1):
        b = _last_bar(db, s["_id"])
        row = {"symbol": s["_id"], "name": s.get("name"), "asset_class": s.get("asset_class"),
               "groups": s.get("groups", []), "tradable": s.get("tradable", True), "shortable": s.get("shortable", False),
               "last_session": b["session"].date().isoformat() if b else None, "last_close": b["c"] if b else None,
               "quarantined": (s.get("quarantine") or {}).get("reason")}
        (rows if s.get("enabled", True) else removed).append(row)
    return {"watched": rows, "removed": removed}


def _lookup(fetcher, symbol: str, now: dt.datetime) -> dict:
    """What Yahoo knows about the ticker (instrument type, name, exchange); refuses unknown tickers."""
    try:
        payload = fetcher.fetch_chart(symbol, "1d", int((now - dt.timedelta(days=10)).timestamp()), int(now.timestamp()))
        meta = payload["chart"]["result"][0]["meta"]
    except Exception as e:
        raise OpError(f"could not find {symbol} at the price source (Yahoo): {e}")
    itype = meta.get("instrumentType")
    if itype not in INSTRUMENT_TYPES:
        raise OpError(f"{symbol} is a {itype or 'unknown instrument type'}; supported: {', '.join(INSTRUMENT_TYPES)}")
    return {"name": meta.get("longName") or meta.get("shortName"), "asset_class": INSTRUMENT_TYPES[itype].value,
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"), "currency": meta.get("currency"),
            "last_price": meta.get("regularMarketPrice")}


def preview_add(db: Database, fetcher, symbol: str, now: dt.datetime) -> dict:
    sym = normalize_symbol(symbol)
    existing = db.symbols.find_one({"_id": sym})
    if existing and existing.get("enabled", True):
        raise OpError(f"{sym} is already on the watch list")
    info = _lookup(fetcher, sym, now)
    has_bars = _last_bar(db, sym) is not None
    tradable = AssetClass(info["asset_class"]) in TRADABLE_CLASSES
    return {"symbol": sym, "action": "re-enable" if existing else "add", **info,
            "will": [("Re-enable" if existing else "Add") + f" {sym} ({info['name']}, {info['asset_class']}) to the watch list",
                     "Load its daily history from the price source" if not has_bars else "Bring its stored daily history up to date",
                     ("It appears in the six-month outlook built after the next close; until then get_prediction "
                      "gives live strategy decisions, ATR levels and odds" if tradable
                      else f"As a {info['asset_class']} it is tracked for prices only (the outlook covers equities and ETFs)")]}


def apply_add(db: Database, fetcher, settings, symbol: str, now: dt.datetime) -> dict:
    p = preview_add(db, fetcher, symbol, now)
    sym = p["symbol"]
    tradable = AssetClass(p["asset_class"]) in TRADABLE_CLASSES
    if p["action"] == "re-enable":
        db.symbols.update_one({"_id": sym}, {"$set": {"enabled": True, "re_enabled_at": now}})
    else:
        db.symbols.insert_one({"_id": sym, "name": p["name"], "asset_class": p["asset_class"], "sector": None,
                               "groups": [], "factors": [], "tradable": tradable, "enabled": True, "priority": 1,
                               "shortable": False, "ca_version": 0, "created_at": now, "added_via": "mcp"})
    kw = dict(now=now, buffer=dt.timedelta(minutes=settings.ingest_buffer_minutes),
              overlap_tolerance=settings.overlap_tolerance, gap_threshold=settings.unexplained_gap_log_threshold)
    try:
        if _last_bar(db, sym) is None:
            r = ingestion.ingest(db, fetcher, symbol=sym, interval="1d",
                                 start=dt.datetime(1990, 1, 2, tzinfo=UTC), **kw)
        else:
            r = ingestion.update(db, fetcher, symbol=sym, interval="1d", **kw)
        history = {"status": "loaded", "bars_added": r.upserted, "bars_total": db.bars.count_documents(
            {"symbol": sym, "interval": "1d"})}
    except Exception as e:
        if _last_bar(db, sym) is None:
            # No history at all: the tick only updates symbols that have bars, so undo the addition and fail;
            # the same call can simply be retried.
            if p["action"] == "re-enable":
                db.symbols.update_one({"_id": sym}, {"$set": {"enabled": False}, "$unset": {"re_enabled_at": ""}})
            else:
                db.symbols.delete_one({"_id": sym, "added_via": "mcp", "created_at": now})
            raise OpError(f"could not load {sym}'s price history ({type(e).__name__}: {e}); nothing was changed, "
                          "retry the same call")
        # Stored history exists, so the scheduled tick keeps updating it; report the failed refresh.
        history = {"status": "update_failed", "error": f"{type(e).__name__}: {e}",
                   "note": "earlier history is kept and the scheduled update retries"}
    return {"symbol": sym, "action": p["action"], "name": p["name"], "asset_class": p["asset_class"], "history": history}


def _holders(db: Database, sym: str, now: dt.datetime) -> tuple[list[dict], list[dict]]:
    """(paper accounts with open/filled orders in ``sym``, real accounts holding it)."""
    from .accounts.service import ledger_state
    paper = [{"account_id": o["account_id"], "order_id": str(o["_id"]), "status": o["status"]}
             for o in db.orders.find({"symbol": sym, "status": {"$in": ["open", "filled"]}})]
    real = []
    for a in db.accounts.find({"kind": {"$ne": "paper"}}, {"_id": 1}):
        qty = ledger_state(db, a["_id"], now).qty(sym)
        if abs(qty) > 1e-9:
            real.append({"account_id": a["_id"], "qty": qty})
    return paper, real


def needs_prices(db: Database, sym: str, session=None) -> list[str]:
    """Why the service must keep loading ``sym``'s prices even off the watch list (empty: it need not)."""
    why = []
    if sym in REQUIRED_SYMBOLS:
        why.append(f"the service needs it ({', '.join(REQUIRED_SYMBOLS)} are the session clock, cash rate and "
                   "research benchmarks)")
    held = sorted(db.orders.distinct("account_id", {"symbol": sym, "status": {"$in": ["open", "filled"]}},
                                     session=session))
    if held:
        why.append(f"paper accounts {', '.join(held)} have open orders or positions in it")
    return why


def release_kept_prices(db: Database) -> list[str]:
    """Stop loading prices for removed tickers that nothing needs any more (run by the tick)."""
    out = []
    for d in db.symbols.find({"enabled": False, "keep_prices": True}, {"_id": 1}):
        sym = d["_id"]

        def txn(session, sym=sym):
            # Check and release together; order placement writes the symbol document in its own transaction,
            # so a concurrent new order conflicts with this one and the retry sees it.
            if needs_prices(db, sym, session):
                return False
            db.symbols.update_one({"_id": sym, "enabled": False}, {"$set": {"keep_prices": False}}, session=session)
            return True

        with db.client.start_session() as s:
            if s.with_transaction(txn):
                out.append(sym)
    return out


def preview_remove(db: Database, symbol: str, now: dt.datetime) -> dict:
    sym = normalize_symbol(symbol)
    doc = db.symbols.find_one({"_id": sym})
    if doc is None:
        raise OpError(f"{sym} is not a known ticker")
    warnings = [] if doc.get("enabled", True) else [f"{sym} was already off the watch list"]
    warnings += [f"its prices keep loading because {w}" for w in needs_prices(db, sym)]
    paper, real = _holders(db, sym, now)
    warnings += [f"{r['account_id']} holds {r['qty']:g} {sym}; its value will be marked at the last stored close "
                 f"and no new prices or protective alerts will arrive" for r in real if not needs_prices(db, sym)]
    return {"symbol": sym, "action": "remove", "will": [
        f"Stop tracking {sym}: no new prices, no outlook rows, no paper orders",
        "Keep its stored price history (re-adding it later resumes from there)"], "warnings": warnings}


def apply_remove(db: Database, symbol: str, now: dt.datetime) -> dict:
    """Take the symbol off the watch list (never refused). If anything still needs its prices (the service,
    or paper orders/positions), they keep loading (``keep_prices``) until the tick finds nothing needs them.
    Paper order placement writes the symbol document in its own transaction, so a concurrent order and this
    removal serialize, and whichever lands second sees the other."""
    p = preview_remove(db, symbol, now)
    sym = p["symbol"]

    def txn(session):
        keep = bool(needs_prices(db, sym, session))
        db.symbols.update_one({"_id": sym}, {"$set": {"enabled": False, "removed_at": now, "keep_prices": keep}},
                              session=session)

    with db.client.start_session() as s:
        s.with_transaction(txn)
    return {"symbol": sym, "action": "removed", "warnings": p["warnings"]}


# --- real-account holdings ---------------------------------------------------------------------

def parse_as_of(as_of: str) -> dt.datetime:
    """An ISO datetime (UTC if no offset), or a date meaning that day's close (or end of day if closed)."""
    try:
        if len(as_of.strip()) == 10:
            d = dt.date.fromisoformat(as_of.strip())
            return sessions.session_bounds(d)[1] if sessions.is_session(d) else dt.datetime.combine(
                d, dt.time(23, 59, 59), UTC)
        t = dt.datetime.fromisoformat(as_of.strip().replace("Z", "+00:00"))
    except ValueError:
        raise OpError(f"{as_of!r} is not an ISO date or datetime")
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _opt_time(v: str | None) -> dt.datetime | None:
    return parse_as_of(v) if v not in (None, "") else None


def _num(name: str, v, *, positive: bool = False) -> float | None:
    import math
    if v is None:
        return None
    x = float(v)
    if not math.isfinite(x) or (positive and x <= 0):
        raise OpError(f"{name} must be a {'positive' if positive else 'finite'} number")
    return x


def _clean_positions(positions: list[dict]) -> list[dict]:
    """Validated before anything is saved. Optional institution fields are kept only when given."""
    out = []
    for p in positions:
        sym = normalize_symbol(p["symbol"])
        row = {"symbol": sym, "qty": _num(f"{sym}: qty", p["qty"]),
               "avg_cost": _num(f"{sym}: avg_cost", p.get("avg_cost"), positive=True)}
        price = _num(f"{sym}: institution_price", p.get("institution_price"), positive=True)
        value = _num(f"{sym}: institution_value", p.get("institution_value"))
        when = source_timestamp(p.get("institution_price_as_of"))
        row.update({k: v for k, v in (("institution_price", price), ("institution_value", value),
                                      ("institution_price_as_of", when)) if v is not None})
        out.append(row)
    return out


def apply_holdings(db: Database, account_id: str, *, positions: list[dict], now: dt.datetime,
                   as_of: str | None = None, cash: float | None = None, account_name: str | None = None,
                   retrieved_at: str | None = None, source: str | None = None, cash_as_of: str | None = None,
                   available_to_withdraw: float | None = None,
                   unclassified_cash: list[dict] | None = None) -> dict:
    """Validate, then store a real account's holdings (creating the account when ``account_name`` is given).
    Unknown values stay unknown: cash None is not zero, a missing institution timestamp is not invented."""
    import re
    from .accounts import service
    inst = _opt_time(as_of)
    retrieved = _opt_time(retrieved_at) or now
    for name, t in (("as_of", inst), ("retrieved_at", retrieved)):
        if t is not None and t > now + dt.timedelta(minutes=5):
            raise OpError(f"{name} is in the future")
    cash = _num("cash", cash)
    atw = _num("available_to_withdraw", available_to_withdraw)
    # Compatibility with clients still advertising the earlier upload schema. A Plaid
    # CUR:ISO source row is evidence of currency, never proof of CORE cash or a security.
    securities, legacy_cash = [], []
    for p in positions:
        if source == "plaid" and re.fullmatch(r"CUR:[A-Z]{3}", p["symbol"]):
            if p.get("avg_cost") is not None or p.get("institution_value") is None:
                raise OpError("CUR:ISO observations require institution_value and must not have avg_cost")
            legacy_cash.append({"instrument_type": "currency", "symbol": p["symbol"],
                                "currency": p["symbol"][4:], "quantity": p["qty"],
                                **{k: p[k] for k in ("institution_price", "institution_price_as_of", "institution_value")
                                   if p.get(k) is not None}})
        else:
            securities.append(p)
    pos = _clean_positions(securities)
    observations = [UnclassifiedCash.model_validate(p).model_dump(mode="json", exclude_none=True)
                    for p in [*(unclassified_cash or []), *legacy_cash]]
    if len({p.get("security_id") or p["symbol"] for p in observations}) != len(observations):
        raise OpError("each unclassified cash security_id may appear once per snapshot")
    if len({p["symbol"] for p in pos}) != len(pos):
        raise OpError("each symbol may appear once (add up the lots)")
    acc = db.accounts.find_one({"_id": account_id})
    if acc is None:
        if not account_name:
            raise OpError(f"account {account_id} does not exist; pass account_name to create it with this upload")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", account_id):
            raise OpError("account_id: lowercase letters, digits, - or _ (2-41 characters)")
        if any(p["avg_cost"] is None for p in pos):
            raise OpError("the first upload is the opening balance and needs avg_cost for every position")
        service.create_account(db, account_id=account_id, name=account_name, now=now)
    elif acc.get("kind") == "paper":
        raise OpError(f"{account_id} is a paper account; holdings are uploaded to real accounts only")
    try:
        res = service.upload_snapshot(db, account_id, as_of=inst, cash=cash, positions=pos, opening=False, now=now,
                                      retrieved_at=retrieved, source=source, available_to_withdraw=atw,
                                      cash_as_of=_opt_time(cash_as_of), unclassified_cash=observations)
    except service.AccountError as e:
        raise OpError(str(e))
    watched = {s_["_id"] for s_ in db.symbols.find({"enabled": {"$ne": False}}, {"_id": 1})}
    unwatched = sorted({p["symbol"] for p in pos} - watched)
    snap = res["snapshot"]
    br = lambda st: [{"id": str(b["_id"]), "symbol": "cash" if b["symbol"] == "$CASH" else b["symbol"], "expected": b["expected"],  # noqa: E731
                      "reported": b["reported"], "diff": b["diff"], **({"reason": b["reason"]} if b.get("reason") else {})}
                     for b in res["breaks"] if b["status"] == st]
    return {"account_id": account_id, "snapshot_id": str(snap["_id"]), "opening_balance": snap["opening"],
            "time_basis": snap["time_basis"], "institution_as_of": snap["institution_as_of"],
            "retrieved_at": snap["retrieved_at"], "cash_reported": snap["cash_known"],
            "open_breaks": br("open"), "pending_breaks": br("pending"),
            "not_on_watch_list": unwatched,
            "holdings": jsonable(service.holdings(db, account_id, now))}


def import_broker_executions(db: Database, account_id: str, executions: list[dict], *, now: dt.datetime) -> dict:
    """Record confirmed broker fills, with exact required IDs, fees and timezone-aware times.

    No order is sent. Reuse the transactional ledger importer and reject ID conflicts. Snapshots,
    notices, distributions and vesting rows without complete fill details are not executions.
    """
    from .accounts import service
    acc = service.get_account(db, account_id)
    if acc.get("kind") == "paper":
        raise OpError("paper accounts only get fills from the simulator")
    if not 1 <= len(executions) <= 500:
        raise OpError("supply between 1 and 500 confirmed broker executions")
    items = []
    for item in executions:
        x = BrokerExecution.model_validate(item).model_dump()
        x["symbol"] = normalize_symbol(x["symbol"])
        if x["ts"] > now:
            raise OpError("broker execution ts cannot be in the future")
        items.append(x)
    result = service.add_executions(db, account_id, items, now=now)
    return {**result, "account_id": account_id, "holdings": jsonable(service.holdings(db, account_id, now))}


# --- predictions -------------------------------------------------------------------------------

def jsonable(x):
    """JSON-safe copy: dataclasses to dicts, ObjectIds/dates to strings, tuples to lists."""
    from bson import ObjectId
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return jsonable(dataclasses.asdict(x))
    if isinstance(x, dict):
        out = {("id" if k == "_id" else k): jsonable(v) for k, v in x.items()}
        return out
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    if isinstance(x, ObjectId):
        return str(x)
    if isinstance(x, (dt.datetime, dt.date)):
        return x.isoformat()
    if isinstance(x, float) and x != x:   # NaN is not JSON
        return None
    return x


def _ret(c, n: int):
    return float(c[-1] / c[-1 - n] - 1) if len(c) > n else None


def prediction(db: Database, symbol: str) -> dict:
    """Everything the service knows about where ``symbol`` may go: its latest outlook rows (both sides,
    with grade, plan and the six-month return distribution), today's strategy decisions, ATR levels
    with time-to-target odds, and recent price context."""
    from .levels import LevelsUnavailable, atr_levels
    from .outlook.build import latest_outlook
    from .strategies import all_specs, decide
    from .strategies.runner import load_view
    from .web.data import yearly_summary
    sym = normalize_symbol(symbol)
    doc = db.symbols.find_one({"_id": sym})
    if doc is None or not doc.get("enabled", True):
        raise OpError(f"{sym} is not on the watch list, so there is no data for it; add it with add_to_watchlist "
                      "(loads its history) and ask again")
    out: dict = {"symbol": sym, "name": doc.get("name"), "asset_class": doc.get("asset_class"),
                 "groups": doc.get("groups", []), "shortable": doc.get("shortable", False)}
    last = _last_bar(db, sym)
    if last is None:
        out["unavailable"] = "no price history loaded yet (it loads when the symbol is added; retry shortly)"
        return out
    asof = last["session"].date()
    full = load_view(db, sym, asof, lookback=0)
    c = full.c
    yr = [float(x) for d, x in zip(full.sessions, c) if d.year == asof.year]
    prev_year = [float(x) for d, x in zip(full.sessions, c) if d.year == asof.year - 1]
    import numpy as np
    hi, lo = np.asarray(full.h[-252:], dtype=float), np.asarray(full.l[-252:], dtype=float)
    out["price"] = {"asof": asof.isoformat(), "last_close": float(c[-1]), "basis": "split-adjusted",
                    "return_1m": _ret(c, 21), "return_3m": _ret(c, 63), "return_6m": _ret(c, 126),
                    "return_1y": _ret(c, 252), "return_ytd": (yr[-1] / prev_year[-1] - 1) if yr and prev_year else None,
                    "high_52w": float(np.nanmax(hi)), "low_52w": float(np.nanmin(lo)),   # intraday range
                    "sessions_on_file": len(c)}
    out["calendar_years"] = jsonable(yearly_summary(full)[:6])
    o = latest_outlook(db)
    if o is None:
        out["outlook"] = {"unavailable": "no outlook has been built yet"}
    else:
        rows = [r for r in o["rows"] if r["symbol"] == sym]
        out["outlook"] = jsonable({
            "asof": o["asof"], "run_id": o["run_id"], "placeable_until": o.get("placeable_until"),
            "horizon_end": o.get("horizon_end"), "cash_return_6m": o["cash_return_6m"], "cost_profile": o["cost_profile"],
            "rows": rows} if rows else {"asof": o["asof"], "unavailable": f"{sym} was not in the outlook built for "
                                        f"{o['asof']}; it is included from the next build"})
    view = load_view(db, sym, asof)
    out["strategy_decisions"] = [
        {"strategy": d.strategy, "direction": d.direction, "strength": d.strength, "reasons": list(d.reasons)}
        for d in (decide(view, spec) for spec in all_specs())]   # too little history -> an explicit hold
    from . import estimation
    sides = {}
    for side in ("long", "short"):
        try:
            lv = atr_levels(view, side)
        except LevelsUnavailable as e:
            sides[side] = {"unavailable": str(e)}
            continue
        est = estimation.ensemble_estimate(view, lv.entry_limit, lv.target, lv.stop, side)
        sides[side] = {"levels": jsonable(lv), "time_estimate": jsonable(est)}
    out["atr_levels_and_odds"] = sides
    from . import structure
    out["market_structure"] = jsonable(structure.compact(structure.analyze(full)))   # the chart's daily overlays
    out["notes"] = [
        "Outlook grades: A = calibrated signal of a validated strategy, B = calibrated signal of an unvalidated "
        "strategy, C = this symbol's own history for the same plan (a base rate, not a forecast), insufficient = no estimate.",
        "exp_return_6m and the 10th/90th percentiles are per position over 126 sessions after costs; idle capital earns T-bills.",
        "Strategy decisions and ATR odds are research output; no strategy is validated yet, so nothing here is a recommendation.",
    ]
    return out


ACCOUNT_ID = r"^[a-z0-9][a-z0-9_-]{1,40}$"


def create_paper_account(db: Database, *, account_id: str, name: str, starting_cash: float, risk_profile: str,
                         with_baseline: bool, created_by: dict, now) -> dict:
    """A paper account for an AI agent (policy "agent"), optionally with its own paired baseline account
    ("<id>-baseline", same cash and profiles, traded automatically by baseline_v1) so the agent's results
    can be compared like for like (get_performance)."""
    import re
    from .accounts.service import AccountError, NotFound
    from .paper import broker
    if not re.fullmatch(ACCOUNT_ID, account_id) or (with_baseline and len(account_id) > 32):
        raise OpError("account_id must be 2-41 lowercase letters, digits, '-' or '_' (at most 32 with a baseline)")
    if not 1_000 <= starting_cash <= 100_000_000:
        raise OpError("starting_cash must be between 1,000 and 100,000,000")
    cost = db.cost_profiles.find_one({"profile_id": "market"}, sort=[("version", -1)])
    if cost is None:
        raise OpError("no 'market' cost profile exists yet")
    base_id = f"{account_id}-baseline"
    if db.accounts.find_one({"_id": {"$in": [account_id, base_id]}}):
        raise OpError(f"{account_id} (or {base_id}) already exists; choose another account_id")
    made_base = False
    try:
        if with_baseline:
            broker.create_paper_account(db, account_id=base_id, name=f"{name} (baseline)", starting_cash=starting_cash,
                                        risk_profile=risk_profile, cost_profile=cost["_id"], policy="baseline_v1@1", now=now)
            made_base = True
            # an experiment's yardstick, not the service's canonical baseline (strategy accounts copy that one)
            db.accounts.update_one({"_id": base_id}, {"$set": {"experiment_of": account_id}})
        acc = broker.create_paper_account(db, account_id=account_id, name=name, starting_cash=starting_cash,
                                          risk_profile=risk_profile, cost_profile=cost["_id"], policy="agent", now=now,
                                          paired_baseline=base_id if with_baseline else None)
    except (AccountError, NotFound) as e:
        if made_base:          # only undo what this call created (a concurrent creator may own the other one)
            db.accounts.delete_one({"_id": base_id, "kind": "paper", "experiment_of": account_id})
            db.ledger_events.delete_many({"account_id": base_id})
        raise OpError(str(e)) from None
    db.accounts.update_one({"_id": account_id}, {"$set": {"created_by": created_by}})
    return jsonable({"account": {**acc, "created_by": created_by}, "baseline": base_id if with_baseline else None,
                     "first_session": "the next trading session (orders placed now fill from then)"})


def _struct_labels() -> dict:
    from .structure import FEATURE_LABELS
    return FEATURE_LABELS


def market_structure(db: Database, symbol: str, timeframe: str | None = None) -> dict:
    """Full market-structure evidence for one watched ticker (every confirmed pivot with its confirmation
    session, zones, trendlines, Fibonacci swings with alternatives, regression channels); research only."""
    from . import structure
    from .strategies.runner import load_view
    if timeframe is not None and timeframe not in structure.PARAMS:
        raise ValueError(f"timeframe must be one of {', '.join(structure.PARAMS)}")
    sym = normalize_symbol(symbol)
    doc = db.symbols.find_one({"_id": sym})
    if doc is None or not doc.get("enabled", True):
        raise OpError(f"{sym} is not on the watch list; add it with add_to_watchlist and ask again")
    last = _last_bar(db, sym)
    if last is None:
        raise OpError(f"{sym} has no price history loaded yet; retry shortly")
    res = structure.analyze(load_view(db, sym, last["session"].date(), lookback=0), detail=True)
    if timeframe:
        res["timeframes"] = {timeframe: res["timeframes"][timeframe]}
    return jsonable(res)


# --- learner ratings and the scoreboard ------------------------------------------------------------------

def recommendation(db: Database, symbol: str, side: str, recent: int = 30) -> dict:
    """Why one ticker/side has its rating, and how this ticker's recent recommendations scored."""
    from . import learner, scoring
    from .outlook.build import latest_outlook
    if side not in ("long", "short"):
        raise ValueError("side must be long or short")
    sym = normalize_symbol(symbol)
    o = latest_outlook(db)
    if o is None:
        raise ValueError("no outlook yet")
    row = next((r for r in o["rows"] if r["symbol"] == sym and r["side"] == side), None)
    if row is None:
        raise ValueError(f"{sym} {side} is not in the {o['asof']} outlook (is it on the watch list?)")
    learned = row.get("learned") or {}
    detail = (learned.get("sides") or {}).get(side)
    history = []
    for d in db.decision_log.find({"symbol": sym}, {"cost": 0}).sort("asof", -1).limit(recent):
        entry = {"asof": d["asof"], "source": d["source"], "learned_pick": d["recommenders"].get("learned"),
                 "site_pick": d["recommenders"].get("site")}
        for h in scoring.HORIZONS:
            r = (d.get("rewards") or {}).get(str(h)) or {}
            s = r.get(side) or {}
            entry[f"reward_{h}"] = s.get("reward") if s.get("status") == "resolved" else None
        m = ((d.get("mark") or {}).get(side) or {})
        entry["mark_now"] = m.get("reward")
        history.append(entry)
    ev = learner.latest_evaluation(db, {"_id": 0})
    return {"symbol": sym, "side": side, "asof": o["asof"], "rating": row.get("rating"),
            "evidence_grade": row["grade"],
            "prediction": ({"blended_score": detail["score"], "member_spread": detail["spread"],
                            "conviction": detail["conviction"], "by_horizon": detail["by_horizon"],
                            "contributions": detail["contributions"], "horizons_used": learned.get("horizons"),
                            "learned_pick_for_ticker": learned.get("action")} if detail else None),
            "learner": {"profile": learner.PROFILE.key, "status": (ev or {}).get("status", "unproven"),
                        "proof": (ev or {}).get("horizons"), "rule": learner.PROOF},
            "recent_scores": history,
            "how_to_read": ("Rewards are in (-1, 1): risk-adjusted excess return over T-bills after costs, "
                            "minus a drawdown penalty; abstaining scores -1. by_horizon is the predicted reward "
                            "at 21/63/126 sessions; contributions are each feature's effect on the blended score.")}


def scoreboard(db: Database, horizon: int) -> dict:
    from . import learner, scoring
    if horizon not in scoring.HORIZONS:
        raise ValueError(f"horizon must be one of {scoring.HORIZONS}")
    rows = scoring.ledger(db, str(horizon))
    live = scoring.ledger(db, str(horizon), source=scoring.LIVE)
    ev = learner.latest_evaluation(db, {"_id": 0})
    state = learner.latest_state(db)
    proven = [r["recommender"] for r in rows if r["verdict"] == "proven_good"]
    return {"horizon": horizon, "profile": scoring.PROFILE.key, "all": rows, "live_only": live,
            "paper_orders": scoring.paper_ledger(db),     # actual orders, each held to its own exit
            "learner": {"status": (ev or {}).get("status", "unproven"), "proof": (ev or {}).get("horizons"),
                        "version": state["version"] if state else None,
                        "trained": state["trained"] if state else None,
                        "strategy_weights": state["weights"] if state else None,
                        # learned per market-structure feature (structure.FEATURE_LABELS), updated by gradient descent
                        "structure_weights": ({k: {"label": _struct_labels().get(k, k), **v}
                                               for k, v in state["structure_weights"].items()}
                                              if state and state.get("structure_weights") else None)},
            "algorithms_sufficient": bool(proven) if rows else None,
            "note": ("No recommendation source is proven good at this horizon yet; candidate algorithms are "
                     "listed in docs/algorithms_backlog.md." if rows and not proven else None)}
