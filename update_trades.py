"""
update_trades.py -- fill in the trade log's results without the bot running.

Does exactly what the bot does every 5 minutes (targets / stoploss / 15:20
exit / 30-minute price), using today's Kite login from token.json. Safe to run
any time after the market closes -- daily_report.py runs it at 5 PM for this
folder AND for the Sensex folder, so an early-closed bot loses nothing.

    python update_trades.py

Needs today's Kite login (start the bot once in the morning). It never asks
for a login itself, so it is safe from Task Scheduler.
"""

import json
import os
import sys
from datetime import date
from pathlib import Path

FOLDER = Path(__file__).parent
os.chdir(FOLDER)                       # so volume_watcher finds this folder's config
sys.path.insert(0, str(FOLDER))

try:
    from dotenv import load_dotenv
    load_dotenv(FOLDER / ".env")
except ImportError:
    pass


def kite_from_todays_token():
    """Kite client from today's cached login, or None (never prompts)."""
    try:
        from kiteconnect import KiteConnect
        tok = json.loads((FOLDER / "token.json").read_text())
        flat = json.dumps(tok)
        if date.today().isoformat() not in flat and date.today().strftime("%d-%m-%Y") not in flat:
            return None
        access = next((v for k, v in tok.items() if "access" in k.lower()), None)
        api_key = os.getenv("KITE_API_KEY")
        if not (access and api_key):
            return None
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access)
        kite.profile()
        return kite
    except Exception:
        return None


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    kite = kite_from_todays_token()
    if not kite:
        print(f"[{FOLDER.name}] No Kite login from today -- trade results not updated "
              f"(start the bot once a day so its token is saved).")
        return 1

    import volume_watcher as vw
    vw.get_chain(kite)                 # loads every live contract's instrument token
    before = {(r["date"], r["time"]): dict(r) for r in vw._read_log()}
    vw.update_outcomes(kite, force=True)
    after = vw._read_log()
    open_left = sum(1 for r in after if r.get("result") == "OPEN")
    changed = [r for r in after if before.get((r["date"], r["time"])) != r]
    results = sum(1 for r in changed
                  if before.get((r["date"], r["time"]), {}).get("result") != r.get("result"))
    print(f"[{FOLDER.name}] Trade log updated: {len(changed)} row(s) filled in or changed "
          f"({results} result(s) changed), {open_left} still open.")
    for r in after[-3:]:
        if r.get("activated"):
            print(f"   {r['date']} {r['time']} {r['tradingsymbol']}: activated {r['activated']}, "
                  f"peak {r.get('peak_price')} ({r.get('peak_pts')} pts) at {r.get('peak_time')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
