"""MCP server for the external AI decision-maker (plan §10, §D), mounted at ``/mcp``.

Streamable HTTP (stateless, JSON responses) with the official ``mcp`` SDK. Authentication is a
bearer token equal to one of the service's API keys. Every tool requires ``agent_id``, ``model_id``
and ``prompt_version``; every call is logged to ``agent_decisions`` (what was asked, what the agent
saw, what it did). Trading tools act only on **paper** accounts. Real-account tools import
broker observations and confirmed historical fills; they never place real orders.
"""

from __future__ import annotations

import datetime as dt
import hmac
from typing import Annotated, Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import mcp_research
from .accounts.schemas import BrokerExecution, UnclassifiedCash

# MCP tool hints (clients decide from these whether to ask the user before a call). Reads change nothing; the
# only destructive tools are removing a ticker from the watch list and cancelling a paper order. Every tool
# works on this service's own data, except add_to_watchlist, which also looks the ticker up at the price
# source (Yahoo), so it is the one open-world tool. Real accounts are never traded.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
from pydantic import BaseModel, Field
from pymongo.database import Database

INSTRUCTIONS = """Stocks service: a six-month stock outlook, simulated (paper) trading accounts, tracking of the
user's real brokerage accounts (e.g. Fidelity), and the watch list of tickers.

1. IDENTIFY YOURSELF ON EVERY CALL
Every tool requires these three arguments. They are logged exactly as sent.
  agent_id        A fixed name for your app, e.g. "chatgpt" or "claude-code".
  model_id        Your exact model identifier, but only if your runtime tells you what it is.
                  If it does not, send "unknown". Do not guess, and do not derive it from agent_id.
  prompt_version  "v1" unless the user gives you another version.
Example: {"agent_id": "chatgpt", "model_id": "unknown", "prompt_version": "v1"}

2. READING (safe, changes nothing)
  get_prediction    everything about one ticker: outlook, strategy signals, levels, recent returns
  get_outlook       the six-month outlook for every watched ticker, ranked by the learner's rating
  get_recommendation why one ticker/side has its rating: what pushed it up or down, and its record
  get_scoreboard    how every recommendation source has actually scored at 1, 3 and 6 months
  get_watchlist     the tickers being tracked
  list_accounts     real accounts and all paper accounts (best return first)
  get_account       one account's cash and positions
  get_performance   a paper account's return, drawdown and comparison with the baseline
  list_orders       a paper account's orders
  list_transactions any account's fills and cash entries (page with next_cursor)
  list_profiles     the risk and cost profiles an account can use

2b. RESEARCH (safe, changes nothing; run as many experiments as you like)
  list_strategies   every algorithm: parameters, status and its validation result
  run_strategy      any algorithm's decision (with reasons) for a ticker at any past close
  backtest          run an algorithm through the production backtester on chosen tickers, dates and
                    sizing/level parameters; returns metrics and comparisons with cash, SPY, QQQ
  forward_test      tune an algorithm's settings on the years before a test window, then judge them on
                    that window alone against buying and holding the same ticker over the same dates
  backtest_dow_quality_value  quarterly, point-in-time Dow quality/value portfolio versus SPY; reads
                    SEC filing facts and dated Dow membership, and fails if required data is missing
  simulate_trade    replay one entry/stop/target plan on real prices, after costs
  estimate_odds     time-to-target and target/stop-first odds for your own levels
  get_price_history daily OHLCV bars
  get_indicators    SMA/EMA, RSI, MACD, Bollinger, ATR, ADX, 52-week range, returns
  get_correlations  the tickers most correlated with one ticker (with lead/lag)
  get_score_history how a ticker's past recommendations actually scored
  get_research_report the strategy validation report and the sealed-holdout status
  get_performance_report the latest daily/weekly performance report
Backtests and simulations may use any dates, including the sealed holdout window kept for the
strategies' final validation; such a run carries a warning ("holdout_used"), is logged, and the
validation report discloses it.
  get_market_structure  swing highs/lows (with when each was confirmed), trend structure per timeframe,
                    support/resistance zones, trendlines, Fibonacci levels and regression channels.
                    Research evidence, not signals: no forecast or entry is published from it yet.
  get_links         website links, e.g. a chart with several calendar years overlaid
Most results include "links" to the website page showing the same data. Give the user these links
when seeing the chart or table would help.

3. UPLOADING HOLDINGS (no confirmation needed)
  upload_holdings   records a real account's current positions (and cash, if known). It is applied
                    immediately. Send only what the source says and omit what it does not:
                    - cash is the CORE cash position. If the source does not identify it, omit cash
                      (unknown is never zero). Plaid: balances.available is cash available to withdraw
                      -> send it as available_to_withdraw; balances.current is total value, not cash.
                    - as_of is the institution's timestamp; omit it if unknown. retrieved_at is when you
                      pulled the data.
                    The first upload is the opening balance (avg_cost required for every position; pass
                    account_name to create a new account). Later uploads are compared with the records:
                    differences are flagged for the user, never treated as trades; ones explained by
                    very recent fills are "pending" (feed delay). Report the result to the user.
                    Preserve unverified cash/currency rows in unclassified_cash, not positions or cash.
                    get_account keeps reported_snapshot separate from ledger positions; an accepted
                    snapshot is NOT proof of reconciliation. Check reconciliation.complete and missing.
  get_reconciliation Read an exact snapshot and its breaks using the returned snapshot_id.
  import_broker_executions Record confirmed broker fills with IDs, known fees and timezone-aware
                    execution timestamps. Never submit inferred trades or incomplete notices. Identical
                    records deduplicate; conflicting IDs are refused. This sends no real orders.

4. WATCH LIST
  add_to_watchlist   applied immediately, no confirmation: checks the ticker at the price source,
                     adds it and loads its daily history. Just do it when the user asks.
  remove_from_watchlist applied immediately, no confirmation: takes the ticker off the watch list (its
                     history is kept). If paper accounts or the service still need its prices, they
                     keep loading and the result carries a warning.
Nothing here asks for permission or blocks a request on policy grounds: where a rule would object,
the action goes ahead and the result carries "warnings". Read them and tell the user.

5. PAPER ORDERS (simulated money only; real accounts are never traded)
  create_paper_account  your own paper account (and, by default, a paired baseline account with the same
                     cash and limits, so get_performance can compare you with it). Use it freely.
  place_custom_paper_order  your own plan: entry limit, stop and target you choose, DAY order for the
                     next session, same risk limits, costs and simulated fills as every other order.
  place_paper_order  needs a unique idempotency_key (8+ characters; reusing it returns the same
                     order) and a short rationale. It buys or shorts at the outlook row's entry
                     limit, with that row's stop and target, for the next trading session only.
                     It is refused after the row's placeable_until time, above the account's risk
                     limits, or if the ticker already has an open order or position there.
  cancel_order       cancels an order before its session opens.

6. READING THE OUTLOOK
Grades: A = signal from a validated strategy; B = calibrated signal, strategy not validated;
C = this ticker's own history only (a base rate, not a forecast); insufficient = no estimate.
Only grade A rows (validated: true) come from a validated strategy; present every other row as
research, not as a recommendation.

7. THE RATING (the statistical view, so you do not have to work out the statistics)
Each row has a "rating": a learner that scores every recommendation against what the market then did
(1, 3 and 6 months later, risk-adjusted, after costs) and keeps re-weighting, by gradient descent, the
strategies and the market-structure features (swing trends, support/resistance distance, Fibonacci
retracement, regression deviation; see get_market_structure) from those results. rating.grade (A-D) and rating.conviction (0-100) summarise it; rating.reasons say what moved
it. rating.status is "unproven" until it has beaten the plain equal-weight ensemble on live data with
statistical confidence -- say so when you use an unproven rating. "fallback" means it was disproven
and is suspended; "insufficient" means it has not learned enough yet.
Your job is the part the numbers cannot see: match the ratings against news, rumours, earnings,
macro events and the overall market, and tell the user where they agree and where they disagree."""


