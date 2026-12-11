"""
volume_watcher.py
------------------
Volume + movement alert bot. Works for BOTH the Sensex and the NIFTY folder:
everything index-specific (exchange, spot symbol, instrument name, strike
step, expiry) is read from volume_config.py, so the same file can be copied
into either folder unchanged.

What it does, every RESCAN_SECONDS:
  1. Pulls live quotes (LTP, volume, today's open) for every CE/PE within
     SCAN_RANGE_PTS of spot, for the configured expiry.
  2. Ranks contracts by today's traded volume, keeps the top TOP_N_VOLUME.
  3. Only alerts BUY on genuine UPWARD premium momentum (>= MIN_MOVE_PCT
     since open, with real volume). If a top-volume contract has crashed,
     it checks the opposite side of the same strike instead.
  4. Tags the alert with an RSI(14) momentum verdict on the underlying index.
  5. Sends the alert by email and logs it to TRADE_LOG_FILE.
  6. Tracks how each alert went (3 targets / stoploss / end-of-day exit,
     best and worst price) and writes the result into the same log, so
     weekly_report.py can summarise win rate and P&L.

Separately, at SCHEDULED_CALL_TIMES (default 09:16 / 10:00 / 11:30) it emails
a decision briefing combining OI, volume, RSI, crude oil, news tone and time
decay -- a BUY CE, a BUY PE, or STAND ASIDE (see scheduled_calls.py).

Rulebook gating: active windows, per-symbol cooldown, ALERT TIME SLOTS
(at most one ENTER NOW alert per slot, default 09:16 / 09:29 / 09:59), and a
daily cap (MAX_TRADES_PER_DAY). Slots and cap both survive restarts via the log.

Liquidity filter: a candidate is skipped if its bid-ask spread is too wide or
the top-5 market depth on either side is too thin (MAX_SPREAD_PCT,
MIN_DEPTH_LOTS). Illiquid strikes never use up an alert slot.

Breakout check: spot vs today's opening range (first OR_MINUTES from 09:15)
and the previous day's high/low. A CE needs spot above them, a PE below.
Shown on every alert; set BREAKOUT_REQUIRED = True to block non-breakouts.

This bot only ALERTS. It never places orders.
"""

import csv
import time
from datetime import datetime, timedelta, date, time as dtime
from pathlib import Path

import volume_config as cfg
from kite_session import get_kite_client
from alerts import send_trade_alert, send_notice, send_call
from rsi_filter import RSIFilter
import scheduled_calls

# ---------------------------------------------------------------
# Config (with defaults so an older Sensex volume_config.py still works)
# ---------------------------------------------------------------
EXCHANGE = getattr(cfg, "EXCHANGE", "BFO")
INDEX_NAME = getattr(cfg, "INDEX_NAME", "SENSEX")
SPOT_SYMBOL = getattr(cfg, "SPOT_SYMBOL", "BSE:SENSEX")
# "AUTO_FUT" = no spot index (e.g. MCX crude): use the futures contract that the
# chosen options are written on, resolved each day.
_AUTO_FUT = SPOT_SYMBOL == "AUTO_FUT"
# Trading session. Equity defaults; MCX crude runs into the night.
SESSION_START = getattr(cfg, "SESSION_START", "09:15")
SESSION_END = getattr(cfg, "SESSION_END", "15:30")
# Units per lot for Rs-per-lot maths. None = use Kite's lot_size (correct for
# NSE/BSE). Set it if Kite reports MCX lots as 1.
QTY_PER_LOT = getattr(cfg, "QTY_PER_LOT", None)
STRIKE_STEP = cfg.STRIKE_STEP
SCAN_RANGE_PTS = cfg.SCAN_RANGE_PTS
TOP_N_VOLUME = cfg.TOP_N_VOLUME
MIN_MOVE_PCT = cfg.MIN_MOVE_PCT
MIN_VOLUME = cfg.MIN_VOLUME
RESCAN_SECONDS = cfg.RESCAN_SECONDS
STOPLOSS_PCT = cfg.STOPLOSS_PCT
MAX_TRADES_PER_DAY = cfg.MAX_TRADES_PER_DAY
EXPIRY = getattr(cfg, "EXPIRY", None)            # None = auto nearest expiry
ALERT_COOLDOWN_MINUTES = getattr(
    cfg, "ALERT_COOLDOWN_MINUTES", getattr(cfg, "ALERT_COOLDOWN_MIN", 10))
ALERT_ONLY_IN_ACTIVE_WINDOW = getattr(cfg, "ALERT_ONLY_IN_ACTIVE_WINDOW", True)
ALERT_PREFIX = getattr(cfg, "ALERT_PREFIX", f"[{INDEX_NAME}]")
STATUS_EMAILS = getattr(cfg, "STATUS_EMAILS", True)          # started / stopped / errors
ERROR_ALERT_AFTER = getattr(cfg, "ERROR_ALERT_AFTER", 5)     # consecutive failed scans
TRADE_LOG_FILE = Path(__file__).parent / getattr(
    cfg, "TRADE_LOG_FILE", f"{INDEX_NAME.lower()}_trade_log.csv")

MIN_PREMIUM = getattr(cfg, "MIN_PREMIUM", 10.0)   # ignore near-zero lottery options
ONE_ALERT_PER_SYMBOL = getattr(cfg, "ONE_ALERT_PER_SYMBOL", True)
SCHEDULED_CALLS = getattr(cfg, "SCHEDULED_CALLS", True)
SCHEDULED_CALL_TIMES = getattr(cfg, "SCHEDULED_CALL_TIMES", ["09:16", "10:00", "11:30"])
CALL_MIN_SCORE = getattr(cfg, "CALL_MIN_SCORE", 2)
CALL_TARGET_PCT = getattr(cfg, "CALL_TARGET_PCT", 30.0)
CALL_STRIKE_OFFSET = getattr(cfg, "CALL_STRIKE_OFFSET", 0)
CRUDE_UP_PCT = getattr(cfg, "CRUDE_UP_PCT", 1.5)
CRUDE_DOWN_PCT = getattr(cfg, "CRUDE_DOWN_PCT", -1.5)
RSI_ENABLED = getattr(cfg, "RSI_ENABLED", True)
RSI_INTERVAL = getattr(cfg, "RSI_INTERVAL", "5minute")
RSI_SUPPRESS_AGAINST = getattr(cfg, "RSI_SUPPRESS_AGAINST", False)

# One ENTER NOW alert per slot. A slot opens at its time and stays open until
# the next slot opens (the last one until ALERT_SLOT_END). An unused slot does
# NOT carry over. Set ALERT_SLOTS = [] in volume_config.py to switch this off.
ALERT_SLOTS = getattr(cfg, "ALERT_SLOTS", ["09:16", "09:29", "09:59"])
ALERT_SLOT_END = getattr(cfg, "ALERT_SLOT_END", "15:00")
# Confirmation mode (off by default -- the Nifty bot is unaffected):
# MIN_GAP_MINUTES       minimum minutes between ANY two alerts (replaces slots)
# RSI_SUPPRESS_STRETCHED  skip alerts whose RSI verdict is STRETCHED
MIN_GAP_MINUTES = getattr(cfg, "MIN_GAP_MINUTES", 0)
RSI_SUPPRESS_STRETCHED = getattr(cfg, "RSI_SUPPRESS_STRETCHED", False)

# Liquidity: skip strikes you couldn't enter/exit cleanly.
LIQUIDITY_FILTER = getattr(cfg, "LIQUIDITY_FILTER", True)
MAX_SPREAD_PCT = getattr(cfg, "MAX_SPREAD_PCT", 1.0)     # (ask-bid)/LTP, in %
MIN_DEPTH_LOTS = getattr(cfg, "MIN_DEPTH_LOTS", 10)      # top-5 bid AND ask qty, in lots

