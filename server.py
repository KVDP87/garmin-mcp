"""
Garmin Connect MCP Server
Exposes Garmin health & fitness data as MCP tools for Claude.
Transport: Streamable HTTP (Railway-compatible)
"""

import os
import json
import time
import html
import errno
import secrets
import logging
from datetime import date, timedelta
from typing import Optional

import garminconnect
from mcp.server.fastmcp import FastMCP

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("garmin-mcp")

# ── Auth ──────────────────────────────────────────────────────────────────────
TOKEN_PATH = os.environ.get("GARMIN_TOKEN_PATH", "/data/garmin_tokens.json")
EMAIL      = os.environ.get("GARMIN_EMAIL", "")
PASSWORD   = os.environ.get("GARMIN_PASSWORD", "")

_client: Optional[garminconnect.Garmin] = None


def _save_tokens(g: garminconnect.Garmin) -> None:
    """Persist the current session token to TOKEN_PATH as a single string.

    Some platforms mount the token as a read-only secret (e.g. Render's
    /etc/secrets). The write-back then fails with EROFS, which is harmless — the
    token was already loaded for this session — so we log and skip rather than
    crash. Other OSErrors still propagate.
    """
    try:
        token_dir = os.path.dirname(TOKEN_PATH)
        if token_dir:
            os.makedirs(token_dir, exist_ok=True)
        with open(TOKEN_PATH, "w") as f:
            f.write(g.client.dumps())
        log.info("Tokens saved to %s", TOKEN_PATH)
    except OSError as e:
        if e.errno == errno.EROFS:
            log.warning("Token path %s is read-only; skipping token write-back", TOKEN_PATH)
            return
        raise


def get_client() -> garminconnect.Garmin:
    global _client
    if _client is not None:
        return _client

    g = garminconnect.Garmin(email=EMAIL, password=PASSWORD, prompt_mfa=None)

    # 1) Try the saved token file first.
    if os.path.exists(TOKEN_PATH):
        try:
            with open(TOKEN_PATH) as f:
                tokenstore = f.read().strip()
            if tokenstore:
                log.info("Loading tokens from %s", TOKEN_PATH)
                g.login(tokenstore=tokenstore)
                # Persist again in case garminconnect refreshed the token during login.
                _save_tokens(g)
                _client = g
                return _client
            log.warning("Token file %s is empty, falling back to email/password", TOKEN_PATH)
        except Exception as e:
            log.warning("Token load failed (%s), falling back to email/password", e)

    # 2) Fall back to email/password login, then save the fresh token.
    log.info("Authenticating with email/password")
    g.login()
    _save_tokens(g)
    _client = g
    return _client


def _today() -> str:
    return date.today().isoformat()


