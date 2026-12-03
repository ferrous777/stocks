"""Server-rendered website (Jinja2), protected by passkeys, a secret sign-in link and/or a password, and a
signed session cookie (90 days)."""

from __future__ import annotations

import functools
import hashlib
import hmac
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from pymongo.database import Database

from ..api.deps import get_db
from ..models import SYMBOL_PATTERN
from . import data, passkeys
from .cells import label_cells

STATIC_DIR = Path(__file__).parent / "static"
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _asset_url(name: str) -> str:
    """URL of a static file with a content hash, so browsers refetch it after each deploy."""
    digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
    return f"/static/{name}?v={digest}"


templates.env.globals["asset"] = functools.cache(_asset_url)
templates.env.filters["label_cells"] = label_cells
router = APIRouter(include_in_schema=False)


class LoginRequired(Exception):
    pass


def _utcnow():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc)


def website_enabled(request: Request) -> bool:
    s = request.app.state.settings
    return bool(s.admin_password or s.login_token)


def require_login(request: Request) -> None:
    if not website_enabled(request):
        raise HTTPException(503, "Website disabled: set STOCKS_LOGIN_TOKEN (or STOCKS_ADMIN_PASSWORD) and STOCKS_SESSION_SECRET.")
    if not request.session.get("user"):
        raise LoginRequired()
    # A session signed in with a passkey ends when that passkey is removed (e.g. a lost device).
    credential_id = request.session.get("passkey")
    if credential_id and not passkeys.exists(request.app.state.db, credential_id):
        request.session.clear()
        raise LoginRequired()


def _render(request: Request, name: str, **ctx):
    return templates.TemplateResponse(request, name, {"page": name.removesuffix(".html"), **ctx})


def _login_page(request: Request, error: str | None = None):
    s = request.app.state.settings
    return _render(request, "login.html", error=error, password_enabled=bool(s.admin_password),
                   passkey_enabled=bool(s.passkey_origin()) and passkeys.has_passkeys(request.app.state.db))


def _next(request: Request) -> str:
    """Where to go after signing in: back to an OAuth approval that sent us to /login, otherwise home."""
    nxt = request.session.get("next") or ""
    return nxt if nxt.startswith("/oauth/authorize?") else "/"


def _sign_in(request: Request, passkey: str | None = None) -> None:
    nxt = _next(request)
    request.session.clear()
    if nxt != "/":
        request.session["next"] = nxt
    request.session["user"] = "admin"
    if passkey:
        request.session["passkey"] = passkey


def _passkey_origin(request: Request) -> str:
    origin = request.app.state.settings.passkey_origin()
    if not website_enabled(request) or not origin:
        raise HTTPException(503, "Passkeys are disabled: set STOCKS_PUBLIC_URL and a website login.")
    return origin


@router.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /\n"


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if not website_enabled(request):
        raise HTTPException(503, "Website disabled: set STOCKS_LOGIN_TOKEN (or STOCKS_ADMIN_PASSWORD) and STOCKS_SESSION_SECRET.")
    return _login_page(request)


@router.post("/login/link", response_class=HTMLResponse)
def login_link(request: Request, token: str = Form(...)):
    """Sign in with the token from the bookmark ``/login#<token>``.

    The token lives in the URL *fragment*, which browsers never send to the server, so it cannot
    appear in access or proxy logs; the login page's script posts it here in the request body.
    """
    secret = request.app.state.settings.login_token
    if not secret or not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        return _login_page(request, "That sign-in link is not valid.")
    _sign_in(request)
    return RedirectResponse(request.session.pop("next", "/"), status_code=303)


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, password: str = Form(...)):
    if not request.app.state.settings.admin_password:
        raise HTTPException(404, "Password sign-in is not enabled; use your sign-in link.")
    # compare_digest only accepts ASCII str; compare UTF-8 bytes so any password works.
    if not hmac.compare_digest(password.encode("utf-8"), request.app.state.settings.admin_password.encode("utf-8")):
        return _login_page(request, "Incorrect password.")
    _sign_in(request)
    return RedirectResponse(request.session.pop("next", "/"), status_code=303)


@router.post("/login/passkey/options")
def login_passkey_options(request: Request):
    return Response(passkeys.authentication_options(request.session, _passkey_origin(request)),
                    media_type="application/json")


