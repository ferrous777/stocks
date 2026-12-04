"""OAuth 2.1 for the MCP server, so apps that connect by signing in (the Claude app's custom connectors,
Claude Code without a static key) can reach ``/mcp`` with the owner's approval.

It follows the MCP authorization spec:
- protected-resource metadata (RFC 9728) and authorization-server metadata (RFC 8414);
- dynamic client registration (RFC 7591);
- the authorization-code grant with PKCE S256 only, refresh tokens rotated on every use.

Approval happens on this website behind the existing login (passkey, sign-in link or password): nothing is
granted without the owner signing in and pressing Allow. Redirect URIs are limited to Claude's connector
callbacks and loopback addresses, so a code can only ever be delivered to Claude or to a program on the
owner's own machine. Tokens and codes are stored only as SHA-256 hashes; API keys keep working alongside.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pymongo.database import Database

from ..api.deps import get_db

router = APIRouter(include_in_schema=False)

CODE_TTL = dt.timedelta(minutes=10)
ACCESS_TTL = dt.timedelta(hours=24)
REFRESH_TTL = dt.timedelta(days=90)
UNUSED_CLIENT_TTL = dt.timedelta(days=1)     # registrations never approved by the owner are dropped
APPROVAL_TTL = dt.timedelta(minutes=10)      # an approval form must be submitted within this
MAX_PENDING = 50          # never-approved registrations kept; beyond this the oldest are evicted, so junk
MAX_APPROVED = 200        # registrations can never lock out a real sign-in (approved apps need the owner)
# Exact callbacks of the Claude apps' custom connectors (claude.ai and claude.com) and ChatGPT's stable
# connector callback (used because we return `iss`, RFC 9207; developers.openai.com/apps-sdk/build/auth).
ALLOWED_REDIRECTS = {"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback",
                     "https://chatgpt.com/connector_platform_oauth_redirect"}
# ChatGPT's per-connection callback: https://chatgpt.com/connector/oauth/{callback_id}
CHATGPT_CALLBACK = re.compile(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,128}")
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def redirect_allowed(uri: str) -> bool:
    """Claude's connector callbacks, or a loopback address (a client on the owner's machine, RFC 8252)."""
    if uri in ALLOWED_REDIRECTS or CHATGPT_CALLBACK.fullmatch(uri):
        return True
    try:
        u = urlsplit(uri)
        u.port                                              # raises on a malformed port
    except ValueError:
        return False
    return u.scheme == "http" and u.hostname in LOOPBACK_HOSTS and not u.username and not u.fragment


def issuer(request: Request) -> str:
    """This server's public origin (the same one passkeys are bound to); OAuth is off without one."""
    origin = request.app.state.settings.passkey_origin()
    if not origin:
        raise HTTPException(404, "OAuth is disabled: set STOCKS_PUBLIC_URL.")
    return origin


def resource_metadata_url(origin: str) -> str:
    return origin + "/.well-known/oauth-protected-resource"