def _safe(fn, *args, **kwargs):
    """Call a Garmin API method; return error dict on failure."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        log.error("Garmin API error: %s", e)
        return {"error": str(e)}


# ── OAuth 2.1 authorization (MCP authorization spec 2025-06-18) ────────────────
# claude.ai's custom connector requires the MCP server to act as an OAuth 2.1
# Authorization Server: discovery, Dynamic Client Registration, a PKCE
# authorization-code flow, and a bearer-protected /mcp endpoint. The mcp SDK
# supplies the protocol layer (the /.well-known discovery docs, /register, /token
# with PKCE S256 verification, and the /mcp bearer gate). We supply the storage
# and a password gate at /authorize via OAuthAuthorizationServerProvider.
#
# Auth is enabled only when MCP_AUTH_PASSWORD is set. Without it the server runs
# unauthenticated (convenient for local dev), exactly as before.

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import AnyHttpUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from urllib.parse import urlparse

# Public HTTPS base URL of this server, used as the OAuth issuer and the allowed
# Host for DNS-rebinding protection. PUBLIC_URL wins; otherwise fall back to the
# platform-provided domain (Railway / Render).
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
if not PUBLIC_URL and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
    PUBLIC_URL = f"https://{os.environ['RAILWAY_PUBLIC_DOMAIN']}"
if not PUBLIC_URL and os.environ.get("RENDER_EXTERNAL_URL"):
    PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")

MCP_AUTH_PASSWORD = os.environ.get("MCP_AUTH_PASSWORD", "")
OAUTH_STATE_PATH  = os.environ.get("OAUTH_STATE_PATH", "/data/oauth_state.json")
AUTH_ENABLED      = bool(MCP_AUTH_PASSWORD)

AUTH_CODE_TTL     = 300     # authorization code lifetime (seconds)
ACCESS_TOKEN_TTL  = 3600    # access token lifetime (seconds)
PENDING_LOGIN_TTL = 600     # password-form session lifetime (seconds)


class GarminOAuthProvider:
    """OAuthAuthorizationServerProvider backed by a JSON file on the /data volume.

    Long-lived state (registered clients, access & refresh tokens) is persisted so
    claude.ai stays connected across Railway restarts. Authorization codes and
    pending password-form sessions are short-lived and kept in memory only.
    """

    def __init__(self, state_path: str):
        self.state_path = state_path
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        self.auth_codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, dict] = {}
        self._load()

    # ── persistence ──
    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path) as f:
                data = json.load(f)
            self.clients = {
                k: OAuthClientInformationFull.model_validate(v)
                for k, v in data.get("clients", {}).items()
            }
            self.access_tokens = {
                k: AccessToken.model_validate(v)
                for k, v in data.get("access_tokens", {}).items()
            }
            self.refresh_tokens = {
                k: RefreshToken.model_validate(v)
                for k, v in data.get("refresh_tokens", {}).items()
            }
            log.info("Loaded OAuth state: %d clients, %d access tokens",
                     len(self.clients), len(self.access_tokens))
        except Exception as e:
            log.warning("Could not load OAuth state (%s); starting empty", e)

    def _save(self) -> None:
        state_dir = os.path.dirname(self.state_path)
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        data = {
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access_tokens": {k: v.model_dump(mode="json") for k, v in self.access_tokens.items()},
            "refresh_tokens": {k: v.model_dump(mode="json") for k, v in self.refresh_tokens.items()},
        }
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.state_path)  # atomic on POSIX

    # ── Dynamic Client Registration (RFC 7591) ──
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.clients[client_info.client_id] = client_info
        self._save()
        log.info("Registered OAuth client %s", client_info.client_id)

    # ── Authorization (gated by the /login password form) ──
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        # The SDK has already validated client, redirect_uri, scope and the PKCE
        # challenge. Stash the request and send the browser to our password form;
        # the auth code is minted only after the password checks out.
        login_id = secrets.token_urlsafe(32)
        self.pending[login_id] = {
            "client_id": client.client_id,
            "params": params,
            "created": time.time(),
        }
        return f"{PUBLIC_URL}/login?login_id={login_id}"

    def _pending_valid(self, login_id: str) -> dict | None:
        entry = self.pending.get(login_id)
        if not entry:
            return None
        if time.time() - entry["created"] > PENDING_LOGIN_TTL:
            self.pending.pop(login_id, None)
            return None
        return entry

    def complete_authorization(self, login_id: str) -> str:
        """Called by POST /login once the password is verified. Mints an
        authorization code and returns the client redirect URL (code + state)."""
        entry = self.pending.pop(login_id)
        params: AuthorizationParams = entry["params"]
        code = secrets.token_urlsafe(32)  # > 256 bits of entropy
        self.auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=entry["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="garmin-owner",
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # ── Token exchange (SDK verifies PKCE + redirect_uri + expiry first) ──
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.auth_codes.get(authorization_code)
        if code and code.client_id == client.client_id:
            return code
        return None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        self.auth_codes.pop(authorization_code.code, None)  # one-time use
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.subject)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        rt = self.refresh_tokens.get(refresh_token)
        if rt and rt.client_id == client.client_id:
            return rt
        return None

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotate: invalidate the presented refresh token, issue a fresh pair.
        self.refresh_tokens.pop(refresh_token.token, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.subject)

    async def load_access_token(self, token: str) -> AccessToken | None:
        at = self.access_tokens.get(token)
        if not at:
            return None
        if at.expires_at and at.expires_at < int(time.time()):
            self.access_tokens.pop(token, None)
            self._save()
            return None
        return at

    async def revoke_token(self, token) -> None:
        t = getattr(token, "token", None)
        if self.access_tokens.pop(t, None) is not None or self.refresh_tokens.pop(t, None) is not None:
            self._save()

    def _issue(self, client_id: str, scopes: list[str], subject: str | None) -> OAuthToken:
        scopes = scopes or []
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = int(time.time())
        self.access_tokens[access] = AccessToken(
            token=access, client_id=client_id, scopes=scopes,
            expires_at=now + ACCESS_TOKEN_TTL, subject=subject,
        )
        self.refresh_tokens[refresh] = RefreshToken(
            token=refresh, client_id=client_id, scopes=scopes, subject=subject,
        )
        self._save()
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )


def _login_page(login_id: str, error: str = "") -> str:
    err_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Garmin MCP — Authorize</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#0b0b0c; color:#eee;
         display:flex; min-height:100vh; align-items:center; justify-content:center; margin:0; }}
  form {{ background:#17181b; padding:2rem; border-radius:12px; width:320px;
          box-shadow:0 10px 40px rgba(0,0,0,.4); }}
  h1 {{ font-size:1.1rem; margin:0 0 .25rem; }}
  p  {{ font-size:.85rem; color:#aaa; margin:.25rem 0 1rem; }}
  .err {{ color:#ff6b6b; }}
  input {{ width:100%; box-sizing:border-box; padding:.6rem; margin-bottom:1rem;
           border-radius:8px; border:1px solid #333; background:#0e0f11; color:#eee; }}
  button {{ width:100%; padding:.6rem; border:0; border-radius:8px;
            background:#3b82f6; color:#fff; font-weight:600; cursor:pointer; }}
</style></head><body>
<form method="post" action="/login">
  <h1>Garmin MCP</h1>
  <p>Enter the access password to connect this server.</p>
  {err_html}
  <input type="hidden" name="login_id" value="{html.escape(login_id)}">
  <input type="password" name="password" placeholder="Password" autofocus required>
  <button type="submit">Authorize</button>
</form></body></html>"""