# Breakout: spot vs opening range and previous day high/low.
BREAKOUT_FILTER = getattr(cfg, "BREAKOUT_FILTER", True)
BREAKOUT_REQUIRED = getattr(cfg, "BREAKOUT_REQUIRED", False)  # True = suppress non-breakouts
OR_MINUTES = getattr(cfg, "OR_MINUTES", 15)                   # opening range 09:15 + N min
BREAKOUT_BUFFER_PTS = getattr(cfg, "BREAKOUT_BUFFER_PTS", 0)  # spot must clear level by this

# Outcome tracking: after an alert, follow the option with 1-minute candles
# and record, for EACH of the 3 targets, whether it or the stoploss came first
# (else exit at EXIT_TIME). The log gets Rs-per-lot for every outcome.
TRACK_OUTCOMES = getattr(cfg, "TRACK_OUTCOMES", True)
TARGETS_PCT = list(getattr(cfg, "TARGETS_PCT", [20, 40, 60]))   # T1, T2, T3 (% above entry)
TARGET_PCT = TARGETS_PCT[0]
# Fixed-POINT targets, played out alongside the % targets (P1, P2, P3).
# POINTS_SL = None uses the same stoploss as the % plans (-STOPLOSS_PCT);
# set a number (e.g. 15) for a fixed-points stoploss instead.
POINT_TARGETS = list(getattr(cfg, "POINT_TARGETS", [15, 25, 40]))
POINTS_SL = getattr(cfg, "POINTS_SL", None)
# Extra "tight stoploss" versions of P1/P2/P3, recorded alongside (alerts are not
# affected). [10, 15] = the same point targets with a 10-point and a 15-point SL.
TIGHT_SL_POINTS = list(getattr(cfg, "TIGHT_SL_POINTS", [10, 15]))
TIGHT_PLANS = [f"p{k}sl{sl}" for sl in TIGHT_SL_POINTS for k in (1, 2, 3)]
# Trailing-stop plans (recorded only -- alerts are not affected):
#   trail_pct: same -20% stoploss until the trade is +TRAIL_ACTIVATE_PCT; then the
#              stop moves to entry and trails TRAIL_PCT below the highest price.
#   trail_pts: same stoploss until +POINT_TARGETS[0] points; then the stop moves
#              to entry and trails TRAIL_PTS points below the highest price.
TRACK_TRAIL = getattr(cfg, "TRACK_TRAIL", True)
TRAIL_ACTIVATE_PCT = getattr(cfg, "TRAIL_ACTIVATE_PCT", 20)
TRAIL_PCT = getattr(cfg, "TRAIL_PCT", 25)
TRAIL_PTS = getattr(cfg, "TRAIL_PTS", POINT_TARGETS[0])
#   trail_wide: same -20% stoploss until +TRAIL_WIDE_ACTIVATE_PCT; then the stop
#              moves to entry and trails TRAIL_WIDE_PCT below the highest price
#              (room for the 25-40% swings expiry-week options make mid-trend).
TRAIL_WIDE_ACTIVATE_PCT = getattr(cfg, "TRAIL_WIDE_ACTIVATE_PCT", 50)
TRAIL_WIDE_PCT = getattr(cfg, "TRAIL_WIDE_PCT", 40)
TRAIL_PLANS = ["trail_pct", "trail_pts", "trail_wide"] if TRACK_TRAIL else []
EXIT_TIME = getattr(cfg, "EXIT_TIME", "15:20")                  # square-off time
OUTCOME_CHECK_MINUTES = getattr(cfg, "OUTCOME_CHECK_MINUTES", 5)
# Snapshot of the option price N minutes after each alert (one column pair per
# entry: price_30m, pct_30m). Filled even if target/stoploss already hit.
# Add more if useful, e.g. [15, 30, 60].
CHECKPOINT_MINUTES = getattr(cfg, "CHECKPOINT_MINUTES", [30])
# Scalping view: points vs entry N minutes after the alert, the best price
# reachable within the first N minutes, and the peak before the stoploss.
SCALP_MINUTES = list(getattr(cfg, "SCALP_MINUTES", [1, 3, 5, 10, 15]))
BEST_WITHIN_MINUTES = list(getattr(cfg, "BEST_WITHIN_MINUTES", [5, 15]))
ACTIVATION_PTS = getattr(cfg, "ACTIVATION_PTS", 10)   # "activated" = went this far in profit


def _to_time(v) -> dtime:
    """Accept either datetime.time or 'HH:MM' strings in ACTIVE_WINDOWS."""
    if isinstance(v, dtime):
        return v
    return datetime.strptime(v, "%H:%M").time()


ACTIVE_WINDOWS = [(_to_time(s), _to_time(e)) for s, e in cfg.ACTIVE_WINDOWS]
_SLOT_STARTS = sorted(_to_time(t) for t in ALERT_SLOTS)
_SLOT_END = _to_time(ALERT_SLOT_END)

# ---------------------------------------------------------------
# State
# ---------------------------------------------------------------
last_alert_time = {}   # tradingsymbol -> datetime
rsi_filter = None      # set in main()
_chain = {"date": None, "expiry": None, "rows": [], "lot_size": None}
_cap_notice_sent_on = None   # date the "daily cap reached" mail went out
_levels = {"date": None, "token": None, "pdh": None, "pdl": None,
           "orh": None, "orl": None, "or_done": False}


def notice(subject, message, level="info"):
    if STATUS_EMAILS:
        send_notice(f"{ALERT_PREFIX} {subject}", message, level)


def in_active_window(now=None) -> bool:
    t = (now or datetime.now()).time()
    return any(start <= t <= end for start, end in ACTIVE_WINDOWS)


def current_slot(t=None):
    """Index of the alert slot open at time t (default now), or None."""
    t = t or datetime.now().time()
    for i, start in enumerate(_SLOT_STARTS):
        end = _SLOT_STARTS[i + 1] if i + 1 < len(_SLOT_STARTS) else _SLOT_END
        if start <= t < end:
            return i
    return None


def slot_label(i) -> str:
    end = _SLOT_STARTS[i + 1] if i + 1 < len(_SLOT_STARTS) else _SLOT_END
    return f"Slot {i + 1} ({_SLOT_STARTS[i]:%H:%M}-{end:%H:%M})"


def slots_used_today() -> set:
    """Slots that already have an alert in today's trade log."""
    if not TRADE_LOG_FILE.exists():
        return set()
    today = date.today().isoformat()
    used = set()
    with TRADE_LOG_FILE.open(newline="") as f:
        for row in csv.DictReader(f):
            if row.get("date") != today or not row.get("time"):
                continue
            s = current_slot(datetime.strptime(row["time"], "%H:%M:%S").time())
            if s is not None:
                used.add(s)
    return used


def cooldown_ok(tradingsymbol: str) -> bool:
    last = last_alert_time.get(tradingsymbol)
    return last is None or datetime.now() - last >= timedelta(minutes=ALERT_COOLDOWN_MINUTES)


def round_to_step(value: float, step: int) -> int:
    return int(round(value / step) * step)


def _t(hhmm):
    return datetime.strptime(hhmm, "%H:%M").time()


def get_spot_price(kite) -> float:
    return kite.quote([SPOT_SYMBOL])[SPOT_SYMBOL]["last_price"]


