"""OAuth 2.1 for the MCP endpoint: discovery, registration, the owner's approval, PKCE, refresh, revocation."""

import base64
import datetime as dt
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from stocks_service.api.app import create_app
from stocks_service.settings import Settings
from stocks_service.web import oauth

ORIGIN = "https://stocks.example.test"
TOKEN = "t" * 40
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
RPC = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _client(db, **kw):
    s = Settings(**{"mongo_url": "mongodb://unused", "api_keys": "k", "login_token": TOKEN,
                    "session_secret": "s" * 40, "public_url": ORIGIN, **kw})
    return TestClient(create_app(s, db=db), base_url=ORIGIN, follow_redirects=False)


def _pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def _tools(c, token):
    return c.post("/mcp/", headers={**RPC, "Authorization": f"Bearer {token}"},
                  content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))


def _register(c, **body):
    r = c.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK],
                                        "token_endpoint_auth_method": "none", **body})
    assert r.status_code == 201, r.text
    return r.json()


def _approve(c, client_id, challenge, *, state="st8", decision="allow", sign_in=True):
    q = {"client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256", "resource": ORIGIN + "/mcp"}
    r = c.get("/oauth/authorize", params=q)
    if sign_in:
        assert r.status_code == 303 and r.headers["location"] == "/login"      # not signed in yet
        r = c.post("/login/link", data={"token": TOKEN})
        assert r.status_code == 303 and r.headers["location"].startswith("/oauth/authorize?")   # back to the approval
        r = c.get(r.headers["location"])
    assert r.status_code == 200 and "Allow Claude to use your Stocks MCP?" in r.text
    nonce = re.search(r'name="nonce" value="([^"]+)"', r.text).group(1)
    r = c.post("/oauth/authorize", data={**q, "nonce": nonce, "decision": decision})
    assert r.status_code == 303
    loc = urlsplit(r.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CALLBACK
    return {k: v[0] for k, v in parse_qs(loc.query).items()}


def _exchange(c, client_id, code, verifier, **extra):
    return c.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": client_id, "code": code,
                                        "redirect_uri": CALLBACK, "code_verifier": verifier, **extra})


def test_discovery_and_401_point_clients_at_oauth(db):
    with _client(db) as c:
        r = c.post("/mcp/", headers=RPC, content="{}")
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == f'Bearer resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource"'
        pr = c.get("/.well-known/oauth-protected-resource").json()
        assert pr["resource"] == ORIGIN + "/mcp" and pr["authorization_servers"] == [ORIGIN]
        assert c.get("/.well-known/oauth-protected-resource/mcp").json() == pr
        md = c.get("/.well-known/oauth-authorization-server").json()
        assert md["issuer"] == ORIGIN and md["code_challenge_methods_supported"] == ["S256"]
        assert md["registration_endpoint"] == ORIGIN + "/oauth/register"
    # without a public URL there is no issuer to advertise: OAuth is off, API keys still work
    with TestClient(create_app(Settings(mongo_url="x", api_keys="k", login_token=TOKEN, session_secret="s" * 40),
                               db=db)) as c:
        assert c.get("/.well-known/oauth-authorization-server").status_code == 404


def test_full_flow_reaches_mcp_then_refresh_rotates_and_disconnect_revokes(db):
    with _client(db) as c:
        cl = _register(c)
        verifier, challenge = _pkce()
        back = _approve(c, cl["client_id"], challenge)
        assert back["state"] == "st8" and back["iss"] == ORIGIN
        assert _exchange(c, cl["client_id"], back["code"], "wrong" + verifier).json()["error"] == "invalid_grant"
        # a failed exchange still spends the code: it is single use
        verifier, challenge = _pkce()
        back = _approve(c, cl["client_id"], challenge, sign_in=False)
        tok = _exchange(c, cl["client_id"], back["code"], verifier)
        assert tok.status_code == 200 and tok.headers["cache-control"] == "no-store"
        tok = tok.json()
        assert _exchange(c, cl["client_id"], back["code"], verifier).json()["error"] == "invalid_grant"   # reused
        assert _tools(c, tok["access_token"]).status_code == 200
        assert _tools(c, "Bearer-not-a-token").status_code == 401
        # refresh: new pair, the old refresh token stops working
        r = c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cl["client_id"],
                                         "refresh_token": tok["refresh_token"]}).json()
        assert r["access_token"] != tok["access_token"] and _tools(c, r["access_token"]).status_code == 200
        again = c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cl["client_id"],
                                             "refresh_token": tok["refresh_token"]})
        assert again.json()["error"] == "invalid_grant"
        # the Security page lists it; disconnecting ends access at once
        page = c.get("/security").text
        assert "Connected apps" in page and "Claude" in page and "claude.ai" in page
        assert c.post(f"/security/apps/{cl['client_id']}/delete").status_code == 303
        assert _tools(c, r["access_token"]).status_code == 401
        assert db.oauth_tokens.count_documents({}) == 0