# ── MCP Server ────────────────────────────────────────────────────────────────
oauth_provider: Optional[GarminOAuthProvider] = None
_auth_settings: Optional[AuthSettings] = None
if AUTH_ENABLED:
    if not PUBLIC_URL:
        raise RuntimeError(
            "MCP_AUTH_PASSWORD is set but no public URL is available "
            "(set PUBLIC_URL, or rely on RAILWAY_PUBLIC_DOMAIN / RENDER_EXTERNAL_URL); "
            "the OAuth issuer URL cannot be determined."
        )
    oauth_provider = GarminOAuthProvider(OAUTH_STATE_PATH)
    _auth_settings = AuthSettings(
        issuer_url=AnyHttpUrl(PUBLIC_URL),
        resource_server_url=AnyHttpUrl(f"{PUBLIC_URL}/mcp"),
        client_registration_options=ClientRegistrationOptions(enabled=True),
        required_scopes=None,
    )
    log.info("OAuth enabled; issuer=%s", PUBLIC_URL)
else:
    log.warning("MCP_AUTH_PASSWORD not set — running WITHOUT authentication")


def _build_transport_security() -> TransportSecuritySettings:
    """DNS-rebinding protection allowlist.

    FastMCP auto-enables protection with a localhost-only allowlist because the
    server is constructed before we switch the bind host to 0.0.0.0. Behind a
    platform proxy (Railway/Render) the public Host header would then be rejected
    with 421 Misdirected Request, so we must allow the public domain explicitly.
    """
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    if PUBLIC_URL:
        parsed = urlparse(PUBLIC_URL)
        if parsed.netloc:
            hosts.append(parsed.netloc)          # e.g. garmin-mcp-23lo.onrender.com
            hosts.append(f"{parsed.netloc}:*")   # tolerate an explicit port
            origins.append(f"{parsed.scheme}://{parsed.netloc}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


mcp = FastMCP(
    "Garmin Connect",
    instructions="Access all Garmin Connect health and fitness data on demand.",
    auth_server_provider=oauth_provider,
    auth=_auth_settings,
    transport_security=_build_transport_security(),
)


# ── Health check ──────────────────────────────────────────────────────────────
# Railway's healthcheck does a plain GET and needs a 2xx. The MCP endpoint (/mcp)
# returns 406 to a plain GET by design, so we expose a dedicated liveness route.
# Custom routes are not bearer-gated, so /healthz stays reachable even with auth
# on, and it makes no Garmin call so the container reports healthy even if Garmin
# login is briefly rate-limited at startup.
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# ── Password gate for /authorize (registered only when auth is enabled) ────────
async def login_form(request: Request) -> HTMLResponse:
    login_id = request.query_params.get("login_id", "")
    if not oauth_provider or not oauth_provider._pending_valid(login_id):
        return HTMLResponse("<h1>Invalid or expired authorization request.</h1>", status_code=400)
    return HTMLResponse(_login_page(login_id))


async def login_submit(request: Request):
    form = await request.form()
    login_id = str(form.get("login_id", ""))
    password = str(form.get("password", ""))
    if not oauth_provider or not oauth_provider._pending_valid(login_id):
        return HTMLResponse("<h1>Invalid or expired authorization request.</h1>", status_code=400)
    if not secrets.compare_digest(password, MCP_AUTH_PASSWORD):
        return HTMLResponse(_login_page(login_id, "Incorrect password."), status_code=401)
    return RedirectResponse(oauth_provider.complete_authorization(login_id), status_code=302)


if AUTH_ENABLED:
    mcp.custom_route("/login", methods=["GET"])(login_form)
    mcp.custom_route("/login", methods=["POST"])(login_submit)


# ── Daily Stats & Summary ─────────────────────────────────────────────────────

@mcp.tool()
def get_daily_summary(target_date: str = "") -> dict:
    """
    Get the full daily activity summary: steps, distance, calories, floors,
    resting HR, average stress, body battery start/end, and more.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_user_summary, d)


@mcp.tool()
def get_stats(target_date: str = "") -> dict:
    """
    Get detailed daily stats including heart rate zones, intensity minutes,
    moderate/vigorous activity, steps goal progress.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_stats, d)


