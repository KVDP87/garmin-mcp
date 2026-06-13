"""
Garmin Connect MCP Server
Exposes Garmin health & fitness data as MCP tools for Claude.
Transport: Streamable HTTP (Railway-compatible)
"""

import os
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
    """Persist the current session token to TOKEN_PATH as a single string."""
    token_dir = os.path.dirname(TOKEN_PATH)
    if token_dir:
        os.makedirs(token_dir, exist_ok=True)
    with open(TOKEN_PATH, "w") as f:
        f.write(g.client.dumps())
    log.info("Tokens saved to %s", TOKEN_PATH)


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


# ── MCP Server ────────────────────────────────────────────────────────────────
mcp = FastMCP(
    "Garmin Connect",
    instructions="Access all Garmin Connect health and fitness data on demand.",
)


# ── Health check ──────────────────────────────────────────────────────────────
# Railway's healthcheck does a plain GET and needs a 2xx. The MCP endpoint (/mcp)
# returns 406 to a plain GET by design, so we expose a dedicated liveness route.
# Kept intentionally lightweight (no Garmin call) so the container reports healthy
# even if Garmin login is briefly rate-limited at startup.
from starlette.requests import Request
from starlette.responses import JSONResponse


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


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