# ---------------------------------------------------------------
# Option chain (downloaded once per day, expiry auto-resolved)
# ---------------------------------------------------------------
def get_chain(kite):
    today = date.today()
    if _chain["date"] == today:
        return _chain["rows"]

    options = [
        i for i in kite.instruments(EXCHANGE)
        if i.get("name") == INDEX_NAME and i.get("instrument_type") in ("CE", "PE")
    ]
    live_expiries = sorted({i["expiry"] for i in options if i["expiry"] >= today})
    if not live_expiries:
        raise RuntimeError(f"No live {INDEX_NAME} option expiries on {EXCHANGE}")

    if EXPIRY:
        expiry = datetime.strptime(EXPIRY, "%Y-%m-%d").date()
        if expiry < today:
            print(f"[warn] Pinned EXPIRY {EXPIRY} has passed -- using nearest "
                  f"live expiry {live_expiries[0]} instead. Set EXPIRY = None.")
            expiry = live_expiries[0]
    else:
        expiry = live_expiries[0]

    rows = [i for i in options if i["expiry"] == expiry]
    if _AUTO_FUT:
        global SPOT_SYMBOL
        futs = [i for i in kite.instruments(EXCHANGE)
                if i.get("name") == INDEX_NAME and i.get("instrument_type") == "FUT"
                and i.get("expiry") and i["expiry"] >= expiry]
        if not futs:
            raise RuntimeError(f"No {INDEX_NAME} futures found on {EXCHANGE} for spot")
        fut = min(futs, key=lambda i: i["expiry"])
        SPOT_SYMBOL = f"{EXCHANGE}:{fut['tradingsymbol']}"
        _levels["token"] = None
        print(f"Underlying for {INDEX_NAME}: {SPOT_SYMBOL} (futures, expiry {fut['expiry']})")
    _chain.update(date=today, expiry=expiry, rows=rows,
                  lot_size=(QTY_PER_LOT or (rows[0].get("lot_size") if rows else None)),
                  # depth/volume are quoted in Kite's own lot units (1 on MCX)
                  depth_lot=(rows[0].get("lot_size") if rows else None),
                  tokens={i["tradingsymbol"]: i["instrument_token"] for i in options})
    print(f"Loaded {len(rows)} {INDEX_NAME} contracts, expiry {expiry}, "
          f"lot size {_chain['lot_size']}.")
    return rows


def scan_volume_and_movement(kite, spot: float):
    center = round_to_step(spot, STRIKE_STEP)
    strikes = set(range(center - SCAN_RANGE_PTS,
                        center + SCAN_RANGE_PTS + STRIKE_STEP, STRIKE_STEP))

    key_to_meta = {}
    for inst in get_chain(kite):
        strike = int(inst["strike"])
        if strike in strikes:
            key_to_meta[f"{EXCHANGE}:{inst['tradingsymbol']}"] = (
                inst["tradingsymbol"], strike, inst["instrument_type"])

    keys = list(key_to_meta)
    results = []
    for i in range(0, len(keys), 200):
        for qkey, data in kite.quote(keys[i:i + 200]).items():
            ts, strike, opt_type = key_to_meta[qkey]
            ltp = data.get("last_price", 0)
            open_price = data.get("ohlc", {}).get("open", 0)
            depth = data.get("depth") or {}
            buys = [d for d in depth.get("buy") or [] if d.get("price")]
            sells = [d for d in depth.get("sell") or [] if d.get("price")]
            results.append({
                "tradingsymbol": ts,
                "strike": strike,
                "option_type": opt_type,
                "ltp": ltp,
                "volume": data.get("volume", 0),
                "oi": data.get("oi", 0),
                "open": open_price,
                "pct_change": ((ltp - open_price) / open_price * 100) if open_price else None,
                "bid": buys[0]["price"] if buys else 0,
                "ask": sells[0]["price"] if sells else 0,
                "bid_qty": sum(d.get("quantity", 0) for d in buys),
                "ask_qty": sum(d.get("quantity", 0) for d in sells),
            })
    return results


# ---------------------------------------------------------------
# Trade log (CSV, opens in Excel). Also the source for the daily cap,
# slots and outcomes, so restarting the bot never resets them.
# ---------------------------------------------------------------
LOG_FIELDS = [
    # written when the alert fires
    "date", "time", "index", "tradingsymbol", "expiry", "strike", "type",
    "entry", "lot_size", "lot_cost_rs",
    "stoploss", "sl_rs_per_lot",
    "t1", "t1_rs_per_lot", "t2", "t2_rs_per_lot", "t3", "t3_rs_per_lot",
    "p_stoploss", "p1", "p1_rs_per_lot", "p2", "p2_rs_per_lot", "p3", "p3_rs_per_lot",
    "volume", "move_pct", "spot", "rsi_verdict", "breakout", "slot", "spread_pct",
    # filled in by the outcome tracker
    "result", "sl_hit_time",
    "t1_result", "t1_pnl_rs", "t2_result", "t2_pnl_rs", "t3_result", "t3_pnl_rs",
    "p1_result", "p1_pnl_rs", "p2_result", "p2_pnl_rs", "p3_result", "p3_pnl_rs",
] + [col for n in TIGHT_PLANS for col in (f"{n}_result", f"{n}_pnl_rs")] + [
    "max_price", "max_gain_pct", "min_price", "max_drawdown_pct",
] + [col for m in CHECKPOINT_MINUTES for col in (f"price_{m}m", f"pct_{m}m")] + [
    # scalping columns (points vs entry)
    "activated", "peak_price", "peak_time", "peak_pts", "mins_to_peak",
] + [f"pts_{m}m" for m in SCALP_MINUTES] + [f"best_pts_{m}m" for m in BEST_WITHIN_MINUTES] + [
    col for n in TRAIL_PLANS for col in (f"{n}_result", f"{n}_pnl_rs", f"{n}_exit")]
# result = best target reached before stoploss (T3/T2/T1), else STOPLOSS / EOD EXIT
FINAL_RESULTS = {"T1", "T2", "T3", "STOPLOSS", "EOD EXIT", "NO DATA"}
_pending_rows = []   # rows that couldn't be written (log open in Excel)


def _norm_row(r):
    """If the CSV was opened and SAVED in Excel, dates become 11/6/2026 and times
    9:16:28. Turn them back into 2026-11-06 / 09:16:28 so everything else works;
    the file is written back in the clean format on the next update."""
    d = (r.get("date") or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%y"):
        try:
            r["date"] = datetime.strptime(d, fmt).date().isoformat()
            break
        except ValueError:
            continue
    t = (r.get("time") or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            r["time"] = datetime.strptime(t, fmt).strftime("%H:%M:%S")
            break
        except ValueError:
            continue
    return r


def _read_disk() -> list:
    if not TRADE_LOG_FILE.exists():
        return []
    with TRADE_LOG_FILE.open(newline="", encoding="utf-8-sig") as f:
        return [_norm_row(r) for r in csv.DictReader(f)]


def _read_log() -> list:
    return _read_disk() + _pending_rows


def _write_log(rows) -> bool:
    """Rewrite the whole log with the current columns. Returns False (and
    keeps going) if the file is locked, e.g. open in Excel."""
    tmp = TRADE_LOG_FILE.with_suffix(".tmp")
    try:
        with tmp.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in LOG_FIELDS})
        tmp.replace(TRADE_LOG_FILE)
        return True
    except PermissionError:
        print(f"[warn] {TRADE_LOG_FILE.name} is open in another program (Excel?) -- "
              f"close it; the bot will retry the update.")
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def alerts_sent_today() -> int:
    today = date.today().isoformat()
    return sum(1 for row in _read_log() if row.get("date") == today)


def symbols_alerted_today() -> set:
    today = date.today().isoformat()
    return {row["tradingsymbol"] for row in _read_log() if row.get("date") == today}


