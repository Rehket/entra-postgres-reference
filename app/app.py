"""Postgres + Entra demo: one container app, two ways of signing in to Postgres, no secrets.

* As the SERVICE: a connection pool signs in as the container app's user-assigned managed identity.
  Every new connection gets a fresh token (azure-postgresql-auth's EntraConnection); the
  credential caches tokens, so this costs nothing per connection.

* As the PERSON: the user signs in to this app with Entra. The token the app receives is for the
  app's own API (aud = this app). The backend exchanges it on-behalf-of the user for a token for
  Azure Database for PostgreSQL, and opens a connection as them: Postgres sees their own role.

The app's Entra credential is the same managed identity (a federated identity credential on the
app registration), so there is no client secret anywhere.

Run in Azure Container Apps (see infra/main.bicep). Locally there is no managed identity.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import json
import logging
import os
import secrets
import time

import msal
import psycopg
from azure.identity import ManagedIdentityCredential
from azure_postgresql_auth.psycopg3 import EntraConnection
from datastar_py import ServerSentEventGenerator as SSE
from datastar_py.starlette import DatastarResponse, read_signals
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

log = logging.getLogger("pg-demo")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logging.getLogger("azure").setLevel(logging.WARNING)

ENV = {k: os.environ[k] for k in ("AZURE_CLIENT_ID", "TENANT_ID", "PGHOST", "PGDATABASE", "PGUSER",
                                  "WEB_CLIENT_ID", "WEB_SCOPE", "PUBLIC_URL")}
AUTHORITY = f"https://login.microsoftonline.com/{ENV['TENANT_ID']}"
POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
REDIRECT_URI = ENV["PUBLIC_URL"] + "/auth/callback"
WHO_SQL = ("select current_user, session_user, "
           "pg_has_role(current_user, 'azure_pg_admin', 'member') as is_admin, "
           "inet_server_addr()::text as server_address")

DATASTAR = ('<script type="module" crossorigin="anonymous" '
            'src="https://cdn.jsdelivr.net/gh/starfederation/datastar@v1.0.5/bundles/datastar.js" '
            'integrity="sha384-I5ZBss7tGk4woQRId7UUph5fK/sRNd610VQSd68g7pwCBr4VnUB9GwSvBez2roGF"></script>')

# The container app's user-assigned identity. With a user-assigned identity the client ID is required.
IDENTITY = ManagedIdentityCredential(client_id=ENV["AZURE_CLIENT_ID"])

# --------------------------------------------------------------------------- the service's pool

# max_lifetime: connections are closed and reopened (with a new token) after 30 minutes. Postgres
# checks the token only when a connection opens, so this is not needed to stay connected. It bounds
# how long a connection outlives a revoked identity or a dropped role grant.
POOL = ConnectionPool(
    conninfo=f"host={ENV['PGHOST']} dbname={ENV['PGDATABASE']} sslmode=require",
    connection_class=EntraConnection,
    kwargs={"credential": IDENTITY, "user": ENV["PGUSER"], "application_name": "pg-demo-service"},
    min_size=1, max_size=4, max_lifetime=30 * 60, open=False,
)

# --------------------------------------------------------------------------- the web app's Entra client


def client_assertion() -> str:
    """The app registration's credential: a token the managed identity gets for Entra's token
    exchange audience. Entra accepts it because of the federated identity credential."""
    return IDENTITY.get_token("api://AzureADTokenExchange/.default").token


ENTRA = msal.ConfidentialClientApplication(
    ENV["WEB_CLIENT_ID"], authority=AUTHORITY, client_credential={"client_assertion": client_assertion})
SESSIONS: dict[str, dict] = {}  # server-side: sid -> {flow, account, claims}


def sess(request: Request) -> dict:
    sid = request.session.get("sid")
    if not sid or sid not in SESSIONS:
        sid = secrets.token_urlsafe(24)
        request.session["sid"] = sid
        SESSIONS[sid] = {}
    return SESSIONS[sid]


def claims(token: str) -> dict:
    """Decode a JWT payload for display only. Postgres verifies the signature itself."""
    p = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def cached_accounts(s: dict) -> list[dict]:
    """This session's account in the token cache, which every user of the app shares. MSAL Python's
    get_accounts() filters only by username, so match the exact account (oid.tid) here."""
    if not s.get("account"):
        return []
    return [a for a in ENTRA.get_accounts() if a.get("home_account_id") == s["account"]]


def postgres_token(s: dict) -> tuple[str, str]:
    """On-behalf-of: the user's token for this app -> the user's token for Postgres.
    Returns (assertion, postgres_token)."""
    accounts = cached_accounts(s)
    if not accounts:
        raise PermissionError("not signed in")
    r = ENTRA.acquire_token_silent([ENV["WEB_SCOPE"]], account=accounts[0])
    if not r or "access_token" not in r:
        raise PermissionError((r or {}).get("error_description", "session expired; sign in again"))
    assertion = r["access_token"]
    r = ENTRA.acquire_token_on_behalf_of(user_assertion=assertion, scopes=[POSTGRES_SCOPE])
    if "access_token" not in r:
        raise PermissionError(f"{r.get('error')}: {(r.get('error_description') or '')[:300]}")
    return assertion, r["access_token"]


# --------------------------------------------------------------------------- database work


def rows(cur: psycopg.Cursor) -> list[dict]:
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def as_person(pg_token: str, upn: str, note: str | None) -> dict:
    """One short-lived connection as the person. No pool: a pool per user holds idle connections
    for everyone who ever signed in, and each user's token is good only for their own role."""
    with psycopg.connect(host=ENV["PGHOST"], dbname=ENV["PGDATABASE"], user=upn, password=pg_token,
                         sslmode="require", application_name="pg-demo-obo", connect_timeout=15) as conn:
        with conn.cursor() as cur:
            who = rows(cur.execute(WHO_SQL))[0]
            if note:
                cur.execute("insert into notes (body) values (%s)", (note[:200],))
            visible = rows(cur.execute("select author, body, created_at from notes order by id desc limit 10"))
        return {"who": who, "notes": visible}


