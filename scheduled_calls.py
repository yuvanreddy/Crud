"""
scheduled_calls.py -- the timed decision briefings.

At each scheduled time the bot combines:
  1. OI  -- PCR, walls, OI added since open      (chain_analytics)
  2. Volume/momentum -- which side is being bought (watcher scan)
  3. RSI  -- momentum on the index                (rsi_filter)
  4. Crude -- Brent/WTI move: crude up = headwind (market_context)
  5. News -- headline tone, global and local      (market_context)
  6. Theta/IV -- what decay costs a buyer today   (greeks)
and emails ONE of: a BUY CE call, a BUY PE call, or STAND ASIDE.

It deliberately refuses to force a trade. A briefing that says STAND ASIDE
is a valid outcome and, on chop days, the correct one.
"""

import json
from datetime import date, datetime, time as dtime
from pathlib import Path

import chain_analytics as ca
import greeks
import market_context as mc

STATE_FILE = Path(__file__).parent / ".scheduled_calls.json"
CALLS_LOG_FILE = Path(__file__).parent / "calls_log.jsonl"


def _parse(t: str) -> dtime:
    return datetime.strptime(t, "%H:%M").time()


def _state() -> dict:
    try:
        s = json.loads(STATE_FILE.read_text())
        if s.get("date") == date.today().isoformat():
            return s
    except Exception:
        pass
    return {"date": date.today().isoformat(), "done": []}


def _mark_done(slot: str):
    s = _state()
    s["done"] = sorted(set(s["done"] + [slot]))
    STATE_FILE.write_text(json.dumps(s, indent=2))


def _log_call(call: dict):
    try:
        record = {k: v for k, v in call.items() if k != "chain"}
        record["expiry"] = str(record.get("expiry"))
        with CALLS_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        pass


def due_slot(times: list[str], now: datetime | None = None, grace_minutes=20) -> str | None:
    """The scheduled time that is due and not yet sent today.
    The grace window means a late start still sends the briefing."""
    now = now or datetime.now()
    done = _state()["done"]
    for t in times:
        if t in done:
            continue
        slot = datetime.combine(now.date(), _parse(t))
        if slot <= now and (now - slot).total_seconds() <= grace_minutes * 60:
            return t
    return None


def momentum_bias(top_volume: list[dict]) -> tuple[int, str]:
    """Which side the volume is actually buying, right now."""
    ce = [
        c["pct_change"] for c in top_volume
        if c["option_type"] == "CE" and c["pct_change"] is not None
    ]
    pe = [
        c["pct_change"] for c in top_volume
        if c["option_type"] == "PE" and c["pct_change"] is not None
    ]
    if not ce and not pe:
        return 0, "Volume: nothing liquid enough to read."
    avg_ce = sum(ce) / len(ce) if ce else 0
    avg_pe = sum(pe) / len(pe) if pe else 0
    note = (
        f"Volume leaders: average CE move {avg_ce:+.1f}%, "
        f"PE move {avg_pe:+.1f}% (since open)."
    )
    if avg_ce - avg_pe >= 10:
        return 1, note + " Calls are being bid."
    if avg_pe - avg_ce >= 10:
        return -1, note + " Puts are being bid."
    return 0, note + " Neither side dominates."


def rsi_bias(ctx: dict | None) -> tuple[int, str]:
    if not ctx:
        return 0, "RSI: unavailable."
    rsi, above = ctx["rsi"], ctx["above_ema"]
    note = (
        f"RSI(14) {rsi} ({ctx['regime']}/{ctx['zone']}), spot "
        f"{'above' if above else 'below'} EMA20 {ctx['ema']}."
    )
    if ctx.get("divergence") == "bearish":
        return -1, note + " Bearish divergence."
    if ctx.get("divergence") == "bullish":
        return 1, note + " Bullish divergence."
    if rsi > 55 and above:
        return 1, note
    if rsi < 45 and not above:
        return -1, note
    return 0, note + " Momentum is undecided."


def pick_strike(contracts, spot, step, option_type, min_premium, offset_steps=0, min_volume=1):
    """ATM by default; offset_steps moves it OTM. Falls back to the nearest
    strike that is liquid and above the minimum premium."""
    atm = int(round(spot / step) * step)
    target = atm + offset_steps * step * (1 if option_type == "CE" else -1)
    side = [
        c for c in contracts
        if c["option_type"] == option_type
        and (c["ltp"] or 0) >= min_premium
        and (c["volume"] or 0) >= min_volume
    ]
    if not side:
        return None
    return min(side, key=lambda c: (abs(c["strike"] - target), -(c["volume"] or 0)))


def _aligned_core_count(scores: list[int], direction_sign: int) -> int:
    return sum(
        1 for s in scores
        if (s > 0 and direction_sign > 0) or (s < 0 and direction_sign < 0)
    )


