"""
greeks.py -- Black-Scholes implied volatility, theta, and expiry-aware
risk scaling for index options.

No external dependencies. Used to answer: how much premium does this option
bleed per day, is IV rich or cheap right now, and how should stop/target
percentages scale as expiry approaches?

Approximation note: this uses the INDEX SPOT, not the futures price. Index
options are priced off the forward, so IV here carries a small bias,
especially far from expiry. Good enough for "is theta heavy today"; do not
use it for pricing.
"""

import math
from datetime import date, datetime, time as dtime

RISK_FREE = 0.065          # ~ India 1y T-bill
MARKET_CLOSE = dtime(15, 30)
LATE_ENTRY_CUTOFF = dtime(14, 15)


def _n(x):                  # standard normal CDF
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def years_to_expiry(expiry: date, now: datetime | None = None) -> float:
    """Calendar-time to 15:30 on expiry day, in years (floored at ~1 hour)."""
    now = now or datetime.now()
    if isinstance(expiry, datetime):
        expiry = expiry.date()
    end = datetime.combine(expiry, MARKET_CLOSE)
    seconds = max((end - now).total_seconds(), 3600)
    return seconds / (365 * 24 * 3600)


def bs_price(S, K, T, sigma, r=RISK_FREE, call=True):
    if T <= 0 or sigma <= 0:
        return max(0.0, (S - K) if call else (K - S))
    d1 = (math.log(S / K) + (r + sigma * sigma / 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if call:
        return S * _n(d1) - K * math.exp(-r * T) * _n(d2)
    return K * math.exp(-r * T) * _n(-d2) - S * _n(-d1)


def implied_vol(price, S, K, T, r=RISK_FREE, call=True):
    """Bisection -- robust where Newton diverges on deep OTM options."""
    intrinsic = max(0.0, (S - K) if call else (K - S))
    if price <= intrinsic or T <= 0:
        return None
    lo, hi = 0.01, 5.0
    if bs_price(S, K, T, hi, r, call) < price:
        return None                      # price above model range
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(S, K, T, mid, r, call) < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 4)


def theta_per_day(S, K, T, sigma, r=RISK_FREE, call=True):
    """Premium lost per calendar day, in rupees per unit (negative number)."""
    if not sigma or T <= 0:
        return None
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma * sigma / 2) * T) / sq
    d2 = d1 - sq
    term1 = -S * _pdf(d1) * sigma / (2 * math.sqrt(T))
    if call:
        theta = term1 - r * K * math.exp(-r * T) * _n(d2)
    else:
        theta = term1 + r * K * math.exp(-r * T) * _n(-d2)
    return round(theta / 365, 3)


def decay_profile(expiry: date, now: datetime | None = None) -> tuple[str, str]:
    """(label, note) describing how hostile time decay is for a buyer today."""
    now = now or datetime.now()
    if isinstance(expiry, datetime):
        expiry = expiry.date()
    days = (expiry - now.date()).days
    if days <= 0:
        return (
            "EXTREME",
            "Expiry day -- premium is almost all time value and decays through "
            "the session. Intraday only, tight stop.",
        )
    if days == 1:
        return (
            "HEAVY",
            "One day to expiry -- decay accelerates sharply. Do not hold overnight.",
        )
    if days <= 3:
        return (
            "MODERATE",
            f"{days} days to expiry -- decay is material if the move stalls.",
        )
    return (
        "MILD",
        f"{days} days to expiry -- decay is slow; the move has room to develop.",
    )


def risk_scaling(expiry: date, now: datetime | None = None) -> dict:
    """
    Return expiry-aware multipliers for stoploss_pct and target_pct, plus
    whether fresh long-option entries are advisable at `now`.
    """
    now = now or datetime.now()
    if isinstance(expiry, datetime):
        expiry = expiry.date()
    days = max(0, (expiry - now.date()).days)
    late_today = now.time() >= LATE_ENTRY_CUTOFF

    if days == 0:
        return {
            "days_to_expiry": 0,
            "sl_multiplier": 0.75,
            "target_multiplier": 0.75,
            "allow_new_entry": not late_today,
            "summary": (
                "0 DTE late session -- avoid new buyer entries."
                if late_today
                else "0 DTE -- tighter SL (0.75x) and target (0.75x) for fast theta/gamma."
            ),
        }
    if days == 1:
        return {
            "days_to_expiry": 1,
            "sl_multiplier": 0.85,
            "target_multiplier": 0.85,
            "allow_new_entry": True,
            "summary": "1 DTE -- slightly tighter SL (0.85x) and target (0.85x); exit intraday.",
        }
    if days <= 3:
        return {
            "days_to_expiry": days,
            "sl_multiplier": 0.95,
            "target_multiplier": 0.95,
            "allow_new_entry": True,
            "summary": f"{days} DTE -- near-normal risk (0.95x SL/target).",
        }
    return {
        "days_to_expiry": days,
        "sl_multiplier": 1.0,
        "target_multiplier": 1.0,
        "allow_new_entry": True,
        "summary": f"{days} DTE -- standard SL (1.0x) and target (1.0x).",
    }