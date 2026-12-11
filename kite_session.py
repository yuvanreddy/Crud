"""
kite_session.py
----------------
Handles the Kite Connect daily login. Zerodha access tokens expire every
day at ~6 AM, so this needs to run once each trading morning before the
watcher starts.

Two modes:
  1. MANUAL  (default, most reliable): prints a login URL, you log in in
     your browser, paste back the `request_token` from the redirect URL.
  2. AUTO (optional): if KITE_USER_ID / KITE_PASSWORD / KITE_TOTP_SECRET
     are set in .env, attempts a scripted login using Kite's public login
     endpoints + pyotp for the 2FA code. This mirrors patterns used by the
     retail algo-trading community, but Zerodha can change these endpoints
     without notice -- if it breaks, fall back to manual mode.

Either way, the resulting access_token is cached to token.json so the
rest of the bot (and re-runs on the same day) don't need to log in again.
"""

import json
import os
import time
from datetime import datetime, date
from pathlib import Path

import pyotp
import requests
from dotenv import load_dotenv
from kiteconnect import KiteConnect

load_dotenv()

API_KEY = os.getenv("KITE_API_KEY")
API_SECRET = os.getenv("KITE_API_SECRET")
USER_ID = os.getenv("KITE_USER_ID")
PASSWORD = os.getenv("KITE_PASSWORD")
TOTP_SECRET = os.getenv("KITE_TOTP_SECRET")

TOKEN_FILE = Path(__file__).parent / "token.json"


def _load_cached_token():
    """Return a cached access_token if it was generated today, else None."""
    if not TOKEN_FILE.exists():
        return None
    try:
        data = json.loads(TOKEN_FILE.read_text())
        if data.get("date") == date.today().isoformat():
            return data.get("access_token")
    except (json.JSONDecodeError, KeyError):
        pass
    return None


def _cache_token(access_token: str):
    TOKEN_FILE.write_text(json.dumps({
        "date": date.today().isoformat(),
        "access_token": access_token,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }, indent=2))


def _manual_login(kite: KiteConnect) -> str:
    print("\n--- Manual Kite Login ---")
    print("1. Open this URL in your browser and log in:")
    print(f"   {kite.login_url()}")
    print("2. After login you'll be redirected to a URL like:")
    print("   https://yourredirect/?request_token=XXXXX&action=login&status=success")
    print("3. Copy the value of request_token from that URL.\n")
    request_token = input("Paste request_token here: ").strip()
    session = kite.generate_session(request_token, api_secret=API_SECRET)
    return session["access_token"]


def _auto_login(kite: KiteConnect) -> str:
    """
    Semi-automated login using Zerodha's public login endpoints + TOTP.
    Requires KITE_USER_ID, KITE_PASSWORD, KITE_TOTP_SECRET in .env.
    """
    print("Attempting automated login (user + TOTP)...")
    session = requests.Session()

    # Step 1: submit user_id + password
    r = session.post("https://kite.zerodha.com/api/login", data={
        "user_id": USER_ID,
        "password": PASSWORD,
    })
    r.raise_for_status()
    login_data = r.json()["data"]

    # Step 2: submit TOTP (generated fresh from the secret)
    totp_code = pyotp.TOTP(TOTP_SECRET).now()
    r2 = session.post("https://kite.zerodha.com/api/twofa", data={
        "user_id": USER_ID,
        "request_id": login_data["request_id"],
        "twofa_value": totp_code,
        "twofa_type": "totp",
    })
    r2.raise_for_status()

    # Step 3: hit the Connect login URL; Zerodha redirects with request_token
    r3 = session.get(kite.login_url(), allow_redirects=False)
    redirect_url = r3.headers.get("Location", "")
    # Follow redirects until we see request_token in the query string
    while "request_token" not in redirect_url and r3.status_code in (301, 302):
        r3 = session.get(redirect_url, allow_redirects=False)
        redirect_url = r3.headers.get("Location", redirect_url)

    if "request_token=" not in redirect_url:
        raise RuntimeError(
            "Auto login did not yield a request_token. "
            "Zerodha may have changed their login flow -- use manual login instead."
        )

    request_token = redirect_url.split("request_token=")[1].split("&")[0]
    session_data = kite.generate_session(request_token, api_secret=API_SECRET)
    return session_data["access_token"]


def get_kite_client() -> KiteConnect:
    """
    Main entry point. Returns an authenticated KiteConnect instance,
    reusing today's cached token if available.
    """
    if not API_KEY or not API_SECRET:
        raise RuntimeError("KITE_API_KEY / KITE_API_SECRET missing from .env")

    kite = KiteConnect(api_key=API_KEY)

    cached = _load_cached_token()
    if cached:
        kite.set_access_token(cached)
        print(f"Reusing cached access token from today ({TOKEN_FILE}).")
        return kite

    if USER_ID and PASSWORD and TOTP_SECRET:
        try:
            access_token = _auto_login(kite)
        except Exception as e:
            print(f"Auto login failed ({e}); falling back to manual login.")
            access_token = _manual_login(kite)
    else:
        access_token = _manual_login(kite)

    kite.set_access_token(access_token)
    _cache_token(access_token)
    print("Login successful, token cached for today.")
    return kite


if __name__ == "__main__":
    # Run this file standalone each morning to generate/refresh the token
    # before starting watcher.py, e.g. via cron at 8:45 AM on trading days.
    get_kite_client()