@mcp.tool()
def get_steps(target_date: str = "") -> dict:
    """
    Get step data for the day broken down in time buckets.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_steps_data, d)


@mcp.tool()
def get_steps_range(start_date: str, end_date: str) -> list:
    """
    Get daily step totals over a date range.
    start_date / end_date: YYYY-MM-DD.
    """
    g = get_client()
    return _safe(g.get_daily_steps, start_date, end_date)


# ── Heart Rate ────────────────────────────────────────────────────────────────

@mcp.tool()
def get_heart_rate(target_date: str = "") -> dict:
    """
    Get heart rate data for the day: resting HR, min/max, and intraday readings.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_heart_rates, d)


# ── HRV ──────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_hrv(target_date: str = "") -> dict:
    """
    Get HRV (Heart Rate Variability) data: overnight HRV status, 5-min readings,
    weekly average, and feedback phrase.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_hrv_data, d)


# ── Sleep ─────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_sleep(target_date: str = "") -> dict:
    """
    Get full sleep data: sleep score, stages (deep/light/REM/awake), start/end
    times, average SpO2, respiration, and restlessness.
    target_date: YYYY-MM-DD (defaults to today — returns last night's sleep).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_sleep_data, d)


# ── Body Battery ──────────────────────────────────────────────────────────────

@mcp.tool()
def get_body_battery(start_date: str = "", end_date: str = "") -> list:
    """
    Get body battery charged/drained values over a date range.
    Defaults to today only if no dates provided.
    start_date / end_date: YYYY-MM-DD.
    """
    s = start_date or _today()
    e = end_date or _today()
    g = get_client()
    return _safe(g.get_body_battery, s, e)


# ── Stress ────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_stress(target_date: str = "") -> dict:
    """
    Get stress level data for the day: overall stress score, timeline of
    stress readings throughout the day (rest/low/medium/high/stress).
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_stress_data, d)


# ── SpO2 ──────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_spo2(target_date: str = "") -> dict:
    """
    Get SpO2 (blood oxygen saturation) readings for the day.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_spo2_data, d)