SecContactEmail = Annotated[str, Field(
    max_length=254,
    pattern=r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
            r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$",
    description="Monitored email sent to the SEC on filing requests when the server has no configured contact.",
)]
AgentId = Annotated[str, Field(description='Stable name of the calling client or agent, e.g. "chatgpt".')]
ModelId = Annotated[str, Field(description='Exact model identifier if your runtime metadata provides it; '
                                           'otherwise "unknown". Never guess or infer it from the agent name.')]
PromptVersion = Annotated[str, Field(description='Version of the instructions the agent runs under, e.g. "v1".')]


class Holding(BaseModel):
    """One position in an uploaded brokerage snapshot."""
    symbol: str = Field(description="ticker, e.g. NVDA (Plaid: security.ticker_symbol)")
    qty: float = Field(description="shares held, negative for a short (Plaid: holding.quantity)")
    avg_cost: float | None = Field(default=None, gt=0, description="average cost per share (Plaid: cost_basis / "
                                   "quantity); required on the first upload, otherwise optional")
    institution_price: float | None = Field(default=None, gt=0, description="price the source valued the holding at "
                                            "(Plaid: institution_price); stored for reference, not used for valuation")
    institution_price_as_of: str | None = Field(default=None, description="when that price applied (Plaid: "
                                                "institution_price_as_of); omit or null if unknown, never guess")
    institution_value: float | None = Field(default=None, description="value the source reported (Plaid: "
                                            "institution_value); stored for reference")


class _Auth:
    """ASGI wrapper: Authorization: Bearer <API key> (constant-time compare) or an OAuth access token the
    owner approved on the website (web/oauth.py). A 401 points clients at the OAuth discovery document."""

    def __init__(self, app, keys: list[str], get_db=None, get_origin=None):
        self.app, self.keys = app, [k.encode() for k in keys]
        self.get_db, self.get_origin = get_db, get_origin

    async def _oauth_ok(self, token: bytes) -> bool:
        origin = self.get_origin() if self.get_origin else ""
        if not (origin and self.get_db and token):
            return False
        from anyio import to_thread
        from .web.oauth import valid_access_token
        return await to_thread.run_sync(valid_access_token, self.get_db(), token.decode("utf-8", "replace"),
                                        origin + "/mcp")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"")
            token = auth[7:].strip() if auth[:7].lower() == b"bearer " else b""
            if not any(hmac.compare_digest(token, k) for k in self.keys) and not await self._oauth_ok(token):
                origin = self.get_origin() if self.get_origin else ""
                challenge = (f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'.encode()
                             if origin else b"Bearer")
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"www-authenticate", challenge)]})
                await send({"type": "http.response.body", "body": b'{"detail":"missing or invalid bearer token"}'})
                return
        await self.app(scope, receive, send)