def test_tokens_are_stored_only_as_hashes_and_expire(db):
    with _client(db) as c:
        cl = _register(c)
        verifier, challenge = _pkce()
        tok = _exchange(c, cl["client_id"], _approve(c, cl["client_id"], challenge)["code"], verifier).json()
        stored = {d["_id"] for d in db.oauth_tokens.find()}
        assert tok["access_token"] not in stored and hashlib.sha256(tok["access_token"].encode()).hexdigest() in stored
        db.oauth_tokens.update_many({}, {"$set": {"expires_at": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)}})
        assert _tools(c, tok["access_token"]).status_code == 401


def test_registration_only_accepts_claude_and_loopback_callbacks(db):
    with _client(db) as c:
        for bad in ("https://evil.example/cb", "http://claude.ai/api/mcp/auth_callback", "https://claude.ai.evil.example/x",
                    "http://localhost.evil.example/cb", "javascript:alert(1)"):
            r = c.post("/oauth/register", json={"redirect_uris": [bad]})
            assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", bad
        assert _register(c, redirect_uris=["http://localhost:53682/callback"])["client_id"]
        assert _register(c, redirect_uris=["http://127.0.0.1:8123/cb"])["client_id"]
        assert c.post("/oauth/register", json={"redirect_uris": [CALLBACK], "grant_types": ["password"]}).status_code == 400
        # never-approved registrations expire on their own (TTL index)
        assert all("expires_at" in d for d in db.oauth_clients.find())


def test_confidential_client_must_authenticate(db):
    with _client(db) as c:
        cl = _register(c, token_endpoint_auth_method="client_secret_post")
        assert cl["client_secret"]
        verifier, challenge = _pkce()
        code = _approve(c, cl["client_id"], challenge)["code"]
        assert _exchange(c, cl["client_id"], code, verifier).status_code == 401          # no secret
        verifier, challenge = _pkce()
        code = _approve(c, cl["client_id"], challenge, sign_in=False)["code"]
        basic = base64.b64encode(f"{cl['client_id']}:{cl['client_secret']}".encode()).decode()
        r = c.post("/oauth/token", headers={"Authorization": f"Basic {basic}"},
                   data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK, "code_verifier": verifier})
        assert r.status_code == 200 and r.json()["token_type"] == "Bearer"


def test_owner_can_deny_and_bad_requests_never_reach_the_page(db):
    with _client(db) as c:
        cl = _register(c)
        _, challenge = _pkce()
        back = _approve(c, cl["client_id"], challenge, decision="deny")
        assert back["error"] == "access_denied" and "code" not in back
        base = {"client_id": cl["client_id"], "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": challenge,
                "code_challenge_method": "S256"}
        assert c.get("/oauth/authorize", params={**base, "client_id": "nope"}).status_code == 400
        assert c.get("/oauth/authorize", params={**base, "redirect_uri": "http://localhost:1/x"}).status_code == 400  # not registered
        r = c.get("/oauth/authorize", params={**base, "code_challenge_method": "plain"})
        assert r.status_code == 303 and "error=invalid_request" in r.headers["location"]
        r = c.get("/oauth/authorize", params={**base, "resource": "https://other.example/mcp"})
        assert "error=invalid_target" in r.headers["location"]
        # an approval without the form's one-time nonce is refused (no code issued)
        r = c.post("/oauth/authorize", data={**base, "decision": "allow", "nonce": "forged"})
        assert r.status_code == 400 and db.oauth_codes.count_documents({}) == 0