def as_service() -> dict:
    with POOL.connection() as conn, conn.cursor() as cur:
        who = rows(cur.execute(WHO_SQL))[0]
        visible = rows(cur.execute("select author, count(*) as notes from notes group by author order by 1"))
    stats = POOL.get_stats()
    return {"who": who, "notes by author": visible,
            "pool": {k: stats.get(k, 0) for k in ("pool_size", "pool_available", "connections_num",
                                                  "connections_lost", "connections_errors")}}


# --------------------------------------------------------------------------- HTML


def page(body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Postgres + Entra demo</title>{DATASTAR}
<style>
:root {{ --bg:#f7f7f5; --fg:#1d1d1b; --muted:#6b6b66; --card:#fff; --line:#e3e3de; --accent:#336791; --bad:#c0392b; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#141414; --fg:#ececea; --muted:#9a9a94; --card:#1e1e1e; --line:#2e2e2e; --accent:#6a9fd0; }} }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 system-ui, sans-serif; }}
main {{ max-width:960px; margin:0 auto; padding:24px 16px; }}
h1 {{ font-size:1.4rem; margin:0 0 4px; }} .muted {{ color:var(--muted); }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin:16px 0; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:16px; }}
button, .btn {{ background:var(--accent); color:#fff; border:0; border-radius:8px; padding:8px 14px; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }}
button[disabled] {{ opacity:.5; cursor:wait; }} input {{ padding:7px; border:1px solid var(--line); border-radius:6px; background:var(--card); color:var(--fg); }}
table {{ border-collapse:collapse; width:100%; font-size:13px; }} td {{ border-top:1px solid var(--line); padding:4px 6px; vertical-align:top; word-break:break-all; }}
td:first-child {{ color:var(--muted); white-space:nowrap; word-break:normal; }}
.bad {{ color:var(--bad); font-weight:600; }}
</style></head><body><main>{body}</main></body></html>""")


def kv_table(d: dict) -> str:
    def cell(v):
        return html.escape(json.dumps(v, default=str) if isinstance(v, (list, dict)) else str(v))
    return "<table>" + "".join(f"<tr><td>{html.escape(str(k))}</td><td>{cell(v)}</td></tr>"
                               for k, v in d.items()) + "</table>"


def token_summary(c: dict) -> dict:
    keys = ("aud", "iss", "ver", "scp", "upn", "oid", "appid", "azp")
    out = {k: c[k] for k in keys if k in c}
    out["expires in"] = f"{int(c['exp'] - time.time())} s"
    return out


def error_fragment(msg: str) -> str:
    return f'<div id="result" class="card"><p class="bad">{html.escape(msg)}</p></div>'


# --------------------------------------------------------------------------- routes


async def index(request: Request):
    s = sess(request)
    if not s.get("account"):
        return page("""<h1>Postgres + Entra demo</h1>
<p class="muted">Sign in with Entra; the app then connects to Postgres as you, with your own role.</p>
<a class="btn" href="/login">Sign in with Microsoft</a>
<p><a href="/service">What the service sees (managed identity)</a></p>""")
    who = html.escape(s["claims"].get("preferred_username", "?"))
    return page(f"""<h1>Postgres + Entra demo</h1>
<p class="muted">Signed in as <b>{who}</b> · <a href="/logout">sign out</a> · <a href="/service">service view</a></p>
<div class="card" data-signals="{{loading: false, note: ''}}">
  <button data-on:click="@get('/api/tokens')" data-indicator:loading data-attr:disabled="$loading">1. Exchange token (OBO)</button>
  <button data-on:click="@get('/api/me')" data-indicator:loading data-attr:disabled="$loading">2. Connect to Postgres as me</button>
  <input data-bind:note placeholder="optional: add a note as me" maxlength="200">
  <span class="muted" data-show="$loading">working…</span>
</div>
<div id="result"></div>""")


async def login(request: Request):
    s = sess(request)
    s["flow"] = ENTRA.initiate_auth_code_flow([ENV["WEB_SCOPE"]], redirect_uri=REDIRECT_URI)
    return RedirectResponse(s["flow"]["auth_uri"])


async def callback(request: Request):
    s = sess(request)
    flow = s.pop("flow", None)
    if not flow:
        return RedirectResponse("/")
    r = await asyncio.to_thread(ENTRA.acquire_token_by_auth_code_flow, flow, dict(request.query_params))
    if "access_token" not in r:
        return page(f"<h1>Sign-in failed</h1><p class='bad'>{html.escape(r.get('error', ''))}</p>"
                    f"<p>{html.escape(r.get('error_description', ''))}</p><a href='/'>back</a>")
    s["account"] = r["id_token_claims"]["oid"] + "." + r["id_token_claims"]["tid"]
    s["claims"] = r["id_token_claims"]
    return RedirectResponse("/")


async def logout(request: Request):
    s = sess(request)
    for a in cached_accounts(s):
        ENTRA.remove_account(a)
    SESSIONS.pop(request.session.get("sid", ""), None)
    request.session.clear()
    return RedirectResponse(f"{AUTHORITY}/oauth2/v2.0/logout?post_logout_redirect_uri={ENV['PUBLIC_URL']}/")


async def api_tokens(request: Request):
    s = sess(request)
    try:
        assertion, pg = await asyncio.to_thread(postgres_token, s)
    except PermissionError as e:
        return DatastarResponse(SSE.patch_elements(error_fragment(str(e))))
    except Exception:
        log.exception("token exchange failed")
        return DatastarResponse(SSE.patch_elements(error_fragment("Unexpected error; see the server log.")))
    return DatastarResponse(SSE.patch_elements(f"""<div id="result" class="grid">
  <div class="card"><b>Token the app received</b><p class="muted">audience = this app; Postgres rejects it</p>{kv_table(token_summary(claims(assertion)))}</div>
  <div class="card"><b>Token for Postgres (on-behalf-of)</b><p class="muted">audience = Azure OSSRDBMS Database; used as the password, with your UPN as the user name</p>{kv_table(token_summary(claims(pg)))}</div>
</div>"""))


async def api_me(request: Request):
    s = sess(request)
    signals = (await read_signals(request)) or {}
    try:
        _, pg = await asyncio.to_thread(postgres_token, s)
        upn = claims(pg)["upn"]
        info = await asyncio.to_thread(as_person, pg, upn, (signals.get("note") or "").strip() or None)
    except PermissionError as e:
        return DatastarResponse(SSE.patch_elements(error_fragment(str(e))))
    except psycopg.Error as e:
        return DatastarResponse(SSE.patch_elements(error_fragment(f"Postgres: {str(e).strip()[:400]}")))
    except Exception:
        log.exception("connect as person failed")
        return DatastarResponse(SSE.patch_elements(error_fragment("Unexpected error; see the server log.")))
    note_rows = "".join(f"<tr><td>{html.escape(r['author'])}</td><td>{html.escape(r['body'])}</td></tr>"
                        for r in info["notes"]) or "<tr><td colspan=2 class='muted'>no notes visible to this role</td></tr>"
    return DatastarResponse(SSE.patch_elements(f"""<div id="result" class="grid">
  <div class="card"><b>Postgres session as you</b>{kv_table(info['who'])}</div>
  <div class="card"><b>Notes this role can see</b><p class="muted">row-level security: author = current_user</p><table>{note_rows}</table></div>
</div>"""))


async def service(request: Request):
    """What the service identity sees. JSON, so `deploy.py verify` can call it too."""
    try:
        return JSONResponse(json.loads(json.dumps(await asyncio.to_thread(as_service), default=str)))
    except Exception as e:
        log.exception("service query failed")
        return JSONResponse({"error": type(e).__name__, "detail": str(e)[:400]}, status_code=500)


async def healthz(request: Request):
    return JSONResponse({"ok": True})


@contextlib.asynccontextmanager
async def lifespan(app):
    POOL.open(wait=False)  # don't block startup on the database; the first request waits instead
    yield
    POOL.close()


app = Starlette(
    routes=[Route("/", index), Route("/login", login), Route("/auth/callback", callback),
            Route("/logout", logout), Route("/api/tokens", api_tokens), Route("/api/me", api_me),
            Route("/service", service), Route("/healthz", healthz)],
    middleware=[Middleware(SessionMiddleware, secret_key=secrets.token_urlsafe(32), same_site="lax",
                           https_only=True, max_age=8 * 3600)],
    lifespan=lifespan,
)
