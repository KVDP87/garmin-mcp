#!/usr/bin/env python3
"""
Local test script — tests Garmin auth and all tool functions directly.
No MCP server or HTTP needed.

Usage:
    pip install garminconnect
    python test_tools.py
"""

import json
import os
import sys
import getpass
import traceback
from datetime import date, timedelta

import garminconnect

# Windows consoles default to cp1252, which can't encode the emoji below.
# Force UTF-8 so the script runs regardless of the terminal codepage.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# ── Auth ──────────────────────────────────────────────────────────────────────

TOKEN_FILE = "garmin_tokens.json"

def get_client() -> garminconnect.Garmin:
    email    = os.environ.get("GARMIN_EMAIL") or input("Garmin email: ").strip()
    password = os.environ.get("GARMIN_PASSWORD") or getpass.getpass("Garmin password: ")

    def mfa_prompt():
        code = input("MFA code (leave blank if none): ").strip()
        return code or None

    g = garminconnect.Garmin(email=email, password=password, prompt_mfa=mfa_prompt)

    if os.path.exists(TOKEN_FILE):
        print(f"  Loading tokens from {TOKEN_FILE}...")
        try:
            with open(TOKEN_FILE) as f:
                token_str = f.read()
            g.login(tokenstore=token_str)
            print("  Token login OK")
            return g
        except Exception as e:
            print(f"  Token load failed ({e}), falling back to email/password")

    g.login()
    with open(TOKEN_FILE, "w") as f:
        f.write(g.client.dumps())
    print(f"  Tokens saved to {TOKEN_FILE}")
    return g

# ── Helpers ───────────────────────────────────────────────────────────────────

PASS = "✅"
FAIL = "❌"
SKIP = "⚠️ "

results = []

def run(label, fn, *args, **kwargs):
    print(f"  Testing: {label} ... ", end="", flush=True)
    try:
        data = fn(*args, **kwargs)
        if data is None:
            print(f"{SKIP} None returned")
            results.append((SKIP, label, "None"))
        elif isinstance(data, (dict, list)) and len(data) == 0:
            print(f"{SKIP} Empty response")
            results.append((SKIP, label, "empty"))
        else:
            # Show a small preview
            preview = json.dumps(data, default=str)[:120].replace("\n", " ")
            print(f"{PASS}  {preview}…")
            results.append((PASS, label, None))
    except Exception as e:
        print(f"{FAIL}  {e}")
        results.append((FAIL, label, str(e)))

def section(title):
    print(f"\n{'─'*60}")
    print(f"  {title}")
    print(f"{'─'*60}")

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print("\n🏃 Garmin MCP — Tool Test\n")

    section("1 / Auth")
    print("  Authenticating with Garmin Connect...")
    try:
        g = get_client()
        print(f"  Logged in OK")
    except Exception as e:
        print(f"{FAIL} Auth failed: {e}")
        traceback.print_exc()
        sys.exit(1)

    today      = date.today().isoformat()
    yesterday  = (date.today() - timedelta(days=1)).isoformat()
    week_ago   = (date.today() - timedelta(days=7)).isoformat()
    month_ago  = (date.today() - timedelta(days=30)).isoformat()

    section("2 / Profile")
    run("get_user_profile",    g.get_user_profile)
    run("get_devices",         g.get_devices)

    section("3 / Daily stats")
    run("get_user_summary",    g.get_user_summary,   today)
    run("get_stats",           g.get_stats,          today)
    run("get_steps_data",      g.get_steps_data,     today)
    run("get_daily_steps",     g.get_daily_steps,    week_ago, today)
    run("get_floors",          g.get_floors,         today)

    section("4 / Heart rate")
    run("get_heart_rates",     g.get_heart_rates,    today)

    section("5 / Sleep")
    run("get_sleep_data",      g.get_sleep_data,     today)

    section("6 / HRV")
    run("get_hrv_data",        g.get_hrv_data,       today)

    section("7 / Body battery")
    run("get_body_battery",    g.get_body_battery,   week_ago, today)

    section("8 / Stress")
    run("get_stress_data",     g.get_stress_data,    today)

    section("9 / SpO2 & Respiration")
    run("get_spo2_data",       g.get_spo2_data,      today)
    run("get_respiration_data",g.get_respiration_data, today)

    section("10 / Body composition")
    run("get_body_composition (today)",   g.get_body_composition, today)
    run("get_body_composition (30d)",     g.get_body_composition, month_ago, today)
    run("get_weigh_ins",                  g.get_weigh_ins,        week_ago, today)

    section("11 / Activities")
    run("get_activities (last 14d)", g.get_activities_by_date, week_ago, today)

    # Grab first activity ID for detail test
    try:
        acts = g.get_activities_by_date(week_ago, today)
        if acts:
            act_id = acts[0]["activityId"]
            run(f"get_activity_details ({act_id})", g.get_activity_details, act_id)
        else:
            print(f"  {SKIP} No recent activities found for detail test")
    except Exception as e:
        print(f"  {FAIL} Could not fetch activity detail: {e}")

    run("get_activities (recent 1)", g.get_activities, 0, 1)

    section("12 / Training")
    run("get_training_readiness",  g.get_training_readiness, today)
    run("get_training_status",     g.get_training_status,    today)
    run("get_fitnessage",          g.get_fitnessage_data,    today)

    section("13 / Performance")
    run("get_personal_record",  g.get_personal_record)
    try:
        profile_id = g.get_user_profile()["id"]
        run("get_gear",             g.get_gear,            profile_id)
    except Exception as e:
        print(f"  {SKIP} Could not get profile id for gear: {e}")

    run("get_race_predictions",    g.get_race_predictions)
    run("get_lactate_threshold",   g.get_lactate_threshold)
    run("get_weekly_intensity_minutes", g.get_weekly_intensity_minutes,
        (date.today() - timedelta(weeks=4)).isoformat(), today)

    section("14 / Goals, badges, workouts")
    run("get_goals (active)",  g.get_goals, "active")
    run("get_earned_badges",   g.get_earned_badges)
    run("get_workouts",        g.get_workouts, 0, 5)

    # ── Summary ───────────────────────────────────────────────────────────────
    passed = sum(1 for r in results if r[0] == PASS)
    skipped = sum(1 for r in results if r[0] == SKIP)
    failed = sum(1 for r in results if r[0] == FAIL)
    total = len(results)

    print(f"\n{'═'*60}")
    print(f"  Results: {passed}/{total} passed  |  {skipped} empty/None  |  {failed} failed")
    print(f"{'═'*60}")

    if failed:
        print("\nFailed calls:")
        for status, label, err in results:
            if status == FAIL:
                print(f"  {FAIL} {label}: {err}")

    if skipped:
        print("\nEmpty/None (data may not exist for today):")
        for status, label, _ in results:
            if status == SKIP:
                print(f"  {SKIP} {label}")

    print()

if __name__ == "__main__":
    main()