def test_api_keys_still_work(db):
    with _client(db) as c:
        assert _tools(c, "k").status_code == 200


@pytest.mark.parametrize("uri,ok", [(CALLBACK, True), ("https://claude.com/api/mcp/auth_callback", True),
                                    ("http://[::1]:9/cb", True), ("http://localhost:99999/cb", False),
                                    ("https://chatgpt.com/connector_platform_oauth_redirect", True),
                                    ("https://chatgpt.com/connector/oauth/abc_123-XY", True),
                                    ("https://chatgpt.com/connector/oauth/abc/../evil", False),
                                    ("https://chatgpt.com.evil.example/connector_platform_oauth_redirect", False),
                                    ("https://chatgpt.com/connector/oauth/", False),
                                    ("http://user@localhost/cb", False)])
def test_redirect_rule(uri, ok):
    assert oauth.redirect_allowed(uri) is ok


def _grant(c):
    cl = _register(c)
    verifier, challenge = _pkce()
    sign_in = c.cookies.get("session") is None
    tok = _exchange(c, cl["client_id"], _approve(c, cl["client_id"], challenge, sign_in=sign_in)["code"], verifier).json()
    return cl, tok


def _refresh(c, cl, rt):
    return c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cl["client_id"], "refresh_token": rt})


def test_a_replayed_refresh_token_revokes_the_whole_grant(db):
    """A thief refreshes first; when the owner's app presents the now-spent token, the thief's tokens die too."""
    with _client(db) as c:
        cl, tok = _grant(c)
        thief = _refresh(c, cl, tok["refresh_token"]).json()
        assert _tools(c, thief["access_token"]).status_code == 200
        assert _refresh(c, cl, tok["refresh_token"]).json()["error"] == "invalid_grant"      # the owner's app
        assert _tools(c, thief["access_token"]).status_code == 401
        assert _refresh(c, cl, thief["refresh_token"]).json()["error"] == "invalid_grant"


def test_tokens_issued_during_revocation_or_disconnect_are_refused(db):
    """Validity reads the current grant state, so a token inserted after revoke/disconnect never works."""
    with _client(db) as c:
        cl, tok = _grant(c)
        fam = db.oauth_tokens.find_one({"kind": "access"})["family"]
        assert c.post("/oauth/revoke", data={"client_id": cl["client_id"], "token": tok["access_token"]}).status_code == 200
        late = oauth._issue(db, cl["client_id"], ORIGIN + "/mcp", oauth._now(), family=fam)     # lost the race
        assert _tools(c, late["access_token"]).status_code == 401
        cl2, _ = _grant(c)
        assert oauth.disconnect(db, cl2["client_id"])
        late = oauth._issue(db, cl2["client_id"], ORIGIN + "/mcp", oauth._now())
        assert _tools(c, late["access_token"]).status_code == 401


def test_an_approval_is_single_use_even_with_a_restored_cookie_or_concurrent_posts(db):
    import concurrent.futures
    with _client(db) as c:
        cl = _register(c)
        _, challenge = _pkce()
        q = {"client_id": cl["client_id"], "redirect_uri": CALLBACK, "response_type": "code", "state": "s",
             "code_challenge": challenge, "code_challenge_method": "S256"}
        c.get("/oauth/authorize", params=q)
        c.post("/login/link", data={"token": TOKEN})
        page = c.get("/oauth/authorize", params=q).text
        nonce = re.search(r'name="nonce" value="([^"]+)"', page).group(1)
        cookie = c.cookies.get("session")                     # captured before submitting
        form = {**q, "nonce": nonce, "decision": "allow"}
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            codes = list(ex.map(lambda _: c.post("/oauth/authorize", data=form, cookies={"session": cookie}).status_code,
                                range(4)))
        assert sorted(codes) == [303, 400, 400, 400] and db.oauth_codes.count_documents({}) == 1
        assert c.post("/oauth/authorize", data=form, cookies={"session": cookie}).status_code == 400   # restored cookie