@router.post("/login/passkey")
def login_passkey(request: Request, credential: dict = Body(..., embed=True), db: Database = Depends(get_db)):
    origin = _passkey_origin(request)
    try:
        credential_id = passkeys.authenticate(db, request.session, origin, credential=credential, now=_utcnow())
    except passkeys.PasskeyError as e:
        return JSONResponse({"detail": str(e)}, status_code=401)   # a response, so the spent challenge is cleared
    _sign_in(request, credential_id)
    return {"ok": True, "next": request.session.pop("next", "/")}


@router.get("/security", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def security_page(request: Request, added: bool = False, removed: bool = False, disconnected: bool = False,
                  db: Database = Depends(get_db)):
    from . import oauth
    return _render(request, "security.html", passkeys=passkeys.list_passkeys(db), apps=oauth.connected_apps(db),
                   pending=oauth.pending_registrations(db),
                   origin=request.app.state.settings.passkey_origin(), current=request.session.get("passkey"),
                   message="Passkey added." if added else "Passkey removed." if removed else
                   "App disconnected." if disconnected else None)


@router.post("/security/passkeys/options", dependencies=[Depends(require_login)])
def add_passkey_options(request: Request, db: Database = Depends(get_db)):
    return Response(passkeys.registration_options(db, request.session, _passkey_origin(request)),
                    media_type="application/json")


@router.post("/security/passkeys", dependencies=[Depends(require_login)])
def add_passkey(request: Request, credential: dict = Body(...), name: str = Body(...),
                db: Database = Depends(get_db)):
    origin = _passkey_origin(request)
    try:
        passkeys.register(db, request.session, origin, credential=credential, name=name, now=_utcnow())
    except passkeys.PasskeyError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    return {"ok": True}


@router.post("/security/passkeys/{credential_id}/delete", dependencies=[Depends(require_login)])
def remove_passkey(credential_id: str, db: Database = Depends(get_db)):
    if not passkeys.delete(db, credential_id):
        raise HTTPException(404, "Unknown passkey")
    return RedirectResponse("/security?removed=1", status_code=303)


@router.post("/security/apps/pending/delete", dependencies=[Depends(require_login)])
def clear_pending_apps(db: Database = Depends(get_db)):
    from . import oauth
    oauth.clear_pending(db)
    return RedirectResponse("/security?disconnected=1", status_code=303)


@router.post("/security/apps/{client_id}/delete", dependencies=[Depends(require_login)])
def disconnect_app(client_id: str, db: Database = Depends(get_db)):
    from . import oauth
    if not oauth.disconnect(db, client_id):
        raise HTTPException(404, "Unknown app")
    return RedirectResponse("/security?disconnected=1", status_code=303)


@router.get("/openapi.json", dependencies=[Depends(require_login)])
def openapi(request: Request):
    return JSONResponse(request.app.openapi())


@router.get("/docs", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def api_docs(request: Request):
    return get_swagger_ui_html(openapi_url="/openapi.json", title=request.app.title)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def dashboard(request: Request, db: Database = Depends(get_db)):
    return _render(request, "dashboard.html", **data.overview(db))


@router.get("/symbol/{symbol}", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def symbol_page(request: Request, symbol: str, db: Database = Depends(get_db)):
    import re
    if not re.fullmatch(SYMBOL_PATTERN, symbol):
        raise HTTPException(404, "Unknown symbol")
    detail = data.symbol_detail(db, symbol)
    if detail is None:
        raise HTTPException(404, f"{symbol} is not in the universe")
    return _render(request, "symbol.html", d=detail)


@router.get("/research", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def research(request: Request, db: Database = Depends(get_db)):
    return _render(request, "research.html", **data.research_status(db))


@router.get("/paper", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def paper(request: Request, db: Database = Depends(get_db)):
    return _render(request, "paper.html", **data.paper_status(db))


@router.get("/paper/{account_id}", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def paper_account(request: Request, account_id: str, history: str | None = None, db: Database = Depends(get_db)):
    """``?history=all`` lists every order and transaction instead of the newest 200."""
    import datetime as _dt
    d = data.paper_account(db, account_id, now=_dt.datetime.now(_dt.timezone.utc),
                           limit=None if history == "all" else 200)
    if d is None:
        raise HTTPException(404, "Unknown paper account")
    return _render(request, "paper_account.html", page="paper", **d)


@router.get("/ops", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def ops_page(request: Request, days: int = 7, saved: str | None = None, db: Database = Depends(get_db)):
    return _ops_render(request, db, days, message=f"Schedule for {saved} saved." if saved else None)


def _ops_render(request: Request, db: Database, days: int, *, message: str | None = None, error: str | None = None):
    from .. import ops
    from ..api.routes import _ops_payload
    days = days if days in (1, 7, 30) else 7
    return _render(request, "ops.html", ticks=ops.recent_ticks(db), steps_order=list(ops.STEPS),
                   message=message, error=error, **_ops_payload(db, days))


@router.post("/ops/schedule", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def ops_schedule_form(request: Request, step: str = Form(...), mode: str = Form(...),
                      interval_minutes: str = Form(""), db: Database = Depends(get_db)):
    import datetime as _dt
    from .. import ops
    try:
        minutes = int(interval_minutes) if interval_minutes.strip() else None
        ops.set_schedule(db, step, mode=mode, interval_minutes=minutes, now=_dt.datetime.now(_dt.timezone.utc))
    except (ValueError, ops.ScheduleError) as e:
        return _ops_render(request, db, 7, error=f"Not saved: {e}")
    return RedirectResponse("/ops?saved=" + step, status_code=303)


@router.get("/performance", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def performance_page(request: Request, h: str = "21", source: str | None = None, db: Database = Depends(get_db)):
    """How every recommendation source has scored against the market, and the learner's status."""
    from . import perf
    return _render(request, "performance.html", **perf.performance(db, h, source if source in ("live", "replay") else None))


@router.get("/performance/report.md", response_class=PlainTextResponse, dependencies=[Depends(require_login)])
def performance_report(kind: str | None = None, db: Database = Depends(get_db)):
    from .. import reports
    md = reports.latest_markdown(db, kind if kind in ("daily", "weekly") else None)
    if md is None:
        raise HTTPException(404, "No performance report yet: the first is written after the next data session's scoring.")
    return md


@router.get("/recommendation/{asof}/{symbol}/{side}", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def recommendation_page(request: Request, asof: str, symbol: str, side: str, db: Database = Depends(get_db)):
    """Why one outlook row has its rating, and how that conclusion was reached."""
    import re
    from . import perf
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", asof) or not re.fullmatch(SYMBOL_PATTERN, symbol):
        raise HTTPException(404, "Unknown recommendation")
    d = perf.recommendation(db, asof, symbol, side)
    if d is None:
        raise HTTPException(404, f"No {side} recommendation for {symbol} in the {asof} outlook")
    return _render(request, "recommendation.html", **d)


@router.get("/outlook", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def outlook(request: Request, side: str | None = None, db: Database = Depends(get_db)):
    return _render(request, "outlook.html", **data.outlook_status(db, side))


@router.get("/connect", response_class=HTMLResponse, dependencies=[Depends(require_login)])
async def connect(request: Request, db: Database = Depends(get_db)):
    """How to connect an AI agent to the MCP server: endpoint, auth, client setup and the live tool list."""
    tools = await request.app.state.mcp.list_tools()
    # PyMongo is synchronous: run the read model in the thread pool so it never blocks the event loop.
    ctx = await run_in_threadpool(data.mcp_connect, db, str(request.base_url), tools, request.app.state.api_keys)
    return _render(request, "connect.html", **ctx)


# --- accounts ---------------------------------------------------------------------------------

def _account_page(request: Request, db: Database, account_id: str, message: str | None = None,
                  error: str | None = None, draft: dict | None = None):
    import datetime as _dt
    from ..accounts import service
    try:
        acc = service.get_account(db, account_id)
    except service.NotFound:
        raise HTTPException(404, "Unknown account")
    now = _dt.datetime.now(_dt.timezone.utc)
    h = service.holdings(db, account_id, now)
    try:
        o = service.account_outlook(db, account_id, now)
        rows = [r for r in o["rows"] if r.get("kind") != "new" or r["grade"] in ("A", "B")]
    except service.NotFound:
        o, rows = None, []
    breaks = list(db.reconciliation_breaks.find({"account_id": account_id}).sort([("status", 1), ("as_of", -1)]).limit(50))
    alerts = list(db.notifications.find({"account_id": account_id, "acknowledged": False}).sort("created_at", -1).limit(20))
    from ..accounts import tickets as _tickets
    from ..ingestion import load_splits
    levels = {}
    for lv in db.position_levels.find({"account_id": account_id, "active": True}):
        latest = _tickets._latest_session(db, lv["symbol"])  # show levels on today's price basis (after splits)
        levels[lv["symbol"]] = {**lv, **(_tickets.levels_on(lv, latest, load_splits(db, lv["symbol"])) if latest else {})}
    try:
        tk = _tickets.build_tickets(db, account_id, now) if o else None
    except (service.AccountError, service.NotFound) as e:
        tk = {"tickets": [], "withheld": [], "note": str(e)}
    snaps = list(db.portfolio_snapshots.find({"account_id": account_id}, {"positions": 0}).sort("as_of", -1).limit(10))
    return _render(request, "account.html", acc=acc, h=h, outlook=o, rows=rows, breaks=breaks, snaps=snaps,
                   alerts=alerts, levels=levels, tk=tk,
                   message=message, error=error, draft=draft or {})


@router.get("/accounts", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def accounts(request: Request, db: Database = Depends(get_db)):
    accs = list(db.accounts.find().sort("_id", 1))
    for a in accs:
        a["open_breaks"] = db.reconciliation_breaks.count_documents({"account_id": a["_id"], "status": "open"})
        last = db.portfolio_snapshots.find_one({"account_id": a["_id"]}, sort=[("as_of", -1)])
        a["latest_snapshot"] = last["as_of"] if last else None
    return _render(request, "accounts.html", accounts=accs, error=None)


@router.post("/accounts", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def create_account_form(request: Request, account_id: str = Form(...), name: str = Form(...),
                        db: Database = Depends(get_db)):
    import datetime as _dt
    import re
    from ..accounts import service
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", account_id):
        return _render(request, "accounts.html", accounts=list(db.accounts.find()),
                       error="Account id: lowercase letters, digits, - or _ (2-41 characters).")
    try:
        service.create_account(db, account_id=account_id, name=name.strip() or account_id,
                               now=_dt.datetime.now(_dt.timezone.utc))
    except service.AccountError as e:
        return _render(request, "accounts.html", accounts=list(db.accounts.find()), error=str(e))
    return RedirectResponse(f"/accounts/{account_id}", status_code=303)


@router.get("/accounts/{account_id}", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def account_page(request: Request, account_id: str, db: Database = Depends(get_db)):
    return _account_page(request, db, account_id)


@router.post("/accounts/{account_id}/upload", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def account_upload(request: Request, account_id: str, kind: str = Form(...), payload: str = Form(...),
                   db: Database = Depends(get_db)):
    """Paste-in JSON upload; validated by the same models and service as the API."""
    import datetime as _dt
    import json
    from pydantic import TypeAdapter, ValidationError
    from ..accounts import service
    from ..api.routes import ExecutionIn, SnapshotIn
    now = _dt.datetime.now(_dt.timezone.utc)
    try:
        raw = json.loads(payload)
        if kind == "snapshot":
            body = SnapshotIn.model_validate(raw)
            res = service.upload_snapshot(db, account_id, now=now, **body.service_kwargs())
            n = len([b for b in res["breaks"] if b["status"] == "open"])
            msg = ("Opening balance recorded." if res["snapshot"]["opening"]
                   else f"Snapshot reconciled: {n} open difference(s).")
        elif kind == "executions":
            items = TypeAdapter(list[ExecutionIn]).validate_python(raw if isinstance(raw, list) else [raw])
            res = service.add_executions(db, account_id, [x.model_dump() for x in items], now=now)
            msg = f"{res['inserted']} fill(s) recorded, {res['duplicates']} duplicate(s) skipped."
        else:
            raise HTTPException(422, "kind must be snapshot or executions")
    except service.NotFound:
        raise HTTPException(404, "Unknown account")
    except (json.JSONDecodeError, ValidationError, service.AccountError, ValueError) as e:
        return _account_page(request, db, account_id, error=f"Not saved: {e}", draft={kind: payload})
    return _account_page(request, db, account_id, message=msg)