# ── Respiration ───────────────────────────────────────────────────────────────

@mcp.tool()
def get_respiration(target_date: str = "") -> dict:
    """
    Get respiration (breathing rate) data for the day.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_respiration_data, d)


# ── Body Composition ──────────────────────────────────────────────────────────

@mcp.tool()
def get_body_composition(target_date: str = "") -> dict:
    """
    Get body composition data: weight, BMI, body fat %, muscle mass, bone mass,
    hydration. Pulled from a scale synced to Connect.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_body_composition, d)


@mcp.tool()
def get_body_composition_range(start_date: str, end_date: str) -> dict:
    """
    Get body composition data over a date range.
    start_date / end_date: YYYY-MM-DD.
    """
    g = get_client()
    return _safe(g.get_body_composition, start_date, end_date)


@mcp.tool()
def get_weigh_ins(start_date: str = "", end_date: str = "") -> dict:
    """
    Get weigh-in entries (scale measurements) over a date range.
    Defaults to last 7 days if no dates given.
    start_date / end_date: YYYY-MM-DD.
    """
    e = end_date or _today()
    s = start_date or (date.today() - timedelta(days=7)).isoformat()
    g = get_client()
    return _safe(g.get_weigh_ins, s, e)


# ── Activities ────────────────────────────────────────────────────────────────

@mcp.tool()
def get_activities(start_date: str = "", end_date: str = "", limit: int = 20) -> list:
    """
    Get a list of activities (runs, rides, strength, etc.) with distance,
    duration, average HR, pace/speed, calories, and sport type.
    Defaults to last 14 days.
    start_date / end_date: YYYY-MM-DD. limit: max number of activities (max 100).
    """
    e = end_date or _today()
    s = start_date or (date.today() - timedelta(days=14)).isoformat()
    g = get_client()
    result = _safe(g.get_activities_by_date, s, e)
    if isinstance(result, list):
        return result[: min(limit, 100)]
    return result


@mcp.tool()
def get_activity_details(activity_id: str) -> dict:
    """
    Get full detail for a specific activity by its ID (splits, laps, HR zones,
    elevation, cadence, etc.).
    activity_id: Garmin activity ID string (get from get_activities).
    """
    g = get_client()
    return _safe(g.get_activity_details, activity_id)


@mcp.tool()
def get_last_activity() -> dict:
    """
    Get the most recent activity.
    """
    g = get_client()
    activities = _safe(g.get_activities, 0, 1)
    if isinstance(activities, list) and activities:
        return activities[0]
    return activities


# ── Training Status & Readiness ───────────────────────────────────────────────

@mcp.tool()
def get_training_readiness(target_date: str = "") -> list:
    """
    Get training readiness score and contributing factors (sleep, HRV, recovery,
    acute load, etc.).
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_training_readiness, d)


@mcp.tool()
def get_training_status(target_date: str = "") -> dict:
    """
    Get training status (productive, maintaining, peaking, overreaching, etc.)
    and current VO2 Max estimate.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_training_status, d)