class McpPath:
    """Serve ``/mcp`` itself (no 307 to ``/mcp/``): some MCP clients do not follow redirects on POST."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _clean(x: Any) -> Any:
    """JSON-safe copy (ObjectIds and datetimes to strings, ``_id`` to ``id``)."""
    from .mcp_ops import jsonable
    return jsonable(x)


def _site(ctx) -> str:
    """Public base URL of this deployment, from the MCP request (honouring the proxy's forwarded headers)."""
    req = getattr(getattr(ctx, "request_context", None), "request", None) if ctx is not None else None
    if req is None:
        raise ValueError("links need the HTTP request; not available on this transport")
    proto = (req.headers.get("x-forwarded-proto") or req.url.scheme).split(",")[0].strip()
    host = (req.headers.get("x-forwarded-host") or req.headers.get("host") or req.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _profile_values(doc: dict | None, cls) -> dict | None:
    """The profile's numeric fields, or None when the profile is missing or incomplete (never guessed)."""
    fields = cls.__dataclass_fields__
    return {k: doc[k] for k in fields} if doc and all(k in doc for k in fields) else None


def cost_values(doc: dict | None) -> dict | None:
    from .sim.costs import CostProfile
    return _profile_values(doc, CostProfile)


def risk_values(doc: dict | None) -> dict | None:
    from .accounts.risk import RiskProfile
    return _profile_values(doc, RiskProfile)


def build_mcp(get_db, get_fetcher=None, get_settings=None) -> FastMCP:
    from . import mcp_ops
    from .web import links as L

    mcp = FastMCP("stocks-paper", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
                  streamable_http_path="/",
                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    def log(tool: str, ident: dict, args: dict, result: dict, *, account_id: str | None = None,
            duration_ms: float | None = None) -> None:
        db: Database = get_db()
        db.agent_decisions.insert_one({"ts": _now(), "tool": tool, "account_id": account_id, **ident,
                                       "args": args, "result": result, "duration_ms": duration_ms})

    def audited(tool: str, idn: dict, args: dict, fn):
        """Run ``fn()``; every outcome, including validation errors and refusals, is logged with the
        caller's identity before the result or error is returned (identity itself is checked first)."""
        import time
        t0 = time.perf_counter()
        try:
            res, summary = fn()
        except Exception as e:
            log(tool, idn, args, {"error": f"{type(e).__name__}: {e}"}, account_id=args.get("account_id"),
                duration_ms=(time.perf_counter() - t0) * 1000)
            raise
        log(tool, idn, args, summary, account_id=args.get("account_id"), duration_ms=(time.perf_counter() - t0) * 1000)
        return res

    def ident(agent_id, model_id, prompt_version) -> dict:
        d = {"agent_id": agent_id, "model_id": model_id, "prompt_version": prompt_version}
        if not all(isinstance(v, str) and v.strip() for v in d.values()):
            raise ValueError('agent_id, model_id and prompt_version are required (model_id: your exact model '
                             'identifier if your runtime provides it, otherwise "unknown")')
        return d

    def account(db: Database, account_id: str) -> dict:
        acc = db.accounts.find_one({"_id": account_id})
        if acc is None:
            raise ValueError(f"account {account_id} not found; list_accounts shows them")
        return acc

    def paper(db: Database, account_id: str) -> dict:
        acc = account(db, account_id)
        if acc.get("kind") != "paper":
            raise ValueError(f"{account_id} is a real account; this tool only acts on paper accounts")
        return acc

    def url(ctx, path: str) -> str:
        return L.absolute(_site(ctx), path)

    def confirmed(tool: str, idn: dict, args: dict, confirm_token: str | None, preview, apply):
        """Two-step change: without a token, preview + token; with it, apply exactly the previewed change."""
        db = get_db()

        def run():
            now = _now()
            if not confirm_token:
                p = preview(now)
                tok = mcp_ops.issue_token(db, tool, args, idn, now)
                res = {"status": "preview — nothing has changed yet", "preview": p, **tok}
                return res, {"preview": p, "token": tok["confirm_token"]}
            doc = mcp_ops.redeem_token(db, confirm_token, tool, args, now)
            try:
                out = apply(now)
            except Exception:
                mcp_ops.release_token(db, doc["_id"])
                raise
            return {"status": "done", **out}, {"applied": True, "token": doc["_id"]}

        return audited(tool, idn, {**args, "confirm_token": confirm_token}, run)

    def account_links(ctx, acc: dict) -> dict:
        return {"account": url(ctx, L.account(acc["_id"], acc.get("kind", "real")))}

    # --- outlook and predictions -----------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    def get_outlook(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, ctx: Context, side: str | None = None,
                    min_grade: str = "C", limit: int = 50) -> dict:
        """Latest six-month outlook rows ranked by the learner's rating, with each row's plan, evidence grade
        and rating (grade A-D, conviction 0-100, status unproven/proven/fallback/insufficient, reasons)."""
        from .outlook.build import GRADE_ORDER, latest_outlook
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            o = latest_outlook(get_db())
            if o is None:
                raise ValueError("no outlook yet")
            rows = [r for r in o["rows"] if (side is None or r["side"] == side)
                    and GRADE_ORDER[r["grade"]] <= GRADE_ORDER.get(min_grade, 3)][: max(1, min(limit, 200))]
            keep = ("symbol", "side", "grade", "source", "plan", "exp_return_6m", "exp_excess_6m", "p10_return_6m",
                    "p90_return_6m", "signals", "reasons", "rating")
            res = _clean({"asof": o["asof"], "run_id": o["run_id"], "placeable_until": o.get("placeable_until"),
                          "cash_return_6m": o["cash_return_6m"], "cost_profile": o["cost_profile"],
                          "cost": o.get("cost"),   # the profile's values the outlook was built with
                          "rows": [{**{k: r.get(k) for k in keep}, "link": url(ctx, L.symbol(r["symbol"]))} for r in rows],
                          "links": {"outlook": url(ctx, L.outlook(side if side in ("long", "short") else None))}})
            return res, {"observation": res}   # exactly what the agent received, incl. the outlook run id

        return audited("get_outlook", idn, {"side": side, "min_grade": min_grade, "limit": limit}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_prediction(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str, ctx: Context) -> dict:
        """Detailed prediction for one watched ticker: its outlook rows for both sides (grade, entry/stop/target
        plan, expected six-month return with 10th/90th percentiles, P(win), outcome odds, base rate, umpire
        votes), today's decision of every strategy with reasons, ATR levels with time-to-target odds, recent
        returns, 52-week range and calendar-year returns, plus links to its chart. Tickers not on the watch
        list must be added first (add_to_watchlist)."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            res = mcp_ops.prediction(get_db(), symbol)
            sym = res["symbol"]
            years = [y["year"] for y in res.get("calendar_years", [])][:3]
            res["links"] = {"chart": url(ctx, L.symbol(sym)), "chart_5y": url(ctx, L.symbol(sym, range="5Y")),
                            **({"compare_recent_years": url(ctx, L.symbol(sym, compare=years))} if years else {}),
                            "outlook": url(ctx, L.outlook())}
            res = _clean(res)
            return res, {"symbol": sym, "outlook_asof": (res.get("outlook") or {}).get("asof")}

        return audited("get_prediction", idn, {"symbol": symbol}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_market_structure(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                             ctx: Context, timeframe: str | None = None) -> dict:
        """Market structure of one watched ticker at its last completed session: every confirmed swing high/low
        with the session it was confirmed (never before), higher-high/lower-low labels and the trend per
        timeframe (daily, weekly, monthly; timeframe= narrows it) with disagreements, support/resistance zones
        with touches and distance, trendlines, Fibonacci retracements/extensions with their anchor rule and
        alternatives, and 63/252-session log-price regression channels. Research evidence, not trade signals:
        forecasts and entries from it are unpublished until validated. get_prediction has a compact version."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            res = mcp_ops.market_structure(get_db(), symbol, timeframe)
            res["links"] = {"chart": url(ctx, L.symbol(res["symbol"]))}
            return res, {"symbol": res["symbol"], "asof": res["asof"], "timeframe": timeframe}

        return audited("get_market_structure", idn, {"symbol": symbol, "timeframe": timeframe}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_recommendation(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                           side: str, ctx: Context) -> dict:
        """Why one ticker/side has its current rating: the learner's blended predicted reward per horizon,
        conviction, the features that moved it most (with their effect), the learner's proof status, and
        how this ticker's recent recommendations actually scored."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            res = mcp_ops.recommendation(get_db(), symbol, side)
            res["links"] = {"chart": url(ctx, L.symbol(res["symbol"])), "outlook": url(ctx, L.outlook(side)),
                            "explanation": url(ctx, L.recommendation(res["asof"], res["symbol"], side)),
                            "performance": url(ctx, L.performance())}
            res = _clean(res)
            return res, {"symbol": res["symbol"], "side": side}

        return audited("get_recommendation", idn, {"symbol": symbol, "side": side}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_scoreboard(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, ctx: Context,
                       horizon: int = 21) -> dict:
        """How every recommendation source has scored against the market at one horizon (21, 63 or 126
        sessions): total and recent reward, hit rate, abstentions and a verdict (proven good / proven bad /
        undetermined); the learner's status per horizon; and each strategy's accumulated weight."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            res = _clean(mcp_ops.scoreboard(get_db(), horizon))
            res["links"] = {"performance": url(ctx, L.performance(horizon if horizon in (21, 63, 126) else None))}
            return res, {"horizon": horizon, "status": res["learner"]["status"]}

        return audited("get_scoreboard", idn, {"horizon": horizon}, run)

    # --- watch list ------------------------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    def get_watchlist(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, ctx: Context) -> dict:
        """Every watched symbol (asset class, groups, last close) and the symbols removed from the list."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            res = mcp_ops.watchlist(get_db())
            for r in res["watched"] + res["removed"]:
                r["link"] = url(ctx, L.symbol(r["symbol"]))
            res["links"] = {"dashboard": url(ctx, L.dashboard())}
            return _clean(res), {"watched": len(res["watched"])}

        return audited("get_watchlist", idn, {}, run)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def add_to_watchlist(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str, ctx: Context,
                               confirm_token: str | None = None) -> dict:
        """Add a ticker to the watch list, applied immediately (no confirmation): checks the ticker at the
        price source, adds it and loads its daily price history, so predictions and the outlook cover it.
        Refused, with nothing changed, if the ticker is unknown or its history cannot be loaded; retry then.
        confirm_token is accepted for older clients and ignored."""
        idn = ident(agent_id, model_id, prompt_version)
        sym = symbol.strip().upper()

        def run():
            res = mcp_ops.apply_add(get_db(), get_fetcher(), get_settings(), sym, _now())
            out = {"status": "done", **res, "links": {"chart": url(ctx, L.symbol(res["symbol"]))}}
            return out, {"applied": True, "symbol": res["symbol"]}

        import anyio   # the price-source lookup and history load run off the event loop
        return await anyio.to_thread.run_sync(lambda: audited("add_to_watchlist", idn, {"symbol": sym}, run))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    def remove_from_watchlist(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                              confirm_token: str | None = None) -> dict:
        """Remove a ticker from the watch list, applied immediately (no confirmation): it leaves the watch list
        and the outlook; its price history is kept and re-adding resumes from there. If paper accounts still
        hold it or the service needs it (SPY, ^IRX, benchmarks), its prices keep loading and the result says
        so in "warnings". confirm_token is accepted for older clients and ignored."""
        idn = ident(agent_id, model_id, prompt_version)
        sym = symbol.strip().upper()

        def run():
            res = mcp_ops.apply_remove(get_db(), sym, _now())
            return {"status": "done", **res}, {"applied": True, "symbol": sym, "warnings": res.get("warnings")}

        return audited("remove_from_watchlist", idn, {"symbol": sym}, run)

    # --- accounts --------------------------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    def list_accounts(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, ctx: Context,
                      kind: str | None = None) -> dict:
        """All accounts: the user's real accounts (holdings tracking) and every paper account (AI agent,
        baseline, one per strategy) with equity, return and activity, best paper return first. kind: real|paper."""
        from .accounts import service
        from .paper import read
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            out: dict = {}
            if kind in (None, "real"):
                real = []
                for a in db.accounts.find({"kind": {"$ne": "paper"}}).sort("_id", 1):
                    h = service.holdings(db, a["_id"], _now())
                    real.append({"account_id": a["_id"], "name": a.get("name"), "kind": "real", "cash": h["cash"],
                                 "equity": h["equity"], "positions": len(h["positions"]),
                                 "latest_snapshot": h["latest_snapshot"], "open_breaks": h["open_breaks"],
                                 "link": url(ctx, L.account(a["_id"], "real"))})
                out["real"] = real
            if kind in (None, "paper"):
                out["paper"] = [{**r, "link": url(ctx, L.account(r["account_id"], "paper"))} for r in read.summaries(db)]
            out["links"] = {"paper": url(ctx, L.paper()), "accounts": url(ctx, L.accounts())}
            return _clean(out), {"real": len(out.get("real", [])), "paper": len(out.get("paper", []))}

        return audited("list_accounts", idn, {"kind": kind}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_account(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, ctx: Context) -> dict:
        """One account. Paper: equity, cash, free buying power, reserved cash, positions, and the cost and risk
        profile values the account is charged and limited by. Real: holdings
        valued at the latest close, cash, latest snapshot and open reconciliation breaks."""
        from .accounts import service
        from .paper import read
        from .paper.broker import account_book
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            acc = account(db, account_id)
            now = _now()
            if acc.get("kind") == "paper":
                _, info = account_book(db, acc, now)
                cost = db.cost_profiles.find_one({"_id": acc["cost_profile"]})
                risk = db.risk_profiles.find_one({"_id": acc["risk_profile"]})
                res = {"account_id": account_id, "kind": "paper", "trades_for": read.kind_label(acc),
                       "starting_cash": acc["starting_cash"], "risk_profile": acc["risk_profile"],
                       # the values this account is actually charged and limited by (None = profile missing)
                       "cost_profile": acc["cost_profile"], "cost": cost_values(cost),
                       "risk_limits": risk_values(risk),
                       "last_session_executed": acc["last_session_executed"], "stalled": acc.get("stalled"), **info,
                       "holdings": service.holdings(db, account_id, now)["positions"]}
            else:
                res = {"kind": "real", **service.holdings(db, account_id, now)}
            res["links"] = account_links(ctx, acc)
            res = _clean(res)
            return res, {"observation": res}

        return audited("get_account", idn, {"account_id": account_id}, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_performance(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, ctx: Context,
                        baseline_account: str | None = None, points: int = 60) -> dict:
        """Paper account performance: total return, max drawdown, closed-order win rate and average, the most
        recent `points` equity points, and the paired comparison with its baseline (the matching baseline
        unless baseline_account is given) including the influence gate."""
        from .paper import read, report
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            acc = paper(db, account_id)
            res = read.performance(db, account_id, points=max(1, min(points, 2000)))
            if baseline_account:
                paper(db, baseline_account)
                res["comparison"] = {**report.compare(db, account_id, baseline_account), "pairing": "requested"}
            else:
                res["comparison"] = read.comparison(db, acc)
            res["links"] = account_links(ctx, acc)
            return _clean(res), {"sessions": res["sessions"]}

        return audited("get_performance", idn, {"account_id": account_id, "baseline_account": baseline_account,
                                                 "points": points}, run)

    @mcp.tool(annotations=READ_ONLY)
    def list_orders(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, ctx: Context,
                    status: str | None = None) -> dict:
        """Orders of a paper account (open, filled, closed, not_filled, cancelled), newest first."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            acc = paper(db, account_id)
            q = {"account_id": account_id, **({"status": status} if status else {})}
            orders = _clean(list(db.orders.find(q).sort("placed_at", -1).limit(200)))
            return {"orders": orders, "links": account_links(ctx, acc)}, {"order_ids": [x["id"] for x in orders]}

        return audited("list_orders", idn, {"account_id": account_id, "status": status}, run)

    @mcp.tool(annotations=READ_ONLY)
    def list_transactions(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, ctx: Context,
                          limit: int = 100, cursor: str | None = None) -> dict:
        """Transactions of any account, newest first: fills (buy/sell/short/cover with qty, price, fees) and
        ledger entries (opening balances, dividends, borrow fees, transfers, splits); `cash` is each entry's
        effect on cash. For older entries pass next_cursor back as cursor."""
        from .paper import read
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            acc = account(db, account_id)
            res = read.transactions(db, account_id, limit=limit, cursor=cursor)
            res["links"] = account_links(ctx, acc)
            return res, {"returned": len(res["transactions"])}

        return audited("list_transactions", idn, {"account_id": account_id, "limit": limit, "cursor": cursor}, run)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    def upload_holdings(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str,
                        positions: list[Holding], ctx: Context, as_of: str | None = None, cash: float | None = None,
                        retrieved_at: str | None = None, source: str | None = None, cash_as_of: str | None = None,
                        available_to_withdraw: float | None = None, account_name: str | None = None,
                        unclassified_cash: list[UnclassifiedCash] | None = None) -> dict:
        """Upload a real brokerage account's current holdings (e.g. Fidelity, directly or via Plaid). Applied
        immediately, no confirmation. Send only what the source actually says; unknown fields are omitted, never
        estimated:
        - positions: every holding (symbol, qty; avg_cost on the first upload; optional institution_price,
          institution_price_as_of, institution_value as reported).
        - as_of: the institution's timestamp for the holdings, if it gives one; omit if unknown.
        - retrieved_at: when you pulled the data (e.g. the Plaid request time); defaults to now.
        - source: e.g. "plaid", "fidelity_csv", "screenshot".
        - cash: the CORE cash position only if the source identifies it; otherwise omit (unknown is never zero).
          Plaid's balances.available is NOT core cash and balances.current is total account value, not cash.
        - available_to_withdraw: Plaid balances.available (stored separately with that meaning).
        - unclassified_cash: preserve source-labelled cash/currency holdings whose CORE identity is unknown.
          Evidence only: never counted as cash, a security position, equity or buying power. Do not use it for
          securities missing basis. Include every supported security in positions; an upload with these
          observations remains incomplete for reconciliation until classification is verified.
          Older clients may send Plaid CUR:ISO currency rows in positions with institution_value and no
          avg_cost; these are separated into observations, never promoted to CORE cash or securities.
        - account_name: needed only to create a new account.
        The first upload is the opening balance. Later uploads are reconciled with the records: differences are
        flagged as breaks to explain (never trades); a difference explained by fills recorded in the last few
        days that the source has not reflected yet is "pending" and resolves itself. Valuations that need cash
        report themselves incomplete while cash is unknown."""
        idn = ident(agent_id, model_id, prompt_version)
        pos = [p.model_dump(exclude_none=True) for p in positions]
        args = {"account_id": account_id, "as_of": as_of, "cash": cash, "positions": pos, "retrieved_at": retrieved_at,
                "source": source, "cash_as_of": cash_as_of, "available_to_withdraw": available_to_withdraw,
                "account_name": account_name,
                "unclassified_cash": [p.model_dump(mode="json", exclude_none=True) for p in (unclassified_cash or [])]}

        def run():
            res = mcp_ops.apply_holdings(get_db(), account_id, now=_now(), **{k: v for k, v in args.items()
                                                                              if k != "account_id"})
            res["links"] = {"account": url(ctx, L.account(account_id, "real"))}
            return _clean(res), {"snapshot_id": res["snapshot_id"], "opening_balance": res["opening_balance"],
                                 "cash_reported": res["cash_reported"], "open_breaks": len(res["open_breaks"]),
                                 "pending_breaks": len(res["pending_breaks"])}

        return audited("upload_holdings", idn, args, run)

    @mcp.tool(annotations=READ_ONLY)
    def get_reconciliation(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion,
                           account_id: str, ctx: Context, snapshot_id: str | None = None) -> dict:
        """Read a real account's reported snapshot and its reconciliation breaks (including pending/resolved).
        Defaults to latest effective snapshot; supply the upload's snapshot_id for exact readback. Broker
        positions and basis remain separate from the ledger. Complete does not verify tax lots or buying power.
        No snapshot changes trades or silently resolves differences."""
        from bson import ObjectId
        from .accounts import service
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            acc = account(db, account_id)
            if acc.get("kind") == "paper":
                raise ValueError("broker reconciliation is for real accounts only")
            q = {"account_id": account_id}
            if snapshot_id is not None:
                q["_id"] = ObjectId(snapshot_id)
            snap = db.portfolio_snapshots.find_one(q, sort=[("as_of", -1), ("_id", -1)])
            if snap is None and snapshot_id is not None:
                raise ValueError("snapshot not found in this account")
            breaks = [] if snap is None else list(db.reconciliation_breaks.find(
                {"account_id": account_id, "snapshot_id": snap["_id"]}).sort("symbol", 1))
            res = _clean({"account_id": account_id, "reported_snapshot": snap, "breaks": breaks,
                          "reconciliation": service.reconciliation_status(db, account_id, snap),
                          "links": account_links(ctx, acc)})
            return res, {"snapshot_id": str(snap["_id"]) if snap else None}

        return audited("get_reconciliation", idn, {"account_id": account_id, "snapshot_id": snapshot_id}, run)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                         idempotentHint=True, openWorldHint=False))
    def import_broker_executions(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion,
                                 account_id: str, executions: list[BrokerExecution], ctx: Context) -> dict:
        """Import CONFIRMED historical broker fills into an existing REAL account. This never sends an order.
        Requires broker exec_id, symbol, buy/sell/short/cover, quantity, price, known fees, actual timestamp with
        timezone and source. Do not invent these from holdings differences, notice prices, vesting or dividends.
        Identical IDs replay safely; changed fill details under an existing ID fail without overwriting history.
        Fills at/before the opening snapshot are refused (already included). Importing rechecks later snapshots;
        a reinvestment's distribution or other non-trade cash event must be reconciled separately, never invented.
        Applied immediately and audited; paper accounts are refused. Read back reconciliation before declaring sync."""
        idn = ident(agent_id, model_id, prompt_version)
        args = {"account_id": account_id, "executions": [x.model_dump() for x in executions]}

        def run():
            res = mcp_ops.import_broker_executions(get_db(), now=_now(), **args)
            res["links"] = {"account": url(ctx, L.account(account_id, "real"))}
            return _clean(res), {k: res[k] for k in ("inserted", "duplicates", "reconciled_snapshots")}

        return audited("import_broker_executions", idn, args, run)

    # --- paper orders ----------------------------------------------------------------------------


    # --- your own paper account and research tools (mcp_research) ------------------------------------------

    WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    def _research(name: str, idn: dict, args: dict, fn, summary=lambda r: {}):
        def run():
            res = fn()
            return res, summary(res)
        return audited(name, idn, args, run)

    @mcp.tool(annotations=WRITE)
    def create_paper_account(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str,
                             name: str, ctx: Context, starting_cash: float = 100_000.0, risk_profile: str = "default@1",
                             with_baseline: bool = True) -> dict:
        """Create your own paper (simulated) trading account. account_id: lowercase letters, digits, - or _.
        with_baseline (default true) also creates "<account_id>-baseline" with the same cash and limits, traded
        automatically by the reproducible baseline policy, so get_performance compares you with it fairly.
        risk_profile: see list_profiles. Trading starts with the next session."""
        idn = ident(agent_id, model_id, prompt_version)
        args = {"account_id": account_id, "name": name, "starting_cash": starting_cash, "risk_profile": risk_profile,
                "with_baseline": with_baseline}

        def run():
            res = mcp_ops.create_paper_account(get_db(), account_id=account_id, name=name, starting_cash=starting_cash,
                                               risk_profile=risk_profile, with_baseline=with_baseline,
                                               created_by=idn, now=_now())
            res["links"] = {"account": url(ctx, L.account(account_id, "paper"))}
            return res, {"account_id": account_id, "baseline": res["baseline"]}

        return audited("create_paper_account", idn, args, run)

    @mcp.tool(annotations=WRITE)
    def place_custom_paper_order(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str,
                                 symbol: str, side: str, qty: int, entry_limit: float, stop: float, target: float,
                                 idempotency_key: str, rationale: str) -> dict:
        """Place your own plan in a paper account: a DAY limit order for the next session at entry_limit, with
        your stop and target (long: stop < entry < target; short: target < entry < stop). The same rules as
        every paper order apply: watched symbols only, one open order/position per symbol, the account's risk
        limits and buying power, simulated fills with costs, dividends and borrow, and a 126-session time exit.
        Must be placed before the next session opens. Paper only: real accounts are never traded."""
        from .accounts.service import AccountError, NotFound
        from .paper.broker import place_custom_order
        idn = ident(agent_id, model_id, prompt_version)
        args = {"account_id": account_id, "symbol": symbol, "side": side, "qty": qty, "entry_limit": entry_limit,
                "stop": stop, "target": target, "idempotency_key": idempotency_key, "rationale": rationale}

        def run():
            if len(rationale.strip()) < 3 or len(idempotency_key) < 8:
                raise ValueError("a rationale and an idempotency_key of at least 8 characters are required")
            if side not in ("long", "short"):
                raise ValueError("side must be long or short")
            db = get_db()
            paper(db, account_id)
            sym = symbol.strip().upper()
            added = []
            if db.symbols.find_one({"_id": sym}) is None:      # an unknown ticker is added, not refused
                mcp_ops.apply_add(db, get_fetcher(), get_settings(), sym, _now())
                added.append(f"{sym} was not tracked; it was added to the watch list and its history loaded")
            try:
                res = place_custom_order(db, account_id, symbol=sym, side=side, qty=qty,
                                         entry_limit=entry_limit, stop=stop, target=target,
                                         idempotency_key=idempotency_key, decided_by={**idn, "rationale": rationale},
                                         now=_now())
            except (AccountError, NotFound) as e:
                return {"rejected": str(e)}, {"rejected": str(e)}
            o = res["order"]
            o["warnings"] = added + list(res.get("warnings") or [])
            return (_clean({**o, "replayed": res["replayed"]}),
                    {"order_id": str(o["_id"]), "replayed": res["replayed"], "warnings": o["warnings"]})

        return audited("place_custom_paper_order", idn, args, run)

    @mcp.tool(annotations=READ_ONLY)
    def list_profiles(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion) -> dict:
        """The risk profiles (position sizing and exposure limits) and cost profiles (commissions, spread,
        slippage, borrow) available to paper accounts."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("list_profiles", idn, {}, lambda: mcp_research.profiles(get_db()))

    @mcp.tool(annotations=READ_ONLY)
    def list_strategies(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion) -> dict:
        """Every algorithm the service runs (key, description, parameters, minimum history), its lifecycle
        status, and its latest validation result (gate checks, metrics, comparison with cash)."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("list_strategies", idn, {}, lambda: _clean(mcp_research.list_strategies(get_db())))

    @mcp.tool(annotations=READ_ONLY)
    def run_strategy(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                     strategy: str | None = None, asof: str | None = None) -> dict:
        """One algorithm's (or, without strategy, every algorithm's) decision for a watched ticker at the close
        of asof (YYYY-MM-DD; default the latest session): direction, strength and reasons, computed
        point-in-time exactly as the live outlook does. Strategy keys: list_strategies."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("run_strategy", idn, {"symbol": symbol, "strategy": strategy, "asof": asof},
                         lambda: _clean(mcp_research.run_strategy(get_db(), symbol, strategy, asof)))

    @mcp.tool(annotations=READ_ONLY)
    async def backtest(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, strategy: str, start: str,
                       end: str, symbols: list[str] | None = None, initial: float = 100_000.0, max_positions: int = 10,
                       risk_per_trade: float = 0.01, max_position_pct: float = 0.10, min_strength: float = 0.0,
                       allow_short: bool = True, entry_atr: float = 0.0, stop_atr: float = 2.0,
                       target_atr: float = 4.0) -> dict:
        """Backtest one algorithm with the production backtester: next-session limit entries at
        close - entry_atr x ATR(14), stop stop_atr x ATR and target target_atr x ATR away, a 126-session time
        exit, the market cost profile, borrow, dividends and T-bill interest on cash. symbols defaults to the
        whole tradable universe (max 100); at most 12 years per run. Returns CAGR, Sharpe, Sortino, drawdown,
        trades, win rate, exposure, turnover and comparisons (with bootstrap CIs) against cash, SPY, QQQ(M) and
        an equal-weight universe, plus sample trades and month-end equity. Runs that use the sealed holdout are
        allowed and carry a warning ("holdout_used")."""
        idn = ident(agent_id, model_id, prompt_version)
        kw = dict(symbols=symbols, start=start, end=end, initial=initial, max_positions=max_positions,
                  risk_per_trade=risk_per_trade, max_position_pct=max_position_pct, min_strength=min_strength,
                  allow_short=allow_short, entry_atr=entry_atr, stop_atr=stop_atr, target_atr=target_atr)
        import anyio
        return await anyio.to_thread.run_sync(lambda: _research(
            "backtest", idn, {"strategy": strategy, **kw}, lambda: mcp_research.backtest(get_db(), strategy, **kw, agent=idn),
            lambda r: {"final_equity": r.get("final_equity"), "trades": (r.get("evaluation") or {}).get("trades")}))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                          openWorldHint=True))
    async def backtest_dow_quality_value(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion,
                                         start: str, end: str, initial: float = 100_000.0,
                                         sec_contact_email: SecContactEmail | None = None) -> dict:
        """Backtest a quarterly Dow 30 quality/value portfolio against SPY over the same dates.

        Uses SEC XBRL facts only after their filing dates and a dated Dow membership history. The
        equal-weight percentile composite is an explicit approximation of the source strategy's
        qualitative description; it is not represented as QuanterLab's undisclosed exact formula.
        Supply sec_contact_email if STOCKS_SEC_USER_AGENT is unset. Stored price bars are required. Missing
        point-in-time facts or price coverage causes a clear error. Research only; no orders are placed."""
        idn = ident(agent_id, model_id, prompt_version)
        args = {"start": start, "end": end, "initial": initial}
        user_agent = get_settings().sec_user_agent.strip()
        if not user_agent and sec_contact_email:
            user_agent = f"Stocks MCP {sec_contact_email}"
        import anyio
        return await anyio.to_thread.run_sync(lambda: _research(
            "backtest_dow_quality_value", idn, args,
            lambda: mcp_research.backtest_dow_quality_value(get_db(), start=start, end=end,
                                                            initial=initial, agent=idn,
                                                            user_agent=user_agent),
            lambda r: {"final_equity": r.get("final_equity"), "rebalances": len(r.get("rebalances", []))}))

    @mcp.tool(annotations=READ_ONLY)
    async def forward_test(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, strategy: str,
                           symbol: str, test_start: str | None = None, test_end: str | None = None,
                           tune_years: int = 3, initial: float = 100_000.0, risk_per_trade: float = 0.1,
                           max_position_pct: float = 1.0, allow_short: bool = True) -> dict:
        """Forward-tested backtest of one algorithm on one watched ticker. The ATR stop/target settings are
        chosen on the tune_years (1-10, default 3) before the test window, using only that data, then the chosen
        settings are backtested on the test window alone and compared with buying and holding the same ticker
        over the same sessions. test_start/test_end are YYYY-MM-DD; by default the test window is the last 252
        sessions through the ticker's latest bar; it needs at least 41 sessions. One position at a time, sized
        by max_position_pct of equity (default 1.0) and risk_per_trade (default 0.1), with the production
        execution, cost, borrow and dividend model. Returns the exact test and tuning windows, the settings
        selected (and every candidate's tuning score), the benchmark, rounded return and risk metrics for both,
        the excess over buy and hold with a 95% interval, and the trade count. Places, changes and cancels no
        orders. Runs that read the sealed holdout carry a warning ("holdout_used")."""
        idn = ident(agent_id, model_id, prompt_version)
        kw = dict(symbol=symbol, test_start=test_start, test_end=test_end, tune_years=tune_years, initial=initial,
                  risk_per_trade=risk_per_trade, max_position_pct=max_position_pct, allow_short=allow_short)
        import anyio
        return await anyio.to_thread.run_sync(lambda: _research(
            "forward_test", idn, {"strategy": strategy, **kw},
            lambda: mcp_research.forward_test(get_db(), strategy, **kw, agent=idn),
            lambda r: {"test_window": r.get("test_window"), "selected_settings": r.get("selected_settings"),
                       "trades": r.get("trades")}))

    @mcp.tool(annotations=READ_ONLY)
    def simulate_trade(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str, side: str,
                       entry_limit: float, stop: float, target: float, decided: str, timeout_sessions: int = 126) -> dict:
        """Replay one trade plan on real prices: a DAY limit entry on the session after decided (YYYY-MM-DD),
        then stop, target or time exit (timeout_sessions), with costs, dividends and borrow; prices are on the
        decided date's split basis. Returns fill/exit sessions and prices, the result and net return."""
        idn = ident(agent_id, model_id, prompt_version)
        args = {"symbol": symbol, "side": side, "entry_limit": entry_limit, "stop": stop, "target": target,
                "decided": decided, "timeout_sessions": timeout_sessions}
        return _research("simulate_trade", idn, args, lambda: mcp_research.simulate_trade(
            get_db(), symbol, side, entry_limit, stop, target, decided, timeout_sessions, agent=idn))

    @mcp.tool(annotations=READ_ONLY)
    def estimate_odds(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str, side: str,
                      entry_limit: float, stop: float, target: float) -> dict:
        """Time-to-target and the odds of hitting the target before the stop (within 126 sessions) for levels
        you choose, from resampling the ticker's own past returns at the latest close (uncalibrated)."""
        idn = ident(agent_id, model_id, prompt_version)
        args = {"symbol": symbol, "side": side, "entry_limit": entry_limit, "stop": stop, "target": target}
        return _research("estimate_odds", idn, args,
                         lambda: mcp_research.estimate_odds(get_db(), symbol, side, entry_limit, stop, target))

    @mcp.tool(annotations=READ_ONLY)
    def get_price_history(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                          start: str | None = None, end: str | None = None, limit: int = 300) -> dict:
        """Daily OHLCV bars for a watched ticker, split-adjusted on the latest basis. Without start: the last
        `limit` bars up to end (default latest); with start: up to `limit` bars from start. Max 5000."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_price_history", idn, {"symbol": symbol, "start": start, "end": end, "limit": limit},
                         lambda: mcp_research.price_history(get_db(), symbol, start, end, limit),
                         lambda r: {"count": r["count"]})

    @mcp.tool(annotations=READ_ONLY)
    def get_indicators(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                       asof: str | None = None) -> dict:
        """Indicator values at the close of asof (default latest): SMA 20/50/100/200, EMA 12/26/50, RSI(14),
        ATR(14), ADX(14), MACD(12,26,9), Bollinger(20,2), 52-week high/low and rank, returns over
        5/21/63/126/252 sessions, and the learner's market context (volatility, regime)."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_indicators", idn, {"symbol": symbol, "asof": asof},
                         lambda: _clean(mcp_research.indicators(get_db(), symbol, asof)))

    @mcp.tool(annotations=READ_ONLY)
    def get_correlations(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                         n: int = 10) -> dict:
        """The tickers most correlated with one ticker over 252 sessions, with lead/lag and link candidates."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_correlations", idn, {"symbol": symbol, "n": n},
                         lambda: mcp_research.correlations(get_db(), symbol, n))

    @mcp.tool(annotations=READ_ONLY)
    def get_score_history(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, symbol: str,
                          limit: int = 60) -> dict:
        """The latest logged recommendations for one ticker: each recommender's action (strategies, ensemble,
        site, learner), the inputs the learner saw, daily marks and the 1/3/6-month rewards joined so far."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_score_history", idn, {"symbol": symbol, "limit": limit},
                         lambda: mcp_research.score_history(get_db(), symbol, limit))

    @mcp.tool(annotations=READ_ONLY)
    def get_research_report(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion) -> dict:
        """The latest strategy validation report (per-strategy metrics, gate checks, stress tests, baselines,
        overfitting diagnostics, caveats) and the sealed-holdout status."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_research_report", idn, {}, lambda: mcp_research.research_report(get_db()))

    @mcp.tool(annotations=READ_ONLY)
    def get_performance_report(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion,
                               kind: str | None = None) -> dict:
        """The latest performance report (kind: daily or weekly; default the newest): the learner's proof
        status, 1/3/6-month leaderboards, completed retros, paper orders, safeguards, in markdown and data."""
        idn = ident(agent_id, model_id, prompt_version)
        return _research("get_performance_report", idn, {"kind": kind},
                         lambda: mcp_research.performance_report(get_db(), kind))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def place_paper_order(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, symbol: str,
                          side: str, qty: int, idempotency_key: str, rationale: str) -> dict:
        """Place a DAY limit order for the next session from the latest outlook row (paper only).

        Uses the row's entry limit, stop and target. Rejected after the row's placeable_until, above the
        account's risk limits, or when the symbol already has an open order or position."""
        from .accounts.service import AccountError, NotFound
        from .paper.broker import place_order
        idn = ident(agent_id, model_id, prompt_version)
        args = {"account_id": account_id, "symbol": symbol, "side": side, "qty": qty,
                "idempotency_key": idempotency_key, "rationale": rationale}

        def run():
            if len(rationale.strip()) < 3 or len(idempotency_key) < 8:
                raise ValueError("a rationale and an idempotency_key of at least 8 characters are required")
            db = get_db()
            paper(db, account_id)
            try:
                res = place_order(db, account_id, symbol=symbol, side=side, qty=qty,
                                  idempotency_key=idempotency_key, decided_by={**idn, "rationale": rationale},
                                  now=_now())
            except (AccountError, NotFound) as e:
                return {"rejected": str(e)}, {"rejected": str(e)}
            o = res["order"]
            return (_clean({**o, "replayed": res["replayed"]}),
                    {"order_id": str(o["_id"]), "replayed": res["replayed"], "outlook_asof": o["outlook_asof"]})

        return audited("place_paper_order", idn, args, run)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
    def cancel_order(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, account_id: str, order_id: str) -> dict:
        """Cancel an open paper order before its session opens."""
        from .accounts.service import AccountError, NotFound
        from .paper.broker import cancel_order as _cancel
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            db = get_db()
            paper(db, account_id)
            try:
                o = _cancel(db, account_id, order_id, now=_now())
            except (AccountError, NotFound) as e:
                return {"rejected": str(e)}, {"rejected": str(e)}
            return _clean(o), {"status": o["status"]}

        return audited("cancel_order", idn, {"account_id": account_id, "order_id": order_id}, run)

    # --- links -----------------------------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    def get_links(agent_id: AgentId, model_id: ModelId, prompt_version: PromptVersion, ctx: Context, symbol: str | None = None,
                  chart_range: str | None = None, from_year: int | None = None,
                  compare_years: list[int] | None = None, account_id: str | None = None,
                  outlook_side: str | None = None) -> dict:
        """Links to the website to show the user data or a visualization. Always returns the page catalog.
        symbol: its page, with at most one chart view: chart_range (6M, YTD, 1Y, 3Y, 5Y, All), from_year (that
        year to present) or compare_years (up to 8 recent calendar years overlaid on a Jan-Dec axis).
        account_id: that account's page. outlook_side: long|short filter of the outlook page."""
        idn = ident(agent_id, model_id, prompt_version)

        def run():
            site = _site(ctx)
            out: dict = {"pages": [{**c, "url": L.absolute(site, c["path"])} for c in L.CATALOG]}
            if symbol:
                sym = mcp_ops.normalize_symbol(symbol)
                out["symbol"] = L.absolute(site, L.symbol(sym, range=chart_range, from_year=from_year,
                                                          compare=compare_years))
            if account_id:
                acc = account(get_db(), account_id)
                out["account"] = L.absolute(site, L.account(acc["_id"], acc.get("kind", "real")))
            if outlook_side:
                out["outlook"] = L.absolute(site, L.outlook(outlook_side))
            return out, {k: v for k, v in out.items() if k != "pages"}

        return audited("get_links", idn, {"symbol": symbol, "chart_range": chart_range, "from_year": from_year,
                                          "compare_years": compare_years, "account_id": account_id,
                                          "outlook_side": outlook_side}, run)

    return mcp
