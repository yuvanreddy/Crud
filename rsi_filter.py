"""
rsi_filter.py - RSI + EMA momentum context for NIFTY / SENSEX / MCX volume bots.

What it does:
- Pulls completed candles for the instrument from Kite historical data
- Computes RSI(14) with Wilder smoothing and EMA(20)
- Caches results until the next candle closes
- Classifies the move: CONFIRMED / STRETCHED / AGAINST MOMENTUM / NEUTRAL
- Flags bearish/bullish RSI divergence at recent swing points with noise guards

Uses only completed candles, so values do not repaint mid-candle.
"""

import datetime as dt
import logging

import pandas as pd

log = logging.getLogger("rsi_filter")

NIFTY_50_TOKEN = 256265   # Kite instrument token for the NIFTY 50 index
SENSEX_TOKEN = 265        # Kite instrument token for the BSE SENSEX index

_INTERVAL_MINUTES = {
    "minute": 1,
    "3minute": 3,
    "5minute": 5,
    "10minute": 10,
    "15minute": 15,
    "30minute": 30,
    "60minute": 60,
}


def wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """RSI with Wilder's smoothing (same method TradingView uses)."""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - 100 / (1 + rs)
    return rsi.fillna(100.0)


def _swing_points(series: pd.Series, lookback: int, highs: bool):
    """Indices of simple swing highs/lows (bar beats `lookback` bars each side)."""
    idx = []
    vals = series.values
    for i in range(lookback, len(vals) - lookback):
        window = vals[i - lookback:i + lookback + 1]
        if highs and vals[i] == window.max():
            idx.append(i)
        elif not highs and vals[i] == window.min():
            idx.append(i)
    return idx


def detect_divergence(
    df: pd.DataFrame,
    lookback: int = 3,
    window: int = 40,
    min_price_diff_pct: float = 0.15,
    min_rsi_diff: float = 2.0,
):
    """
    Compares the last two swing highs (and lows) within `window` bars.
    Returns "bearish", "bullish" or None.
      bearish: price higher high, RSI lower high
      bullish: price lower low,  RSI higher low
    """
    recent = df.tail(window).reset_index(drop=True)
    if len(recent) < lookback * 2 + 3:
        return None

    hi = _swing_points(recent["high"], lookback, highs=True)
    if len(hi) >= 2:
        a, b = hi[-2], hi[-1]
        price_a, price_b = float(recent["high"][a]), float(recent["high"][b])
        rsi_a, rsi_b = float(recent["rsi"][a]), float(recent["rsi"][b])
        price_move_pct = ((price_b - price_a) / price_a * 100) if price_a else 0.0
        if (
            price_move_pct >= min_price_diff_pct
            and (rsi_a - rsi_b) >= min_rsi_diff
        ):
            return "bearish"

    lo = _swing_points(recent["low"], lookback, highs=False)
    if len(lo) >= 2:
        a, b = lo[-2], lo[-1]
        price_a, price_b = float(recent["low"][a]), float(recent["low"][b])
        rsi_a, rsi_b = float(recent["rsi"][a]), float(recent["rsi"][b])
        price_drop_pct = ((price_a - price_b) / price_a * 100) if price_a else 0.0
        if (
            price_drop_pct >= min_price_diff_pct
            and (rsi_b - rsi_a) >= min_rsi_diff
        ):
            return "bullish"
    return None