# --- discovery -------------------------------------------------------------------------------------------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    origin = issuer(request)
    return {"resource": origin + "/mcp", "authorization_servers": [origin], "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp", "offline_access"], "resource_name": "Stocks"}


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/openid-configuration")
def authorization_server(request: Request):
    origin = issuer(request)
    return {"issuer": origin, "authorization_endpoint": origin + "/oauth/authorize",
            "token_endpoint": origin + "/oauth/token", "registration_endpoint": origin + "/oauth/register",
            "revocation_endpoint": origin + "/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": ["mcp", "offline_access"],
            "authorization_response_iss_parameter_supported": True,   # RFC 9207: every response carries iss
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"]}


# --- dynamic client registration --------------------------------------------------------------------------

def _error(code: str, desc: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": desc}, status_code=status,
                        headers={"Cache-Control": "no-store"})


@router.post("/oauth/register")
async def register(request: Request, db: Database = Depends(get_db)):
    issuer(request)
    try:
        body = await request.json()
    except ValueError:
        return _error("invalid_client_metadata", "body must be JSON")
    if not isinstance(body, dict):
        return _error("invalid_client_metadata", "body must be a JSON object")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return _error("invalid_redirect_uri", "redirect_uris must be a non-empty list of strings")
    bad = [u for u in uris if not redirect_allowed(u)]
    if bad:
        return _error("invalid_redirect_uri", f"redirect URI not allowed: {bad[0]} (only Claude's connector "
                      "callbacks and loopback addresses are accepted)")
    method = body.get("token_endpoint_auth_method", "client_secret_basic")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        return _error("invalid_client_metadata", f"unsupported token_endpoint_auth_method {method}")
    for g in body.get("grant_types") or ["authorization_code"]:
        if g not in ("authorization_code", "refresh_token"):
            return _error("invalid_client_metadata", f"unsupported grant type {g}")
    if db.oauth_clients.count_documents({"expires_at": {"$exists": False}}) >= MAX_APPROVED:
        return _error("invalid_client_metadata", "too many connected apps; disconnect some on the Security page", 429)
    now = _now()
    # Pending (never-approved) registrations are free to make, so they are bounded by evicting the oldest:
    # a flood of junk registrations pushes out only other unapproved ones, and only the oldest of them.
    excess = db.oauth_clients.count_documents({"expires_at": {"$exists": True}}) - MAX_PENDING + 1
    if excess > 0:
        old = [d["_id"] for d in db.oauth_clients.find({"expires_at": {"$exists": True}}, {"_id": 1})
               .sort("created_at", 1).limit(excess)]
        db.oauth_clients.delete_many({"_id": {"$in": old}, "expires_at": {"$exists": True}})
    client_id = secrets.token_urlsafe(24)
    doc = {"_id": client_id, "client_name": str(body.get("client_name") or "Unnamed app")[:80],
           "redirect_uris": uris, "token_endpoint_auth_method": method, "created_at": now,
           "expires_at": now + UNUSED_CLIENT_TTL}
    out = {"client_id": client_id, "client_id_issued_at": int(now.timestamp()), "client_name": doc["client_name"],
           "redirect_uris": uris, "token_endpoint_auth_method": method,
           "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
    if method != "none":
        secret = secrets.token_urlsafe(32)
        doc["secret_hash"] = _hash(secret)
        out |= {"client_secret": secret, "client_secret_expires_at": 0}
    db.oauth_clients.insert_one(doc)
    return JSONResponse(out, status_code=201, headers={"Cache-Control": "no-store"})


# --- authorization (the owner approves on this website) ------------------------------------------------------

def _authorize_error(redirect_uri: str, state: str | None, code: str, desc: str, iss: str) -> RedirectResponse:
    q = {"error": code, "error_description": desc} | ({"state": state} if state else {}) | {"iss": iss}
    return RedirectResponse(redirect_uri + ("&" if "?" in redirect_uri else "?") + urlencode(q), status_code=303)


def _check_request(db: Database, origin: str, p: dict):
    """Validate an authorization request. Returns (client, None) or (None, response/exception)."""
    client = db.oauth_clients.find_one({"_id": p.get("client_id") or ""})
    if client is None:
        return None, HTTPException(400, "Unknown client_id: the app must register first.")
    uri = p.get("redirect_uri") or ""
    if uri not in client["redirect_uris"]:
        return None, HTTPException(400, "redirect_uri does not match the app's registration.")
    state = p.get("state")
    if p.get("response_type") != "code":
        return None, _authorize_error(uri, state, "unsupported_response_type", "only response_type=code", origin)
    if not p.get("code_challenge") or p.get("code_challenge_method") != "S256":
        return None, _authorize_error(uri, state, "invalid_request", "PKCE with code_challenge_method=S256 is required", origin)
    resource = p.get("resource")
    if resource and resource.rstrip("/") not in (origin + "/mcp", origin):
        return None, _authorize_error(uri, state, "invalid_target", "unknown resource", origin)
    return client, None


PARAMS = ("client_id", "redirect_uri", "response_type", "state", "code_challenge", "code_challenge_method",
          "resource", "scope")


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize(request: Request, db: Database = Depends(get_db)):
    from .routes import _render, require_login, LoginRequired
    origin = issuer(request)
    p = {k: request.query_params.get(k) for k in PARAMS}
    client, err = _check_request(db, origin, p)
    if err is not None:
        if isinstance(err, HTTPException):
            raise err
        return err
    try:
        require_login(request)
    except LoginRequired:
        request.session["next"] = str(request.url.path) + "?" + str(request.url.query)   # back here after sign-in
        return RedirectResponse("/login", status_code=303)
    nonce = secrets.token_urlsafe(24)
    # The approval is a server-side, single-use record bound to these exact parameters (not a cookie value,
    # which a restored or concurrently replayed cookie could present twice).
    db.oauth_approvals.insert_one({"_id": _hash(nonce), "params": p, "expires_at": _now() + APPROVAL_TTL})
    return _render(request, "oauth_authorize.html", client=client, params=p, nonce=nonce,
                   redirect_host=urlsplit(p["redirect_uri"]).netloc)


@router.post("/oauth/authorize")
async def authorize_decision(request: Request, db: Database = Depends(get_db)):
    from .routes import require_login
    origin = issuer(request)
    require_login(request)
    form = await request.form()
    approval = db.oauth_approvals.find_one_and_delete({"_id": _hash(form.get("nonce") or "")})   # atomic: once
    if approval is None or _aware(approval["expires_at"]) < _now():
        raise HTTPException(400, "This approval form expired or was already used; start the connection again from the app.")
    decision = form.get("decision")
    p = approval["params"]          # what the owner saw, never re-read from the submitted form
    client, err = _check_request(db, origin, p)
    if err is not None:
        if isinstance(err, HTTPException):
            raise err
        return err
    if decision != "allow":
        return _authorize_error(p["redirect_uri"], p["state"], "access_denied", "the owner declined", origin)
    code = secrets.token_urlsafe(32)
    db.oauth_codes.insert_one({"_id": _hash(code), "client_id": client["_id"], "redirect_uri": p["redirect_uri"],
                               "code_challenge": p["code_challenge"], "resource": origin + "/mcp",
                               "expires_at": _now() + CODE_TTL})
    q = {"code": code} | ({"state": p["state"]} if p["state"] else {}) | {"iss": origin}
    uri = p["redirect_uri"]
    return RedirectResponse(uri + ("&" if "?" in uri else "?") + urlencode(q), status_code=303)


# --- tokens -------------------------------------------------------------------------------------------------

def _aware(t: dt.datetime) -> dt.datetime:
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _revoke_family(db: Database, family: str, now: dt.datetime) -> None:
    """End a grant: remember the family as revoked (so tokens issued concurrently are refused too) and delete it."""
    db.oauth_revoked.update_one({"_id": family}, {"$setOnInsert": {"expires_at": now + REFRESH_TTL}}, upsert=True)
    db.oauth_tokens.delete_many({"family": family})


def _client_auth(db: Database, request: Request, form) -> tuple[dict | None, JSONResponse | None]:
    client_id, secret = form.get("client_id"), form.get("client_secret")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            client_id, _, secret = base64.b64decode(auth[6:]).decode().partition(":")
            from urllib.parse import unquote
            client_id, secret = unquote(client_id), unquote(secret)
        except ValueError:
            return None, _error("invalid_client", "malformed Basic credentials", 401)
    client = db.oauth_clients.find_one({"_id": client_id or ""})
    if client is None:
        return None, _error("invalid_client", "unknown client", 401)
    if client["token_endpoint_auth_method"] != "none":
        if not secret or not hmac.compare_digest(_hash(secret), client.get("secret_hash", "")):
            return None, _error("invalid_client", "client authentication failed", 401)
    return client, None


def _issue(db: Database, client_id: str, resource: str, now: dt.datetime, family: str | None = None) -> dict:
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    family = family or secrets.token_urlsafe(12)
    db.oauth_tokens.insert_many([
        {"_id": _hash(access), "kind": "access", "client_id": client_id, "resource": resource, "family": family,
         "created_at": now, "expires_at": now + ACCESS_TTL},
        {"_id": _hash(refresh), "kind": "refresh", "client_id": client_id, "resource": resource, "family": family,
         "created_at": now, "expires_at": now + REFRESH_TTL}])
    db.oauth_clients.update_one({"_id": client_id}, {"$unset": {"expires_at": ""}, "$set": {"last_used_at": now}})
    return {"access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL.total_seconds()),
            "refresh_token": refresh, "scope": "mcp"}


@router.post("/oauth/token")
async def token(request: Request, db: Database = Depends(get_db)):
    origin = issuer(request)
    form = await request.form()
    client, err = _client_auth(db, request, form)
    if err is not None:
        return err
    now = _now()
    grant = form.get("grant_type")
    if grant == "authorization_code":
        code = db.oauth_codes.find_one_and_delete({"_id": _hash(form.get("code") or "")})   # single use
        if code is None or _aware(code["expires_at"]) < now or code["client_id"] != client["_id"]:
            return _error("invalid_grant", "the authorization code is invalid, expired or already used")
        if form.get("redirect_uri") != code["redirect_uri"]:
            return _error("invalid_grant", "redirect_uri does not match the authorization request")
        verifier = form.get("code_verifier") or ""
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not verifier or not hmac.compare_digest(digest, code["code_challenge"]):
            return _error("invalid_grant", "PKCE verification failed")
        out = _issue(db, client["_id"], code["resource"], now)
    elif grant == "refresh_token":
        h = _hash(form.get("refresh_token") or "")
        # Spend it atomically but keep its hash (and family) until expiry: presenting a spent refresh token means
        # it was copied, so the whole grant is revoked, whoever holds the newer tokens (OAuth 2.1 reuse detection).
        old = db.oauth_tokens.find_one_and_update({"_id": h, "kind": "refresh", "used_at": {"$exists": False}},
                                                  {"$set": {"used_at": now}})
        if old is None:
            spent = db.oauth_tokens.find_one({"_id": h, "kind": "refresh"})
            if spent is not None:
                _revoke_family(db, spent["family"], now)
            return _error("invalid_grant", "the refresh token is invalid, expired or already used")
        if old["client_id"] != client["_id"] or _aware(old["expires_at"]) < now:
            return _error("invalid_grant", "the refresh token is invalid or expired")
        if db.oauth_revoked.find_one({"_id": old["family"]}):
            return _error("invalid_grant", "this grant was revoked")
        out = _issue(db, client["_id"], old["resource"], now, family=old["family"])
    else:
        return _error("unsupported_grant_type", "use authorization_code or refresh_token")
    return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/oauth/revoke")
async def revoke(request: Request, db: Database = Depends(get_db)):
    issuer(request)
    form = await request.form()
    client, err = _client_auth(db, request, form)
    if err is not None:
        return err
    tok = db.oauth_tokens.find_one({"_id": _hash(form.get("token") or ""), "client_id": client["_id"]})
    if tok:      # revoking either token ends the whole grant
        _revoke_family(db, tok["family"], _now())
    return JSONResponse({}, status_code=200)


# --- used by the MCP endpoint and the Security page ------------------------------------------------------------

def valid_access_token(db: Database, token: str, resource: str) -> bool:
    if not token:
        return False
    d = db.oauth_tokens.find_one({"_id": _hash(token), "kind": "access"})
    if not (d and _aware(d["expires_at"]) > _now() and d["resource"] == resource):
        return False
    # Read the current grant state on every request, so a token issued while the app was being disconnected or
    # its grant revoked is refused at once (not honoured until it expires).
    return (db.oauth_clients.find_one({"_id": d["client_id"]}, {"_id": 1}) is not None
            and db.oauth_revoked.find_one({"_id": d["family"]}, {"_id": 1}) is None)


def connected_apps(db: Database) -> list[dict]:
    now = _now()
    out = []
    for c in db.oauth_clients.find({"expires_at": {"$exists": False}}).sort("created_at", -1):
        live = db.oauth_tokens.count_documents({"client_id": c["_id"], "kind": "refresh", "expires_at": {"$gt": now}})
        out.append({"_id": c["_id"], "name": c["client_name"], "created_at": c["created_at"],
                    "last_used_at": c.get("last_used_at"), "active": live > 0,
                    "redirect_host": urlsplit(c["redirect_uris"][0]).netloc})
    return out


def pending_registrations(db: Database) -> int:
    return db.oauth_clients.count_documents({"expires_at": {"$exists": True}})


def clear_pending(db: Database) -> int:
    return db.oauth_clients.delete_many({"expires_at": {"$exists": True}}).deleted_count


def disconnect(db: Database, client_id: str) -> bool:
    now = _now()
    for fam in db.oauth_tokens.distinct("family", {"client_id": client_id}):
        db.oauth_revoked.update_one({"_id": fam}, {"$setOnInsert": {"expires_at": now + REFRESH_TTL}}, upsert=True)
    db.oauth_tokens.delete_many({"client_id": client_id})
    db.oauth_codes.delete_many({"client_id": client_id})
    return db.oauth_clients.delete_one({"_id": client_id}).deleted_count == 1
