#!/usr/bin/env python3
"""
Run this ONCE locally to authenticate with Garmin and save the OAuth token.
Upload the resulting garmin_tokens.json to the Railway /data volume.

Usage:
    pip install garminconnect
    python auth_setup.py
"""

import getpass

import garminconnect

TOKEN_FILE = "garmin_tokens.json"

email    = input("Garmin email: ").strip()
password = getpass.getpass("Garmin password: ")

print("Authenticating...")


def mfa_prompt():
    return input("MFA code (leave blank if not applicable): ").strip() or None


g = garminconnect.Garmin(email=email, password=password, prompt_mfa=mfa_prompt)
g.login()

with open(TOKEN_FILE, "w") as f:
    f.write(g.client.dumps())

print(f"\nTokens saved to {TOKEN_FILE}")
print("\nNext steps:")
print("  1. In Railway: add env vars GARMIN_EMAIL and GARMIN_PASSWORD")
print("  2. Mount a volume at /data and upload garmin_tokens.json there")