class RSIFilter:
    def __init__(
        self,
        kite,
        instrument_token: int = NIFTY_50_TOKEN,
        interval: str = "5minute",
        rsi_period: int = 14,
        ema_period: int = 20,
        history_days: int = 14,
        overbought: float = 70,
        oversold: float = 30,
        session_start_minutes: int = 555,  # 09:15 IST for NSE/BSE; use 540 for 09:00 MCX
    ):
        if interval not in _INTERVAL_MINUTES:
            raise ValueError(f"Unsupported interval: {interval}")
        self.kite = kite
        self.token = instrument_token
        self.interval = interval
        self.minutes = _INTERVAL_MINUTES[interval]
        self.rsi_period = rsi_period
        self.ema_period = ema_period
        self.history_days = history_days
        self.ob = overbought
        self.os = oversold
        self.session_start_minutes = session_start_minutes
        self._cache = None
        self._cache_candle = None

    @classmethod
    def for_symbol(cls, kite, symbol: str, **kwargs):
        """Build from a quote symbol like "BSE:SENSEX" or "NSE:NIFTY 50"."""
        token = kite.quote([symbol])[symbol]["instrument_token"]
        if "session_start_minutes" not in kwargs and symbol.upper().startswith("MCX:"):
            kwargs["session_start_minutes"] = 540
        f = cls(kite, instrument_token=token, **kwargs)
        f.symbol = symbol
        return f

    # ---------- data ----------
    def _current_candle_start(self, now: dt.datetime) -> dt.datetime:
        mins = now.hour * 60 + now.minute
        anchor = self.session_start_minutes
        if mins >= anchor:
            start = mins - (mins - anchor) % self.minutes
        else:
            start = mins - mins % self.minutes
        return now.replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)

    def _fetch(self) -> pd.DataFrame:
        to_dt = dt.datetime.now()
        from_dt = to_dt - dt.timedelta(days=self.history_days)
        rows = self.kite.historical_data(self.token, from_dt, to_dt, self.interval)
        df = pd.DataFrame(rows)
        if df.empty:
            return df
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
        forming = self._current_candle_start(to_dt)
        df = df[df["date"] < forming].reset_index(drop=True)
        df["rsi"] = wilder_rsi(df["close"], self.rsi_period)
        df["ema"] = df["close"].ewm(span=self.ema_period, adjust=False).mean()
        return df

    def context(self) -> dict | None:
        """Latest RSI context, cached until the next candle closes."""
        candle = self._current_candle_start(dt.datetime.now())
        if self._cache is not None and self._cache_candle == candle:
            return self._cache
        try:
            df = self._fetch()
        except Exception as exc:
            log.warning("RSI fetch failed: %s", exc)
            return self._cache
        if len(df) < self.rsi_period * 4:
            log.warning("Not enough candles for a stable RSI (%d)", len(df))
            return None

        last, prev = df.iloc[-1], df.iloc[-2]
        rsi, rsi_prev = float(last["rsi"]), float(prev["rsi"])
        ctx = {
            "time": last["date"],
            "close": float(last["close"]),
            "rsi": round(rsi, 2),
            "rsi_prev": round(rsi_prev, 2),
            "ema": round(float(last["ema"]), 2),
            "above_ema": bool(last["close"] > last["ema"]),
            "crossed_up_50": rsi_prev < 50 <= rsi,
            "crossed_down_50": rsi_prev > 50 >= rsi,
            "regime": (
                "bullish" if rsi >= 55
                else "bearish" if rsi <= 45
                else "neutral"
            ),
            "zone": (
                "overbought" if rsi >= self.ob
                else "oversold" if rsi <= self.os
                else "normal"
            ),
            "divergence": detect_divergence(df),
        }
        self._cache, self._cache_candle = ctx, candle
        return ctx

    # ---------- interpretation ----------
    def verdict(self, ctx: dict, move: str) -> str:
        """move = "up" or "down" (direction of the volume/price move)."""
        if ctx is None:
            return "NO DATA"
        rsi = ctx["rsi"]
        if move == "up":
            if ctx["divergence"] == "bearish":
                return "CAUTION - bearish divergence"
            if rsi >= self.ob:
                return "STRETCHED - overbought, chase carefully"
            if rsi > 50 and ctx["above_ema"]:
                return "CONFIRMED - momentum and trend agree"
            if rsi < 50 and not ctx["above_ema"]:
                return "AGAINST MOMENTUM - likely a bounce"
        else:
            if ctx["divergence"] == "bullish":
                return "CAUTION - bullish divergence"
            if rsi <= self.os:
                return "STRETCHED - oversold, chase carefully"
            if rsi < 50 and not ctx["above_ema"]:
                return "CONFIRMED - momentum and trend agree"
            if rsi > 50 and ctx["above_ema"]:
                return "AGAINST MOMENTUM - likely a pullback"
        return "NEUTRAL - mixed signals"

    def format(self, ctx: dict | None, move: str) -> str:
        """One block of text to append to an alert or Gmail body."""
        if ctx is None:
            return f"RSI({self.rsi_period}) {self.interval}: unavailable"
        cross = (
            " | crossed above 50" if ctx["crossed_up_50"]
            else " | crossed below 50" if ctx["crossed_down_50"]
            else ""
        )
        div = f" | {ctx['divergence']} divergence" if ctx["divergence"] else ""
        return (
            f"RSI({self.rsi_period}) {self.interval}: {ctx['rsi']} "
            f"(prev {ctx['rsi_prev']}) | {ctx['regime']} / {ctx['zone']}"
            f"{cross}{div}\n"
            f"EMA{self.ema_period}: {ctx['ema']} | close "
            f"{'above' if ctx['above_ema'] else 'below'} EMA\n"
            f"Verdict: {self.verdict(ctx, move)}"
        )


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    from kite_session import get_kite_client
    if len(sys.argv) > 1:
        symbol = sys.argv[1]
    else:
        from volume_watcher import SPOT_SYMBOL as symbol
    f = RSIFilter.for_symbol(get_kite_client(), symbol)
    ctx = f.context()
    print(f"{symbol}")
    print(f.format(ctx, move="up"))