@mcp.tool()
def get_fitnessage(target_date: str = "") -> dict:
    """
    Get Garmin's Fitness Age estimate.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_fitnessage_data, d)


# ── Personal Records ──────────────────────────────────────────────────────────

@mcp.tool()
def get_personal_records() -> list:
    """
    Get personal records (fastest 1km, 5km, 10km, longest ride, etc.) for your
    own profile.
    """
    g = get_client()
    return _safe(g.get_personal_record)


# ── Race Predictions ──────────────────────────────────────────────────────────

@mcp.tool()
def get_race_predictions() -> dict:
    """
    Get Garmin's predicted race times for 5K, 10K, half marathon, marathon
    based on current fitness.
    """
    g = get_client()
    return _safe(g.get_race_predictions)


# ── Lactate Threshold ─────────────────────────────────────────────────────────

@mcp.tool()
def get_lactate_threshold() -> dict:
    """
    Get the latest lactate threshold speed and heart rate estimate.
    """
    g = get_client()
    return _safe(g.get_lactate_threshold)


# ── Weekly Summary ────────────────────────────────────────────────────────────

@mcp.tool()
def get_weekly_intensity_minutes(start_date: str = "", end_date: str = "") -> list:
    """
    Get weekly moderate/vigorous intensity minute totals.
    Defaults to last 4 weeks.
    start_date / end_date: YYYY-MM-DD.
    """
    e = end_date or _today()
    s = start_date or (date.today() - timedelta(weeks=4)).isoformat()
    g = get_client()
    return _safe(g.get_weekly_intensity_minutes, s, e)


# ── Floors ────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_floors(target_date: str = "") -> dict:
    """
    Get floors climbed data for the day.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return _safe(g.get_floors, d)


# ── User Profile & Devices ────────────────────────────────────────────────────

@mcp.tool()
def get_user_profile() -> dict:
    """
    Get basic user profile: name, display name, age, height, weight settings.
    """
    g = get_client()
    return _safe(g.get_user_profile)


@mcp.tool()
def get_devices() -> list:
    """
    Get list of connected Garmin devices with model, firmware version,
    last synced time, and battery status.
    """
    g = get_client()
    return _safe(g.get_devices)


@mcp.tool()
def get_device_settings(device_id: str) -> dict:
    """
    Get settings for a specific device (get device_id from get_devices).
    """
    g = get_client()
    return _safe(g.get_device_settings, device_id)


# ── Workouts ──────────────────────────────────────────────────────────────────

@mcp.tool()
def get_workouts(limit: int = 20, start: int = 0) -> list:
    """
    Get saved/scheduled workouts from Garmin Connect.
    limit: number to return (max 100). start: offset for pagination.
    """
    g = get_client()
    return _safe(g.get_workouts, start, min(limit, 100))


# ── Goals ─────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_active_goals() -> list:
    """
    Get active user goals (steps, calories, activity minutes, etc.).
    """
    g = get_client()
    return _safe(g.get_goals, "active")


# ── Badges ────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_earned_badges() -> list:
    """
    Get list of earned badges and achievements.
    """
    g = get_client()
    return _safe(g.get_earned_badges)


# ── Gear ──────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_gear() -> list:
    """
    Get gear (shoes, bikes, etc.) with usage stats (distance, activities) for
    your own profile.
    """
    g = get_client()
    profile = _safe(g.get_user_profile)
    if isinstance(profile, dict) and profile.get("id"):
        return _safe(g.get_gear, str(profile["id"]))
    return {"error": "Could not resolve profile id for gear lookup"}


# ── Convenience: Full Daily Snapshot ─────────────────────────────────────────

@mcp.tool()
def get_daily_snapshot(target_date: str = "") -> dict:
    """
    Get a combined snapshot of the most important daily metrics in one call:
    summary stats, sleep, HRV, body battery, stress, and SpO2.
    Slightly slower (6 API calls) but gives the full picture at once.
    target_date: YYYY-MM-DD (defaults to today).
    """
    d = target_date or _today()
    g = get_client()
    return {
        "date": d,
        "summary":      _safe(g.get_user_summary, d),
        "sleep":        _safe(g.get_sleep_data, d),
        "hrv":          _safe(g.get_hrv_data, d),
        "body_battery": _safe(g.get_body_battery, d, d),
        "stress":       _safe(g.get_stress_data, d),
        "spo2":         _safe(g.get_spo2_data, d),
    }


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    log.info("Starting Garmin MCP server on port %d", port)
    mcp.settings.host = "0.0.0.0"
    mcp.settings.port = port
    mcp.run(transport="streamable-http")