def _fill_levels(row):
    """Stoploss / T1-T3 prices and Rs per lot, from entry. Also upgrades rows
    logged by older versions (which had a single 'target' column)."""
    entry = float(row["entry"])
    lot = int(float(row.get("lot_size") or 0))
    if not row.get("stoploss"):
        row["stoploss"] = round(entry * (1 - STOPLOSS_PCT / 100), 2)
    sl = float(row["stoploss"])
    row["lot_cost_rs"] = round(entry * lot) if lot else ""
    row["sl_rs_per_lot"] = round((sl - entry) * lot) if lot else ""
    for k, pct in enumerate(TARGETS_PCT[:3], 1):
        if not row.get(f"t{k}"):
            row[f"t{k}"] = round(entry * (1 + pct / 100), 2)
        row[f"t{k}_rs_per_lot"] = round((float(row[f"t{k}"]) - entry) * lot) if lot else ""
    if not row.get("p_stoploss"):
        row["p_stoploss"] = round(entry - POINTS_SL, 2) if POINTS_SL else sl
    for k, pts in enumerate(POINT_TARGETS[:3], 1):
        if not row.get(f"p{k}"):
            row[f"p{k}"] = round(entry + pts, 2)
        row[f"p{k}_rs_per_lot"] = round((float(row[f"p{k}"]) - entry) * lot) if lot else ""
    return row


def log_alert(c, entry, sl, verdict, spot, breakout="", slot=None):
    global _pending_rows
    now = datetime.now()
    spread = ""
    if c.get("bid") and c.get("ask") and c.get("ltp"):
        spread = round((c["ask"] - c["bid"]) / c["ltp"] * 100, 2)
    row = {
        "date": now.date().isoformat(), "time": now.strftime("%H:%M:%S"),
        "index": INDEX_NAME, "tradingsymbol": c["tradingsymbol"],
        "expiry": str(_chain["expiry"] or ""),
        "strike": c["strike"], "type": c["option_type"], "entry": entry,
        "stoploss": sl, "lot_size": _chain["lot_size"],
        "volume": c["volume"], "move_pct": round(c["pct_change"], 2),
        "spot": round(spot, 2), "rsi_verdict": verdict, "breakout": breakout,
        "slot": (slot + 1) if slot is not None else "", "spread_pct": spread,
        "result": "OPEN",
    }
    _fill_levels(row)
    on_disk = _read_disk()
    pending = _pending_rows + [row]
    if _write_log(on_disk + pending):
        _pending_rows = []
    else:
        _pending_rows = pending


# ---------------------------------------------------------------
# Outcome tracking -- how did each alert actually go?
# ---------------------------------------------------------------
_last_outcome_check = None


