# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An MCP (Model Context Protocol) server that exposes Garmin Connect health & fitness data as tools for Claude. It wraps the `garminconnect` Python library with `FastMCP` and serves over **Streamable HTTP** so it can run on Railway. Deployment target is a Docker container on Railway with a mounted `/data` volume for the auth token.

## Commands

```bash
# Install deps (the server only needs these three; see requirements.txt)
pip install -r requirements.txt

# Run the server locally (defaults to port 8000, token path /data/garmin_tokens.json)
python server.py

# Override the token path for local dev (the default /data is Linux/Railway-only)
GARMIN_TOKEN_PATH=./garmin_tokens.json PORT=8000 python server.py

# Generate an auth token once, interactively (handles MFA) — produces garmin_tokens.json
python auth_setup.py

# Smoke-test every wrapped Garmin endpoint directly against the API (no MCP layer).
# Reads GARMIN_EMAIL / GARMIN_PASSWORD from env; caches a token in garmin_tokens.json.
python test_tools.py
```

There is **no test framework** (pytest etc.). `test_tools.py` is a standalone manual integration script, not a unit-test suite — it logs in for real and prints a pass/fail table per endpoint.

## Auth model (the core design)

Auth is the most important thing to understand. `get_client()` in `server.py` is the single entry point; all tools call it lazily (nothing authenticates at import or startup).

Order of operations:
1. **Token file first** — if `GARMIN_TOKEN_PATH` (default `/data/garmin_tokens.json`) exists and is non-empty, log in with it via `g.login(tokenstore=<string>)`, then immediately re-save (garminconnect may refresh the token during login).
2. **Fallback** — otherwise log in with `GARMIN_EMAIL` / `GARMIN_PASSWORD` and save the fresh token to the token path.

Key facts:
- The token is a **single opaque string** produced by `g.client.dumps()` and consumed by `g.login(tokenstore=...)`. It happens to be JSON text (an object with `di_token` etc.), but treat it as one string: read/write the whole file as text and hand it straight to `login(tokenstore=...)`. Do **not** restructure it with `json.dump`/`json.load` into a different shape — `auth_setup.py` and `server.py` must stay byte-for-byte consistent on what they write and read.
- The authenticated client is cached in the module-global `_client` for the process lifetime.
- The server runs headless with `prompt_mfa=None`, so it **cannot** complete MFA. Any account with 2FA must be bootstrapped with `auth_setup.py` (interactive) and the resulting token mounted at `/data`.

## Two separate auth layers — don't conflate them

There are two independent authentication concerns in this codebase:
1. **Server → Garmin** (the `get_client()` token flow above). This is the Garmin credential.
2. **claude.ai → this server** (OAuth 2.1, below). This gates who may call the MCP endpoint.

## Connector OAuth (OAuth 2.1 + PKCE + DCR, MCP authorization spec 2025-06-18)

claude.ai custom connectors require the server to act as an OAuth 2.1 Authorization Server. The `mcp` SDK supplies the protocol layer; `server.py` supplies a provider + a password gate.

