"""
chain_analytics.py -- what the option chain itself is saying: OI walls, PCR,
and how OI has shifted since the first scan of the day.

Reads the quote data the watcher already fetched (no extra API calls).
Kite returns "oi" on F&O quotes, so no separate OI call is needed.
"""

import json
from datetime import date
from pathlib import Path

SNAPSHOT_FILE = Path(__file__).parent / ".open_oi_snapshot.json"
_open_snapshot = {"date": None, "oi": {}}  # (strike, type) -> OI at first scan


def _load_snapshot(today_str: str) -> dict[tuple, float] | None:
    if _open_snapshot["date"] == today_str and _open_snapshot["oi"]:
        return _open_snapshot["oi"]
    if SNAPSHOT_FILE.exists():
        try:
            raw = json.loads(SNAPSHOT_FILE.read_text())
            if raw.get("date") == today_str and isinstance(raw.get("oi"), dict):
                parsed = {}
                for key, val in raw["oi"].items():
                    strike_str, opt_type = key.split("|", 1)
                    parsed[(float(strike_str), opt_type)] = float(val or 0)
                _open_snapshot["date"] = today_str
                _open_snapshot["oi"] = parsed
                return parsed
        except Exception:
            pass
    return None


def _save_snapshot(today_str: str, oi_map: dict[tuple, float]) -> None:
    _open_snapshot["date"] = today_str
    _open_snapshot["oi"] = oi_map
    try:
        serialized = {f"{strike}|{opt_type}": val for (strike, opt_type), val in oi_map.items()}
        SNAPSHOT_FILE.write_text(json.dumps({"date": today_str, "oi": serialized}, indent=2))
    except Exception:
        pass


def _filter_near_spot(contracts: list[dict], spot: float, max_strike_distance: float | None) -> list[dict]:
    if not max_strike_distance or max_strike_distance <= 0 or not spot:
        return contracts
    near = [c for c in contracts if abs((c.get("strike") or 0) - spot) <= max_strike_distance]
    return near if near else contracts


def summarise(contracts: list[dict], spot: float, max_strike_distance: float | None = None) -> dict:
    """contracts: the watcher's scan output, each with strike/option_type/oi/volume/ltp."""
    today_str = date.today().isoformat()
    base = _load_snapshot(today_str)
    if base is None:
        base = {
            (float(c["strike"]), c["option_type"]): float(c.get("oi") or 0)
            for c in contracts
            if c.get("strike") is not None and c.get("option_type") in ("CE", "PE")
        }
        _save_snapshot(today_str, base)

    scoped = _filter_near_spot(contracts, spot, max_strike_distance)
    ce = {c["strike"]: c for c in scoped if c["option_type"] == "CE"}
    pe = {c["strike"]: c for c in scoped if c["option_type"] == "PE"}

    ce_oi = sum(c.get("oi") or 0 for c in ce.values())
    pe_oi = sum(c.get("oi") or 0 for c in pe.values())

    ce_add = sum(
        (c.get("oi") or 0) - base.get((float(c["strike"]), "CE"), c.get("oi") or 0)
        for c in ce.values()
    )
    pe_add = sum(
        (c.get("oi") or 0) - base.get((float(c["strike"]), "PE"), c.get("oi") or 0)
        for c in pe.values()
    )

    resistance = max(ce.values(), key=lambda c: c.get("oi") or 0, default=None)
    support = max(pe.values(), key=lambda c: c.get("oi") or 0, default=None)

    return {
        "ce_oi": ce_oi,
        "pe_oi": pe_oi,
        "pcr": round(pe_oi / ce_oi, 2) if ce_oi else None,
        "ce_oi_added": ce_add,
        "pe_oi_added": pe_add,
        "resistance_strike": resistance["strike"] if resistance else None,
        "resistance_oi": resistance.get("oi") if resistance else None,
        "support_strike": support["strike"] if support else None,
        "support_oi": support.get("oi") if support else None,
        "spot": spot,
    }


def oi_bias(s: dict) -> tuple[int, list[str]]:
    """(-2..+2 for direction, reasons). Writers defend their strikes:
    heavy call OI above = resistance, heavy put OI below = support."""
    score, why = 0, []
    pcr = s.get("pcr")
    if pcr is not None:
        if pcr >= 1.2:
            score += 1
            why.append(f"PCR {pcr} -- put writers dominate (supportive).")
        elif pcr <= 0.7:
            score -= 1
            why.append(f"PCR {pcr} -- call writers dominate (capping).")
        else:
            why.append(f"PCR {pcr} -- balanced.")

    add_ce, add_pe = s.get("ce_oi_added", 0), s.get("pe_oi_added", 0)
    if abs(add_ce - add_pe) > 0.05 * max(s.get("ce_oi", 1), 1):
        if add_pe > add_ce:
            score += 1
            why.append(
                f"Since open, put OI added {add_pe:,.0f} vs call {add_ce:,.0f} "
                f"-- fresh put writing, floor building."
            )
        else:
            score -= 1
            why.append(
                f"Since open, call OI added {add_ce:,.0f} vs put {add_pe:,.0f} "
                f"-- fresh call writing, ceiling building."
            )
    else:
        why.append("OI shift since open is not decisive.")

    if s.get("resistance_strike") and s.get("support_strike"):
        why.append(
            f"Wall map: support {s['support_strike']}PE "
            f"({s['support_oi']:,.0f} OI), resistance "
            f"{s['resistance_strike']}CE ({s['resistance_oi']:,.0f} OI), "
            f"spot {s['spot']:.0f}."
        )
    return max(-2, min(2, score)), why


def room_to_move(s: dict, direction: str) -> str:
    """How far spot can travel before it runs into the opposing OI wall."""
    spot = s["spot"]
    if direction == "up" and s.get("resistance_strike"):
        return (
            f"{s['resistance_strike'] - spot:.0f} pts of room to the "
            f"{s['resistance_strike']} call wall."
        )
    if direction == "down" and s.get("support_strike"):
        return (
            f"{spot - s['support_strike']:.0f} pts of room to the "
            f"{s['support_strike']} put wall."
        )
    return "No clear wall in the scanned range."