def test_the_approval_uses_what_the_owner_saw_not_the_resubmitted_form(db):
    with _client(db) as c:
        cl = _register(c, redirect_uris=[CALLBACK, "http://localhost:5000/cb"])
        _, challenge = _pkce()
        q = {"client_id": cl["client_id"], "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": challenge,
             "code_challenge_method": "S256"}
        c.get("/oauth/authorize", params=q)
        c.post("/login/link", data={"token": TOKEN})
        nonce = re.search(r'name="nonce" value="([^"]+)"', c.get("/oauth/authorize", params=q).text).group(1)
        r = c.post("/oauth/authorize", data={**q, "redirect_uri": "http://localhost:5000/cb", "nonce": nonce, "decision": "allow"})
        assert r.headers["location"].startswith(CALLBACK + "?")


def test_junk_registrations_cannot_lock_out_a_real_sign_in(db, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_PENDING", 5)
    with _client(db) as c:
        cl, _ = _grant(c)                                     # approved: never evicted
        for _ in range(20):
            _register(c, client_name="junk")
        real = _register(c, client_name="Claude")             # still accepted
        assert db.oauth_clients.find_one({"_id": real["client_id"]}) and db.oauth_clients.find_one({"_id": cl["client_id"]})
        assert oauth.pending_registrations(db) == 5
        page = c.get("/security").text
        assert "5 registrations never approved" in page
        assert c.post("/security/apps/pending/delete").status_code == 303
        assert oauth.pending_registrations(db) == 0 and db.oauth_clients.find_one({"_id": cl["client_id"]})


def test_consent_page_discloses_real_account_uploads(db):
    with _client(db) as c:
        cl = _register(c)
        _, challenge = _pkce()
        q = {"client_id": cl["client_id"], "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": challenge,
             "code_challenge_method": "S256"}
        c.get("/oauth/authorize", params=q)
        c.post("/login/link", data={"token": TOKEN})
        page = c.get("/oauth/authorize", params=q).text
        assert "upload holdings and cash for your real accounts" in page and "never place a trade in a real account" in page


def test_chatgpt_can_connect_and_every_authorization_response_names_the_issuer(db):
    """ChatGPT's stable callback needs RFC 9207 (iss on success and on errors) and offline_access advertised."""
    with _client(db) as c:
        md = c.get("/.well-known/oauth-authorization-server").json()
        assert md["authorization_response_iss_parameter_supported"] is True and "offline_access" in md["scopes_supported"]
        cb = "https://chatgpt.com/connector_platform_oauth_redirect"
        cl = c.post("/oauth/register", json={"client_name": "ChatGPT", "redirect_uris": [cb],
                                              "token_endpoint_auth_method": "none"}).json()
        verifier, challenge = _pkce()
        q = {"client_id": cl["client_id"], "redirect_uri": cb, "response_type": "code", "state": "x",
             "code_challenge": challenge, "code_challenge_method": "S256", "resource": ORIGIN + "/mcp",
             "scope": "mcp offline_access"}
        bad = c.get("/oauth/authorize", params={**q, "code_challenge_method": "plain"})
        assert parse_qs(urlsplit(bad.headers["location"]).query)["iss"] == [ORIGIN]          # iss on an error too
        c.get("/oauth/authorize", params=q)
        c.post("/login/link", data={"token": TOKEN})
        nonce = re.search(r'name="nonce" value="([^"]+)"', c.get("/oauth/authorize", params=q).text).group(1)
        back = parse_qs(urlsplit(c.post("/oauth/authorize", data={**q, "nonce": nonce, "decision": "allow"}).headers["location"]).query)
        assert back["iss"] == [ORIGIN]
        tok = c.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": cl["client_id"],
                                           "code": back["code"][0], "redirect_uri": cb, "code_verifier": verifier,
                                           "resource": ORIGIN + "/mcp"}).json()
        assert tok["refresh_token"] and _tools(c, tok["access_token"]).status_code == 200