- **What the SDK does** (given `auth_server_provider` + `AuthSettings` on `FastMCP`): mounts `/.well-known/oauth-authorization-server` (RFC 8414), `/.well-known/oauth-protected-resource/mcp` (RFC 9728), `/register` (DCR, RFC 7591), `/authorize`, `/token`, `/revoke`; verifies PKCE S256, redirect_uri, code expiry, and client auth in the token handler; wraps `/mcp` with a bearer gate that 401s with a `WWW-Authenticate: ... resource_metadata=` pointer. Do **not** re-implement any of this.
- **What `server.py` adds**: `GarminOAuthProvider` (the SDK's `OAuthAuthorizationServerProvider`) storing clients/tokens, and a password-gated `/authorize`. `provider.authorize()` doesn't issue a code directly — it stashes the validated request and redirects to the custom `/login` form; only after the password matches `MCP_AUTH_PASSWORD` does `complete_authorization()` mint the code and redirect back to the client. PKCE is enforced by the SDK at `/token`, so the provider never checks it.
- **Enable/disable:** auth turns on only when `MCP_AUTH_PASSWORD` is set. Unset → the server runs unauthenticated (local dev), `oauth_provider`/`auth` are `None`, and `/login` is not registered. FastMCP requires provider and `auth` to be passed together or not at all.
- **State persistence:** registered clients + access/refresh tokens are persisted to `OAUTH_STATE_PATH` (default `/data/oauth_state.json`) so claude.ai survives Railway restarts. Authorization codes and pending login sessions are in-memory only (short-lived). Access tokens and refresh tokens are opaque random strings (not JWTs), looked up server-side via `load_access_token`.
- **`PUBLIC_URL` is mandatory when auth is on** — it's the OAuth issuer and must be the real public HTTPS URL. Falls back to `https://$RAILWAY_PUBLIC_DOMAIN`. A wrong issuer breaks discovery for claude.ai.
- **Required env when deploying with auth:** `MCP_AUTH_PASSWORD`, and `PUBLIC_URL` (or Railway's `RAILWAY_PUBLIC_DOMAIN`).
- Custom routes (`/healthz`, `/login`) are **not** bearer-gated; only `/mcp` is.

## garminconnect 0.3.5 API gotchas

This repo pins `garminconnect>=0.3.5`. Older docs/snippets (including `CLAUDE_CODE_INSTRUCTIONS_MCP_SERVER.md` in this repo, which is an outdated scratch spec) use a different API that will fail. When adding or editing tools, use the 0.3.5 forms:

- Tokens: `g.login(tokenstore=str)` / `g.client.dumps()` — **not** `g.set_tokens()` / `g.get_tokens()` (those don't exist).
- Fitness age: `g.get_fitnessage_data(date)` — not `g.get_fitnessage`.
- `g.get_activities_by_date(start, end, activitytype=None, sortorder=None)` — has **no** limit/offset args; slice the result list in Python instead.
- `g.get_personal_record()` takes **no** argument.
- `g.get_gear(userProfileNumber)` needs the **numeric** profile id (`g.get_user_profile()["id"]`), not the display name.
- Display name is `g.display_name` — there is no `g.profile` dict.

Verify any unfamiliar method with `python -c "import garminconnect, inspect; print(inspect.signature(garminconnect.Garmin.<method>))"` before wiring it into a tool.

## Tool conventions in server.py

- Every tool is a thin `@mcp.tool()` function that calls `get_client()` then wraps the API call in `_safe(...)`, which catches exceptions and returns `{"error": str(e)}` instead of raising — so a failing endpoint degrades gracefully rather than killing the request.
- Date params default to today via `_today()`; date-range params default to a sensible window (7/14 days, 4 weeks).
- To add a tool: write the function, decorate with `@mcp.tool()`, give it a clear docstring (the docstring is the tool description Claude sees), and route through `_safe`.

## Deployment constraints (Railway)

- **Healthcheck:** `railway.toml` points `healthcheckPath` at `/healthz`, a dedicated `@mcp.custom_route` returning 200 with no Garmin call. Do **not** point it at `/mcp` — a plain GET to the MCP endpoint returns 406 by design and will fail the healthcheck / cause a restart loop. Keep `/healthz` free of any auth or Garmin calls so the container reports healthy even when Garmin login is rate-limited.
- **Cloudflare / datacenter IPs:** Garmin fronts login with Cloudflare, which frequently 403-blocks fresh SSO logins from cloud/datacenter IPs. This is the reason for the token-first design: bootstrap the token locally (residential IP) with `auth_setup.py` and mount it at `/data`, so the container avoids full SSO login.

## Local dev on Windows

- Garmin login can fail with `SSL: CERTIFICATE_VERIFY_FAILED` if antivirus HTTPS scanning (e.g. Avast Web Shield) is intercepting TLS — its root CA isn't in Python's certifi bundle. Fixes: `pip install pip-system-certs` (use the Windows trust store) or disable the AV's HTTPS scanning. Disabling AV scanning is also needed for garminconnect's browser-impersonation to get past Cloudflare.
- Repeated logins trigger Garmin's `429` rate limit; the token cache exists partly to avoid this. Avoid login loops when testing.
- Console encoding: scripts print emoji; on cp1252 terminals reconfigure stdout to UTF-8 (see the top of `test_tools.py`).