def build_call(slot, kite, spot, contracts, top_volume, expiry,
               rsi_ctx, cfg) -> dict:
    """Assemble one briefing. Returns a dict the mailer renders."""
    max_strike_dist = cfg.get("max_strike_distance")
    if max_strike_dist is None and spot:
        max_strike_dist = 2500 if spot >= 40000 else 800

    chain = ca.summarise(contracts, spot, max_strike_distance=max_strike_dist)
    oi_score, oi_why = ca.oi_bias(chain)
    mom_score, mom_note = momentum_bias(top_volume)
    r_score, r_note = rsi_bias(rsi_ctx)

    crude_up = cfg.get("crude_up_pct", 1.5)
    crude_down = cfg.get("crude_down_pct", -1.5)
    crude = mc.get_crude(kite) if cfg.get("use_crude", True) else None
    c_score, c_note = mc.crude_bias(crude, crude_up, crude_down)
    news = mc.get_news() if cfg.get("use_news", True) else []
    n_score, n_note = mc.news_bias(news)
    vix = mc.get_vix(kite)

    core_scores = [oi_score, mom_score, r_score]
    total = oi_score + mom_score + r_score + c_score + n_score
    decay_label, decay_note = greeks.decay_profile(expiry)
    r_scale = greeks.risk_scaling(expiry)

    inputs = [
        ("Open Interest", oi_score, " ".join(oi_why)),
        ("Volume / momentum", mom_score, mom_note),
        ("RSI", r_score, r_note),
        ("Crude oil", c_score, c_note),
        ("News tone", n_score, n_note),
    ]

    call = {
        "slot": slot,
        "time": datetime.now().strftime("%d %b %Y, %H:%M:%S"),
        "spot": spot,
        "expiry": expiry,
        "score": total,
        "inputs": inputs,
        "vix_note": mc.vix_note(vix),
        "decay_label": decay_label,
        "decay_note": decay_note,
        "chain": chain,
        "headlines": mc.top_headlines(news),
        "action": "STAND ASIDE",
        "option_type": None,
    }

    if not r_scale["allow_new_entry"]:
        call["reason"] = r_scale["summary"]
        return call

    min_score = cfg.get("min_score", 2)
    min_core_aligned = cfg.get("min_core_aligned", 2)

    if abs(total) < min_score:
        call["reason"] = (
            f"Combined score {total:+d} is below the {min_score} needed to act. "
            f"Standing aside."
        )
        return call

    direction_sign = 1 if total > 0 else -1
    aligned = _aligned_core_count(core_scores, direction_sign)
    if aligned < min_core_aligned:
        call["reason"] = (
            f"Score {total:+d} leans {'up' if direction_sign > 0 else 'down'}, "
            f"but only {aligned} of 3 core inputs (OI, volume, RSI) agree "
            f"(need {min_core_aligned}). Standing aside."
        )
        return call

    direction = "up" if direction_sign > 0 else "down"
    opt_type = "CE" if direction_sign > 0 else "PE"
    strike_step = cfg.get("strike_step", 100 if spot >= 40000 else 50)
    min_premium = cfg.get("min_premium", 20.0)
    strike_offset = cfg.get("strike_offset", 0)
    min_volume = cfg.get("min_volume", 100)

    pick = pick_strike(
        contracts, spot, strike_step, opt_type,
        min_premium, strike_offset,
        min_volume=min_volume,
    )
    if not pick:
        call["reason"] = (
            f"Bias is {direction} (score {total:+d}) but no {opt_type} "
            f"above Rs {min_premium} met volume >= {min_volume}."
        )
        return call

    entry = pick["ltp"]
    base_sl_pct = cfg.get("stoploss_pct", 20.0)
    base_tgt_pct = cfg.get("target_pct", 35.0)
    eff_sl_pct = round(base_sl_pct * r_scale["sl_multiplier"], 2)
    eff_tgt_pct = round(base_tgt_pct * r_scale["target_multiplier"], 2)

    T = greeks.years_to_expiry(expiry)
    iv = greeks.implied_vol(entry, spot, pick["strike"], T, call=(opt_type == "CE"))
    theta = greeks.theta_per_day(spot, pick["strike"], T, iv, call=(opt_type == "CE")) if iv else None

    call.update({
        "action": f"BUY {pick['strike']}{opt_type}",
        "option_type": opt_type,
        "strike": pick["strike"],
        "tradingsymbol": pick["tradingsymbol"],
        "entry": entry,
        "stoploss": round(entry * (1 - eff_sl_pct / 100), 2),
        "target": round(entry * (1 + eff_tgt_pct / 100), 2),
        "sl_pct": eff_sl_pct,
        "target_pct": eff_tgt_pct,
        "lot_size": cfg.get("lot_size"),
        "iv": round(iv * 100, 1) if iv else None,
        "theta": theta,
        "theta_note": (
            f"About Rs {abs(theta):.1f} per day of decay against you "
            f"({abs(theta) / entry * 100:.1f}% of premium). {r_scale['summary']}"
            if theta and entry else r_scale["summary"]
        ),
        "room": ca.room_to_move(chain, direction),
        "reason": f"Combined score {total:+d} with {aligned}/3 core inputs aligned.",
    })
    return call


def run_if_due(kite, spot, contracts, top_volume, expiry, rsi_filter, cfg, send):
    """Called every scan cycle by the watcher. Cheap when nothing is due."""
    if not cfg.get("enabled", True):
        return None
    slot = due_slot(cfg["times"])
    if not slot:
        return None
    rsi_ctx = rsi_filter.context() if rsi_filter else None
    call = build_call(slot, kite, spot, contracts, top_volume, expiry, rsi_ctx, cfg)
    _log_call(call)
    send(call)
    _mark_done(slot)
    return call