def _evaluate(row, candles, day_over):
    """Walk 1-minute candles after the alert. Every plan is a separate trade:
    T1..T3 (% targets, % stoploss) and P1..P3 (point targets, p_stoploss) --
    'exit at the target or the stoploss, whichever comes first, else at
    EXIT_TIME'. If one candle touches both, the stoploss is assumed (the order
    inside a minute is unknown -- conservative)."""
    entry = float(row["entry"])
    lot = int(float(row["lot_size"] or 0))
    sl = float(row["stoploss"])
    psl = float(row.get("p_stoploss") or sl)
    plans = [(f"t{k}", float(row[f"t{k}"]), sl) for k in (1, 2, 3)]
    plans += [(f"p{k}", float(row[f"p{k}"]), psl) for k in (1, 2, 3) if row.get(f"p{k}")]
    plans += [(f"p{k}sl{sl}", float(row[f"p{k}"]), entry - sl)
              for sl in TIGHT_SL_POINTS for k in (1, 2, 3) if row.get(f"p{k}")]
    alert_dt = datetime.strptime(f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M:%S")
    exit_dt = datetime.combine(alert_dt.date(), _to_time(EXIT_TIME))
    start = alert_dt.replace(second=0) + timedelta(minutes=1)   # first full minute after alert

    hi = lo = entry
    sl_time = None
    done = {name: None for name, _, _ in plans}     # name -> (kind, exit price, time)
    last_close = last_time = None
    for c in candles:
        t = c["date"].replace(tzinfo=None)
        if t < start or t >= exit_dt:
            continue
        last_close, last_time = c["close"], t
        hi, lo = max(hi, c["high"]), min(lo, c["low"])
        if sl_time is None and c["low"] <= sl:
            sl_time = t
        for name, tgt, stop in plans:
            if done[name] is None:
                if c["low"] <= stop:
                    done[name] = ("SL", stop, t)
                elif c["high"] >= tgt:
                    done[name] = ("HIT", tgt, t)

    if day_over and last_close is None:
        row["result"] = "NO DATA"
        return row
    if day_over:
        done = {n: d or ("EOD", last_close, last_time) for n, d in done.items()}

    for name, d in done.items():
        if d is None:
            row[f"{name}_result"], row[f"{name}_pnl_rs"] = "OPEN", ""
        else:
            kind, price, t = d
            row[f"{name}_result"] = f"{kind} {t:%H:%M}"
            row[f"{name}_pnl_rs"] = round((price - entry) * lot) if lot else ""
    row["sl_hit_time"] = sl_time.strftime("%H:%M") if sl_time else ""
    row.update(max_price=hi, max_gain_pct=round((hi - entry) / entry * 100, 1),
               min_price=lo, max_drawdown_pct=round((lo - entry) / entry * 100, 1))

    if all(done.values()):
        t_done = [done[f"t{k}"] for k in (1, 2, 3)]
        hits = [k for k, d in enumerate(t_done, 1) if d[0] == "HIT"]
        if hits:
            row["result"] = f"T{max(hits)}"
        elif any(d[0] == "SL" for d in t_done):
            row["result"] = "STOPLOSS"
        else:
            row["result"] = "EOD EXIT"
    else:
        row["result"] = "OPEN"
    return row


def _fill_scalp(row, candles, day_over):
    """Scalper's view of the trade, in POINTS vs entry:
      peak_*      highest price from the alert until the stoploss was hit (or the
                  exit time) -- the most a perfect exit could have taken
      activated   did it ever go ACTIVATION_PTS or more into profit before the SL?
      pts_Nm      where it was N minutes after the alert (that minute's close)
      best_pts_Nm best price reachable within the first N minutes"""
    entry = float(row["entry"])
    sl = float(row["stoploss"])
    alert_dt = datetime.strptime(f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M:%S")
    exit_dt = datetime.combine(alert_dt.date(), _to_time(EXIT_TIME))
    a_min = alert_dt.replace(second=0)
    # the alert's own minute counts from here on (its high may be after the alert)
    bars = [(c["date"].replace(tzinfo=None), c) for c in candles
            if a_min <= c["date"].replace(tzinfo=None) < exit_dt]
    if not bars:
        if day_over:
            row["activated"] = "no data"
        return row
    last_t = bars[-1][0]
    peak, peak_t, stopped = entry, None, False
    for t, c in bars:
        if c["high"] > peak:
            peak, peak_t = c["high"], t
        if t > a_min and c["low"] <= sl:     # stoploss ends the scalp
            stopped = True
            break
    if stopped or day_over:
        row["peak_price"] = round(peak, 2)
        row["peak_pts"] = round(peak - entry, 2)
        row["peak_time"] = peak_t.strftime("%H:%M") if peak_t else "never above entry"
        row["mins_to_peak"] = int((peak_t - a_min).total_seconds() // 60) if peak_t else ""
        row["activated"] = ("YES" if peak - entry >= ACTIVATION_PTS else
                            f"NO (best +{peak - entry:.1f} pts)")
    for m in SCALP_MINUTES:
        if not row.get(f"pts_{m}m"):
            when = a_min + timedelta(minutes=m)
            bar = next((c for t, c in bars if t == when), None)
            if bar is None and (last_t > when or day_over):
                prior = [c for t, c in bars if t < when]
                bar = prior[-1] if prior else None
            if bar is not None:
                row[f"pts_{m}m"] = round(bar["close"] - entry, 2)
    for m in BEST_WITHIN_MINUTES:
        if not row.get(f"best_pts_{m}m"):
            end = a_min + timedelta(minutes=m)
            if last_t >= end or day_over:
                window = [c["high"] for t, c in bars if t <= end]
                if window:
                    row[f"best_pts_{m}m"] = round(max(window) - entry, 2)
    if day_over:          # e.g. a late alert has no 15-minute point before the exit
        for col in [f"pts_{m}m" for m in SCALP_MINUTES] + [f"best_pts_{m}m" for m in BEST_WITHIN_MINUTES]:
            if not row.get(col):
                row[col] = "-"
    return row


def _scalp_due(row) -> bool:
    return not row.get("activated") or any(not row.get(f"pts_{m}m") for m in SCALP_MINUTES)


def _trail_due(row) -> bool:
    return any(not row.get(f"{n}_result") or row.get(f"{n}_result") == "OPEN"
               for n in TRAIL_PLANS)


def _fill_trail(row, candles, day_over):
    """Trailing-stop exits. Per 1-minute candle: first check the low against the
    stop as it stood BEFORE this candle (conservative), then raise the peak with
    the candle's high, move the stop, and exit at the new stop if the candle
    closed below it."""
    entry = float(row["entry"])
    lot = int(float(row.get("lot_size") or 0))
    alert_dt = datetime.strptime(f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M:%S")
    exit_dt = datetime.combine(alert_dt.date(), _to_time(EXIT_TIME))
    start = alert_dt.replace(second=0) + timedelta(minutes=1)
    bars = [(c["date"].replace(tzinfo=None), c) for c in candles
            if start <= c["date"].replace(tzinfo=None) < exit_dt]
    specs = {
        "trail_pct": (float(row["stoploss"]), entry * (1 + TRAIL_ACTIVATE_PCT / 100),
                      lambda peak: max(entry, peak * (1 - TRAIL_PCT / 100))),
        "trail_pts": (float(row.get("p_stoploss") or row["stoploss"]), entry + POINT_TARGETS[0],
                      lambda peak: max(entry, peak - TRAIL_PTS)),
        "trail_wide": (float(row["stoploss"]), entry * (1 + TRAIL_WIDE_ACTIVATE_PCT / 100),
                       lambda peak: max(entry, peak * (1 - TRAIL_WIDE_PCT / 100))),
    }
    for name in TRAIL_PLANS:
        if row.get(f"{name}_result") and row.get(f"{name}_result") != "OPEN":
            continue
        stop0, activate_at, trail = specs[name]
        stop, peak, active, done = stop0, entry, False, None
        for t, c in bars:
            if c["low"] <= stop:
                done = ("TRAIL" if active else "SL", stop, t)
                break
            peak = max(peak, c["high"])
            if not active and peak >= activate_at:
                active = True
            if active:
                stop = max(stop, trail(peak))
                if c["close"] <= stop:
                    done = ("TRAIL", stop, t)
                    break
        if done is None and day_over and bars:
            done = ("EOD", bars[-1][1]["close"], bars[-1][0])
        if done is None:
            if day_over and not bars:
                row[f"{name}_result"] = "no data"
            else:
                row[f"{name}_result"] = "OPEN"
            continue
        kind, price, t = done
        row[f"{name}_result"] = f"{kind} {t:%H:%M}"
        row[f"{name}_exit"] = round(price, 2)
        row[f"{name}_pnl_rs"] = round((price - entry) * lot) if lot else ""
    return row


def _tight_due(row) -> bool:
    return any(not row.get(f"{n}_result") or row.get(f"{n}_result") == "OPEN"
               for n in TIGHT_PLANS)


def _checkpoint_due(row) -> bool:
    """True if any 'price N minutes later' column is still empty."""
    return any(not row.get(f"price_{m}m") for m in CHECKPOINT_MINUTES)


def _fill_checkpoints(row, candles, day_over):
    """price_Nm = close of the 1-minute candle N minutes after the alert."""
    entry = float(row["entry"])
    alert_dt = datetime.strptime(f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M:%S")
    market_end = datetime.combine(alert_dt.date(), _t(SESSION_END))
    for m in CHECKPOINT_MINUTES:
        col = f"price_{m}m"
        if row.get(col):
            continue
        when = (alert_dt + timedelta(minutes=m)).replace(second=0)
        if when >= market_end:
            row[col], row[f"pct_{m}m"] = "after close", ""
            continue
        bar = next((c for c in candles if c["date"].replace(tzinfo=None) == when), None)
        if bar is None:   # no trade in that exact minute -> last candle before it
            earlier = [c for c in candles if c["date"].replace(tzinfo=None) < when]
            later = any(c["date"].replace(tzinfo=None) > when for c in candles)
            bar = earlier[-1] if earlier and (later or day_over) else None
        if bar is not None:
            row[col] = round(bar["close"], 2)
            row[f"pct_{m}m"] = round((bar["close"] - entry) / entry * 100, 1)
            print(f"[{datetime.now():%H:%M:%S}] {row['tradingsymbol']} {m} min after "
                  f"alert: {row[col]} ({row[f'pct_{m}m']:+}% vs entry {entry})")
        elif day_over:
            row[col], row[f"pct_{m}m"] = "no data", ""
    return row


def update_outcomes(kite, force=False):
    """Fill in results for every alert that isn't finished yet."""
    global _last_outcome_check, _pending_rows
    if not TRACK_OUTCOMES:
        return
    now = datetime.now()
    if (not force and _last_outcome_check
            and now - _last_outcome_check < timedelta(minutes=OUTCOME_CHECK_MINUTES)):
        return
    _last_outcome_check = now

    rows = _read_log()
    open_rows = [r for r in rows if r.get("result") != "NO DATA"
                 and (r.get("result") not in FINAL_RESULTS or not r.get("t1_result")
                      or not r.get("p1_result") or _tight_due(r) or _trail_due(r)
                      or _checkpoint_due(r)
                      or _scalp_due(r))]
    if not open_rows:
        return
    tokens = _chain.get("tokens") or {}
    changed = False
    for r in open_rows:
        try:
            _fill_levels(r)              # also upgrades rows from older versions
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
            day_over = d < now.date() or now.time() >= _to_time(EXIT_TIME)
            token = tokens.get(r["tradingsymbol"])
            if token is None:            # contract expired / not in today's dump
                if day_over:
                    if r.get("result") not in FINAL_RESULTS or not r.get("t1_result"):
                        r["result"] = "NO DATA"
                    for n in TRAIL_PLANS:        # expired before trailing tracking began
                        if not r.get(f"{n}_result"):
                            r[f"{n}_result"] = "no data"
                    for n in TIGHT_PLANS:        # expired before tight-SL tracking began
                        if not r.get(f"{n}_result"):
                            r[f"{n}_result"] = "no data"
                    for k in (1, 2, 3):          # expired before points tracking began
                        if not r.get(f"p{k}_result"):
                            r[f"p{k}_result"] = "no data"
                    for m in CHECKPOINT_MINUTES:
                        if not r.get(f"price_{m}m"):
                            r[f"price_{m}m"] = "no data"
                    if not r.get("activated"):
                        r["activated"] = "no data"
                    for m in SCALP_MINUTES:
                        if not r.get(f"pts_{m}m"):
                            r[f"pts_{m}m"] = "-"
                    changed = True
                continue
            candles = kite.historical_data(
                token, datetime.combine(d, _t(SESSION_START)),
                min(now, datetime.combine(d, _t(SESSION_END))), "minute")
            before = dict(r)
            if (r.get("result") not in FINAL_RESULTS or not r.get("t1_result")
                    or not r.get("p1_result") or _tight_due(r)):
                _evaluate(r, candles, day_over)
            _fill_checkpoints(r, candles, day_over)
            _fill_scalp(r, candles, day_over)
            if TRAIL_PLANS:
                _fill_trail(r, candles, day_over)
            if r != before:
                changed = True
                if r["result"] in FINAL_RESULTS and before.get("result") not in FINAL_RESULTS:
                    print(f"[{now:%H:%M:%S}] Outcome {r['tradingsymbol']}: {r['result']} | "
                          + " | ".join(f"T{k} {r.get(f't{k}_result')} Rs {r.get(f't{k}_pnl_rs')}"
                                       for k in (1, 2, 3))
                          + " | " + " | ".join(f"P{k} {r.get(f'p{k}_result')} Rs {r.get(f'p{k}_pnl_rs')}"
                                               for k in (1, 2, 3)))
            time.sleep(0.4)              # stay under Kite's historical rate limit
        except Exception as e:
            print(f"[warn] outcome check failed for {r.get('tradingsymbol')}: {e}")
    if changed and _write_log(rows):
        _pending_rows = []


# ---------------------------------------------------------------
# Liquidity (bid-ask spread + top-5 market depth)
# ---------------------------------------------------------------
def liquidity_check(c):
    """Return (ok, one-line summary) for a contract."""
    lot = _chain.get("depth_lot") or _chain["lot_size"] or 1
    bid, ask, ltp = c.get("bid", 0), c.get("ask", 0), c["ltp"] or 0
    if bid <= 0 or ask <= 0 or ltp <= 0:
        return False, "no two-sided quote (bid or ask missing)"
    spread = ask - bid
    spread_pct = spread / ltp * 100
    min_qty = MIN_DEPTH_LOTS * lot
    summary = (f"Bid {bid} / Ask {ask} | spread {spread:.2f} ({spread_pct:.2f}%) | "
               f"depth bid {c['bid_qty']:,} / ask {c['ask_qty']:,} qty "
               f"({c['bid_qty'] // lot} / {c['ask_qty'] // lot} lots)")
    problems = []
    if spread_pct > MAX_SPREAD_PCT:
        problems.append(f"spread {spread_pct:.2f}% > {MAX_SPREAD_PCT}%")
    if c["bid_qty"] < min_qty or c["ask_qty"] < min_qty:
        problems.append(f"depth under {MIN_DEPTH_LOTS} lots")
    if problems:
        return False, summary + " -- " + ", ".join(problems)
    return True, summary


# ---------------------------------------------------------------
# Breakout (spot vs opening range and previous day high/low)
# ---------------------------------------------------------------
def get_levels(kite):
    today = date.today()
    if _levels["date"] != today:
        _levels.update(date=today, pdh=None, pdl=None, orh=None, orl=None, or_done=False)
    if _levels["token"] is None:
        _levels["token"] = kite.quote([SPOT_SYMBOL])[SPOT_SYMBOL]["instrument_token"]
    token = _levels["token"]

    if _levels["pdh"] is None:
        day_start = datetime.combine(today, dtime(0, 0))
        days = kite.historical_data(token, day_start - timedelta(days=10),
                                    day_start - timedelta(seconds=1), "day")
        if days:
            _levels.update(pdh=days[-1]["high"], pdl=days[-1]["low"])

    if not _levels["or_done"]:
        start = datetime.combine(today, _t(SESSION_START))
        or_end = start + timedelta(minutes=OR_MINUTES)
        now = datetime.now()
        if now > start:
            done = now >= or_end
            bars = kite.historical_data(token, start,
                                        (or_end - timedelta(seconds=1)) if done else now,
                                        "minute")
            if bars:
                _levels.update(orh=max(b["high"] for b in bars),
                               orl=min(b["low"] for b in bars),
                               or_done=done)
    return _levels


def breakout_check(kite, spot, opt_type):
    """Return (status, text block). status: CONFIRMED / OR BREAKOUT /
    NO BREAKOUT / FORMING / UNKNOWN."""
    try:
        lv = get_levels(kite)
    except Exception as e:
        return "UNKNOWN", f"Breakout check failed: {type(e).__name__}: {e}"

    buf = BREAKOUT_BUFFER_PTS
    up = opt_type == "CE"
    or_end = (datetime.combine(date.today(), _t(SESSION_START))
              + timedelta(minutes=OR_MINUTES)).strftime("%H:%M")
    lines = []
    if lv["orh"] is not None:
        lines.append(f"Opening range {SESSION_START}-{or_end}: H {lv['orh']:.2f} / L {lv['orl']:.2f}"
                     + ("" if lv["or_done"] else " (still forming)"))
    if lv["pdh"] is not None:
        lines.append(f"Previous day: H {lv['pdh']:.2f} / L {lv['pdl']:.2f}")

    def beyond(level):
        return level is not None and (spot > level + buf if up else spot < level - buf)

    or_level = lv["orh"] if up else lv["orl"]
    pd_level = lv["pdh"] if up else lv["pdl"]
    if not lv["or_done"]:
        status = "FORMING"
    elif beyond(or_level) and (pd_level is None or beyond(pd_level)):
        status = "CONFIRMED"
    elif beyond(or_level):
        status = "OR BREAKOUT"
    else:
        status = "NO BREAKOUT"

    side = "above range high" if up else "below range low"
    meaning = {
        "CONFIRMED": f"spot {side} AND beyond previous day {'high' if up else 'low'}",
        "OR BREAKOUT": f"spot {side}, but not yet past previous day {'high' if up else 'low'}",
        "NO BREAKOUT": f"spot still inside the opening range for a {opt_type}",
        "FORMING": "opening range not complete yet",
    }[status]
    lines.append(f"Spot {spot:.2f} -> {status} ({meaning})")
    return status, "\n".join(lines)


# ---------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------
def find_candidates(contracts, top_volume):
    """All qualifying CE/PE buys, strongest volume first (no duplicates)."""
    by_strike = {}
    for c in contracts:
        by_strike.setdefault(c["strike"], {})[c["option_type"]] = c

    found, seen = [], set()

    def add(c, note):
        if c["tradingsymbol"] not in seen and c["ltp"] >= MIN_PREMIUM:
            seen.add(c["tradingsymbol"])
            found.append((c, note))

    for c in top_volume:
        if c["pct_change"] is None:
            continue
        if c["pct_change"] >= MIN_MOVE_PCT:
            add(c, f"{c['strike']}{c['option_type']} itself is up {c['pct_change']:+.1f}% on volume.")
        elif c["pct_change"] <= -MIN_MOVE_PCT:
            opp_type = "PE" if c["option_type"] == "CE" else "CE"
            opp = by_strike.get(c["strike"], {}).get(opp_type)
            if (opp and opp["volume"] >= MIN_VOLUME and opp["pct_change"] is not None
                    and opp["pct_change"] >= MIN_MOVE_PCT):
                add(opp, (f"{c['strike']}{c['option_type']} crashed {c['pct_change']:+.1f}% "
                          f"(volume-ranked pick), but the real momentum is on the other "
                          f"side: {opp['strike']}{opp['option_type']} is up "
                          f"{opp['pct_change']:+.1f}%."))
    return found


def pick_candidate(contracts, top_volume):
    """First qualifying contract not in cooldown and not already alerted today."""
    done_today = symbols_alerted_today() if ONE_ALERT_PER_SYMBOL else set()
    skipped = []
    for c, note in find_candidates(contracts, top_volume):
        if c["tradingsymbol"] in done_today or not cooldown_ok(c["tradingsymbol"]):
            continue
        if LIQUIDITY_FILTER:
            ok, why = liquidity_check(c)
            if not ok:
                skipped.append(f"{c['strike']}{c['option_type']} ({why})")
                continue
        if skipped:
            _print_liquidity_skips(skipped)
        return c, note
    if skipped:
        _print_liquidity_skips(skipped)
    return None, ""


def _print_liquidity_skips(skipped):
    ts = datetime.now().strftime("%H:%M:%S")
    for s in skipped:
        print(f"[{ts}] illiquid, skipped: {s}")


def check_movers(kite):
    spot = get_spot_price(kite)
    contracts = scan_volume_and_movement(kite, spot)

    liquid = sorted((c for c in contracts if c["volume"] >= MIN_VOLUME),
                    key=lambda c: c["volume"], reverse=True)
    top_volume = liquid[:TOP_N_VOLUME]

    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {INDEX_NAME} spot: {spot:.2f} -- Top {len(top_volume)} by volume:")
    if not top_volume:
        best = max(contracts, key=lambda c: c["volume"], default=None)
        if best:
            print(f"  (none above MIN_VOLUME {MIN_VOLUME:,}; highest is "
                  f"{best['strike']}{best['option_type']} at {best['volume']:,} "
                  f"of {len(contracts)} contracts scanned)")
        if datetime.now().weekday() >= 5:
            print("  (market closed -- weekend)")
    for c in top_volume:
        pct = f"{c['pct_change']:+.1f}%" if c["pct_change"] is not None else "N/A"
        print(f"  {c['strike']}{c['option_type']}: LTP {c['ltp']:.2f}, "
              f"Vol {c['volume']:,}, Move {pct}")

    if SCHEDULED_CALLS:
        try:
            scheduled_calls.run_if_due(
                kite, spot, contracts, top_volume, _chain["expiry"], rsi_filter,
                {"enabled": True, "times": SCHEDULED_CALL_TIMES,
                 "min_score": CALL_MIN_SCORE, "strike_step": STRIKE_STEP,
                 "strike_offset": CALL_STRIKE_OFFSET, "min_premium": MIN_PREMIUM,
                 "stoploss_pct": STOPLOSS_PCT, "target_pct": CALL_TARGET_PCT,
                 "lot_size": _chain["lot_size"],
                 "crude_up_pct": CRUDE_UP_PCT, "crude_down_pct": CRUDE_DOWN_PCT},
                send=lambda c: send_call(ALERT_PREFIX, c))
        except Exception as e:
            print(f"[{ts}] scheduled call failed: {type(e).__name__}: {e}")

    candidate, note = pick_candidate(contracts, top_volume)
    if candidate is None:
        return
    label = f"{candidate['strike']}{candidate['option_type']}"

    window_ok = in_active_window()
    if ALERT_ONLY_IN_ACTIVE_WINDOW and not window_ok:
        print(f"[{ts}] {label} qualifies but outside active window -- suppressed.")
        last_alert_time[candidate["tradingsymbol"]] = datetime.now()
        return

    slot = None
    if _SLOT_STARTS:
        slot = current_slot()
        if slot is None:
            print(f"[{ts}] {label} qualifies but no alert slot is open -- suppressed.")
            return
        if slot in slots_used_today():
            print(f"[{ts}] {label} qualifies but {slot_label(slot)} already "
                  f"used -- suppressed.")
            return

    if MIN_GAP_MINUTES:
        today_rows = [r for r in _read_log() if r.get("date") == date.today().isoformat()]
        if today_rows:
            last = max(datetime.strptime(f"{r['date']} {r['time']}", "%Y-%m-%d %H:%M:%S")
                       for r in today_rows)
            wait = MIN_GAP_MINUTES - (datetime.now() - last).total_seconds() / 60
            if wait > 0:
                print(f"[{ts}] {label} qualifies but last alert was under "
                      f"{MIN_GAP_MINUTES} min ago ({wait:.0f} min to wait) -- suppressed.")
                return

    global _cap_notice_sent_on
    sent = alerts_sent_today()
    if sent >= MAX_TRADES_PER_DAY:
        print(f"[{ts}] {label} qualifies but daily cap reached "
              f"({sent}/{MAX_TRADES_PER_DAY}) -- suppressed.")
        last_alert_time[candidate["tradingsymbol"]] = datetime.now()
        if _cap_notice_sent_on != date.today():
            _cap_notice_sent_on = date.today()
            notice("Daily alert cap reached",
                   f"{sent} ENTER NOW alerts sent today (max {MAX_TRADES_PER_DAY}).\n"
                   f"{label} qualified at {ts} but was not sent.\n"
                   f"No more trade alerts today -- the bot keeps scanning and logging.",
                   "warn")
        return

    # RSI momentum on the underlying: a CE needs spot up, a PE needs spot down.
    rsi_block, rsi_tag, verdict, ctx = "", "", "", None
    if RSI_ENABLED and rsi_filter is not None:
        move = "up" if candidate["option_type"] == "CE" else "down"
        ctx = rsi_filter.context()
        verdict = rsi_filter.verdict(ctx, move)
        rsi_block = rsi_filter.format(ctx, move) + "\n---\n"
        rsi_tag = f" [RSI: {verdict.split(' - ')[0]}]"
        print(f"[{ts}] RSI check for {label}: {verdict}")
        if RSI_SUPPRESS_STRETCHED and verdict.startswith("STRETCHED"):
            print(f"[{ts}] {label} suppressed -- RSI STRETCHED (not confirmed).")
            last_alert_time[candidate["tradingsymbol"]] = datetime.now()
            return
        if RSI_SUPPRESS_AGAINST and verdict.startswith("AGAINST"):
            print(f"[{ts}] {label} suppressed -- against RSI momentum.")
            last_alert_time[candidate["tradingsymbol"]] = datetime.now()
            return

    bo_status, bo_block, bo_tag = "", "", ""
    if BREAKOUT_FILTER:
        bo_status, bo_text = breakout_check(kite, spot, candidate["option_type"])
        bo_block = bo_text + "\n---\n"
        bo_tag = f" [BO: {bo_status}]"
        print(f"[{ts}] Breakout check for {label}: {bo_status}")
        if BREAKOUT_REQUIRED and bo_status not in ("CONFIRMED", "OR BREAKOUT"):
            print(f"[{ts}] {label} suppressed -- no breakout ({bo_status}).")
            last_alert_time[candidate["tradingsymbol"]] = datetime.now()
            return

    liq_block = ""
    if LIQUIDITY_FILTER:
        liq_block = "Liquidity: " + liquidity_check(candidate)[1] + "\n---\n"

    entry = candidate["ltp"]
    sl = round(entry * (1 - STOPLOSS_PCT / 100), 2)
    lot = _chain["lot_size"]
    lv = _fill_levels({"entry": entry, "stoploss": sl, "lot_size": lot or 0})
    target = lv["t1"]
    targets_line = "  ".join(
        f"T{k} {lv[f't{k}']} (+{TARGETS_PCT[k - 1]:.0f}%" +
        (f", +Rs {lv[f't{k}_rs_per_lot']:,}/lot)" if lot else ")") for k in (1, 2, 3))
    sl_line = f"Stoploss per lot: Rs {lv['sl_rs_per_lot']:,}\n" if lot else ""
    points_line = "  ".join(
        f"P{k} {lv[f'p{k}']} (+{POINT_TARGETS[k - 1]:g} pts" +
        (f", +Rs {lv[f'p{k}_rs_per_lot']:,}/lot)" if lot else ")") for k in (1, 2, 3))
    lot_line = f"Lot size: {lot} | 1 lot = Rs {entry * lot:,.0f}\n" if lot else ""

    subject = f"{ALERT_PREFIX} ENTER NOW: BUY {label} @ {entry}{rsi_tag}{bo_tag}"
    message = (
        f"BUY {candidate['tradingsymbol']}\n"
        f"Entry: {entry}\n"
        f"Stoploss: {sl} (-{STOPLOSS_PCT:.0f}%)\n"
        f"Targets: {targets_line}\n"
        f"{sl_line}"
        f"Point targets: {points_line}\n"
        f"{lot_line}"
        f"---\n"
        f"{note}\n"
        f"Volume today: {candidate['volume']:,}\n"
        f"Move since open: {candidate['pct_change']:+.1f}% (UP)\n"
        f"Spot: {spot:.2f} | Expiry: {_chain['expiry']}\n"
        f"---\n"
        f"{rsi_block}"
        f"{bo_block}"
        f"{liq_block}"
        f"Active window: {'YES' if window_ok else 'NO'}\n"
        f"{slot_label(slot) + chr(10) if slot is not None else ''}"
        f"Alert {sent + 1} of max {MAX_TRADES_PER_DAY} today -- confirm chart before entry."
    )

    data = {
        "index": INDEX_NAME, "time": datetime.now().strftime("%d %b %Y, %H:%M:%S"),
        "tradingsymbol": candidate["tradingsymbol"], "strike": candidate["strike"],
        "option_type": candidate["option_type"], "expiry": _chain["expiry"],
        "entry": entry, "stoploss": sl, "sl_pct": f"{STOPLOSS_PCT:.0f}",
        "target": target, "target_pct": f"{TARGET_PCT:.0f}",
        "targets": [(k, TARGETS_PCT[k - 1], lv[f"t{k}"], lv[f"t{k}_rs_per_lot"])
                    for k in (1, 2, 3)],
        "sl_rs_per_lot": lv["sl_rs_per_lot"],
        "point_targets": [(k, POINT_TARGETS[k - 1], lv[f"p{k}"], lv[f"p{k}_rs_per_lot"])
                          for k in (1, 2, 3)],
        "slot": slot_label(slot) if slot is not None else "",
        "lot_size": lot, "depth_lot": _chain.get("depth_lot") or lot,
        "note": note, "move_pct": candidate["pct_change"],
        "volume": candidate["volume"], "spot": spot, "window_ok": window_ok,
        "alert_no": sent + 1, "max_alerts": MAX_TRADES_PER_DAY,
        "rsi_verdict": verdict, "rsi_interval": RSI_INTERVAL,
        "breakout": bo_status, "bid": candidate.get("bid"), "ask": candidate.get("ask"),
        "bid_qty": candidate.get("bid_qty"), "ask_qty": candidate.get("ask_qty"),
    }
    if ctx:
        data.update(rsi=ctx["rsi"], rsi_prev=ctx["rsi_prev"], rsi_regime=ctx["regime"],
                    rsi_zone=ctx["zone"], ema=ctx["ema"], above_ema=ctx["above_ema"],
                    divergence=ctx["divergence"])

    send_trade_alert(subject, message, data)
    log_alert(candidate, entry, sl, verdict, spot, bo_status, slot)
    last_alert_time[candidate["tradingsymbol"]] = datetime.now()


def main():
    global rsi_filter
    kite = get_kite_client()
    print(f"{INDEX_NAME} volume/movement bot starting ({EXCHANGE}, {SPOT_SYMBOL}). Ctrl+C to stop.")
    get_chain(kite)   # fail fast if the instrument/expiry setup is wrong
    if RSI_ENABLED:
        try:
            rsi_filter = RSIFilter.for_symbol(kite, SPOT_SYMBOL, interval=RSI_INTERVAL)
            print(f"RSI filter ON: RSI(14) {RSI_INTERVAL} on {SPOT_SYMBOL}, "
                  f"suppress against-momentum = {RSI_SUPPRESS_AGAINST}.")
        except Exception as e:
            print(f"[warn] RSI filter unavailable, continuing without it: {e}")
    print(f"Scanning every {RESCAN_SECONDS}s, top {TOP_N_VOLUME} by volume, "
          f"min move {MIN_MOVE_PCT}%, min volume {MIN_VOLUME:,}. "
          f"Alerts sent today: {alerts_sent_today()}/{MAX_TRADES_PER_DAY}.")
    print(f"Liquidity filter: {'ON' if LIQUIDITY_FILTER else 'OFF'} "
          f"(max spread {MAX_SPREAD_PCT}%, min depth {MIN_DEPTH_LOTS} lots) | "
          f"Breakout: {'OFF' if not BREAKOUT_FILTER else ('REQUIRED' if BREAKOUT_REQUIRED else 'info only')} "
          f"(OR {OR_MINUTES} min, buffer {BREAKOUT_BUFFER_PTS} pts)")
    if MIN_GAP_MINUTES or RSI_SUPPRESS_STRETCHED or RSI_SUPPRESS_AGAINST or BREAKOUT_REQUIRED:
        print(f"CONFIRMATION MODE: breakout required={BREAKOUT_REQUIRED}, skip STRETCHED="
              f"{RSI_SUPPRESS_STRETCHED}, skip AGAINST={RSI_SUPPRESS_AGAINST}, "
              f"min gap {MIN_GAP_MINUTES} min, slots {'ON' if _SLOT_STARTS else 'OFF'}")
    if _SLOT_STARTS:
        print("Alert slots (1 alert each): "
              + ", ".join(slot_label(i) for i in range(len(_SLOT_STARTS))))

    if TRACK_OUTCOMES:
        print(f"Outcome tracking ON: targets "
              f"{' / '.join(f'+{p:.0f}%' for p in TARGETS_PCT[:3])} and "
              f"{' / '.join(f'+{p:g} pts' for p in POINT_TARGETS[:3])}, stoploss "
              f"-{STOPLOSS_PCT:.0f}%, exit {EXIT_TIME}. Results go into {TRADE_LOG_FILE.name}.")
        try:
            update_outcomes(kite, force=True)   # finish anything left open
        except Exception as e:
            print(f"[warn] outcome update failed: {e}")

    rsi_state = ("ON" if rsi_filter else "OFF") if RSI_ENABLED else "disabled"
    notice("Bot started",
           f"{INDEX_NAME} volume bot is running.\n"
           f"Expiry: {_chain['expiry']} | Lot size: {_chain['lot_size']}\n"
           f"Scan every {RESCAN_SECONDS}s | min move {MIN_MOVE_PCT}% | "
           f"min volume {MIN_VOLUME:,}\n"
           f"RSI filter: {rsi_state} ({RSI_INTERVAL})\n"
           f"Alerts sent today: {alerts_sent_today()}/{MAX_TRADES_PER_DAY}")

    failures, error_mailed = 0, False
    try:
        while True:
            try:
                check_movers(kite)
                if error_mailed:
                    notice("Bot recovered",
                           f"Scans are succeeding again after {failures} failures.")
                failures, error_mailed = 0, False
            except Exception as e:
                failures += 1
                print(f"[error] scan failed ({failures} in a row), will retry: {e}")
                if failures >= ERROR_ALERT_AFTER and not error_mailed:
                    error_mailed = True
                    hint = ""
                    if "token" in str(e).lower() or type(e).__name__ == "TokenException":
                        hint = ("\nThis looks like an expired Kite session -- restart "
                                "start_volume_bot.bat and log in again.")
                    notice("Bot is failing -- no alerts are being checked",
                           f"{failures} scans in a row have failed.\n"
                           f"Last error: {type(e).__name__}: {e}{hint}", "error")
            try:                     # independent of the scan, so results still get
                update_outcomes(kite)  # filled in after 15:20 even if scans fail
            except Exception as e:
                print(f"[warn] outcome update failed: {e}")
            time.sleep(RESCAN_SECONDS)
    except KeyboardInterrupt:
        print("Stopping...")
        try:
            update_outcomes(kite, force=True)
        except Exception:
            pass
        notice("Bot stopped",
               f"{INDEX_NAME} volume bot was stopped at "
               f"{datetime.now():%H:%M:%S}. Alerts sent today: "
               f"{alerts_sent_today()}/{MAX_TRADES_PER_DAY}.")


if __name__ == "__main__":
    main()
