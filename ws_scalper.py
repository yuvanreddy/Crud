import csv
import datetime as dt
import logging
import os
import threading
import time

import pandas as pd
from kiteconnect import KiteTicker

from kite_session import get_kite_client

try:
    from rsi_filter import wilder_rsi
except ImportError:
    def wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
        """RSI with Wilder's smoothing (same method TradingView uses)."""
        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
        rs = gain / loss.replace(0, float("nan"))
        rsi = 100 - 100 / (1 + rs)
        return rsi.fillna(100.0)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("ws_scalper")

# ---------------- MCX SCALPER CONFIG ----------------
DRY_RUN = True  # Keep True while validating live ticks & triggers
EXCHANGE = "MCX"
UNDERLYING_SYMBOL = "MCX:CRUDEOIL26DECFUT"
OPTION_TRADINGSYMBOL = "CRUDEOIL26DEC7800CE"
LOT_SIZE = 100
LOTS = 1

# Warm-up & 1-minute scalp triggers
SEED_LOOKBACK_MINUTES = 60
MIN_1M_VOL_SPIKE = 250       # Adjust based on live 1m volume per bar on the strike
FAST_EMA_PERIOD = 9
SLOW_EMA_PERIOD = 21
RSI_PERIOD = 14
RSI_LONG_MIN = 52.0
RSI_LONG_MAX = 75.0
COOLDOWN_SECONDS = 180

# Fast scalp risk management (on option LTP)
TARGET_PCT = 8.0
STOP_LOSS_PCT = 5.0
MAX_HOLD_SECONDS = 300
LIMIT_BUFFER_PCT = 0.5       # Used when ORDER_TYPE = "LIMIT"
ORDER_TYPE = "LIMIT"         # "LIMIT" safer for MCX options than raw MARKET
LOG_FILE = "scalp_trade_log.csv"
# ----------------------------------------------------


def _extract_cum_vol(tick: dict) -> int | None:
    for key in ("volume_traded_for_day", "volume_traded", "volume"):
        val = tick.get(key)
        if val is not None:
            return int(val)
    return None


class OneMinCandleBuilder:
    """Aggregates live WebSocket ticks into completed 1-minute OHLCV candles."""

    def __init__(self, max_bars: int = 120):
        self.max_bars = max_bars
        self.lock = threading.Lock()
        self.current_minute: dt.datetime | None = None
        self.current_bar: dict | None = None
        self.last_cum_vol: int | None = None
        self.completed_bars: list[dict] = []

    @staticmethod
    def _minute_bucket(ts: dt.datetime) -> dt.datetime:
        return ts.replace(second=0, microsecond=0)

    def seed_bars(self, bars: list[dict], last_cum_vol: int | None = None):
        """Pre-loads completed historical 1-minute bars so indicators start warm."""
        with self.lock:
            self.completed_bars = list(bars[-self.max_bars :])
            if last_cum_vol is not None:
                self.last_cum_vol = int(last_cum_vol)

    def on_tick(self, ltp: float, cum_vol: int | None, tick_time: dt.datetime) -> dict | None:
        bucket = self._minute_bucket(tick_time)
        delta_vol = 0
        if cum_vol is not None:
            if self.last_cum_vol is not None and cum_vol >= self.last_cum_vol:
                delta_vol = cum_vol - self.last_cum_vol
            self.last_cum_vol = cum_vol

        with self.lock:
            if self.current_minute is None:
                self.current_minute = bucket
                self.current_bar = {
                    "date": bucket,
                    "open": ltp,
                    "high": ltp,
                    "low": ltp,
                    "close": ltp,
                    "volume": delta_vol,
                }
                return None

            if bucket == self.current_minute:
                bar = self.current_bar
                bar["high"] = max(bar["high"], ltp)
                bar["low"] = min(bar["low"], ltp)
                bar["close"] = ltp
                bar["volume"] += delta_vol
                return None

            closed = dict(self.current_bar)
            self.completed_bars.append(closed)
            if len(self.completed_bars) > self.max_bars:
                self.completed_bars = self.completed_bars[-self.max_bars :]

            self.current_minute = bucket
            self.current_bar = {
                "date": bucket,
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": delta_vol,
            }
            return closed

    def dataframe(self) -> pd.DataFrame:
        with self.lock:
            if not self.completed_bars:
                return pd.DataFrame()
            return pd.DataFrame(self.completed_bars)


class KiteScalperBot:
    def __init__(self, kite):
        self.kite = kite
        quote_data = self.kite.quote([UNDERLYING_SYMBOL, f"{EXCHANGE}:{OPTION_TRADINGSYMBOL}"])
        self.spot_token = quote_data[UNDERLYING_SYMBOL]["instrument_token"]
        self.opt_token = quote_data[f"{EXCHANGE}:{OPTION_TRADINGSYMBOL}"]["instrument_token"]

        self.spot_builder = OneMinCandleBuilder()
        self.opt_builder = OneMinCandleBuilder()
        self.latest_opt_ltp: float | None = quote_data[f"{EXCHANGE}:{OPTION_TRADINGSYMBOL}"].get("last_price")
        self.latest_spot_ltp: float | None = quote_data[UNDERLYING_SYMBOL].get("last_price")

        self.active_trade: dict | None = None
        self.last_entry_time: float = 0.0
        self.state_lock = threading.Lock()
        self._init_csv()
        self._seed_historical_1m(SEED_LOOKBACK_MINUTES)

    def _seed_historical_1m(self, lookback_minutes: int):
        """Fetches recent completed 1-minute candles so RSI and EMAs are ready immediately."""
        now = dt.datetime.now()
        current_bucket = now.replace(second=0, microsecond=0)
        from_dt = current_bucket - dt.timedelta(minutes=lookback_minutes)
        try:
            rows = self.kite.historical_data(self.opt_token, from_dt, now, "minute")
            if not rows:
                log.info("No historical 1m candles returned; starting from live ticks.")
                return
            bars = []
            for r in rows:
                bar_dt = pd.to_datetime(r["date"]).tz_localize(None) if getattr(pd.to_datetime(r["date"]), "tzinfo", None) else pd.to_datetime(r["date"])
                if bar_dt >= current_bucket:
                    continue
                bars.append({
                    "date": bar_dt.to_pydatetime(),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": int(r.get("volume", 0) or 0),
                })
            if bars:
                self.opt_builder.seed_bars(bars)
                log.info(
                    "Seeded %d completed 1m candles for %s (latest close=%.2f).",
                    len(bars), OPTION_TRADINGSYMBOL, bars[-1]["close"],
                )
        except Exception as exc:
            log.warning("1m historical seed failed (%s); falling back to live tick warm-up.", exc)

    def _init_csv(self):
        if not os.path.exists(LOG_FILE):
            with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "timestamp",
                    "symbol",
                    "action",
                    "price",
                    "qty",
                    "spot",
                    "pnl_pct",
                    "reason",
                    "dry_run",
                ])

    def _log_row(self, action: str, price: float, qty: int, spot: float, pnl_pct: float, reason: str):
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                dt.datetime.now().isoformat(timespec="seconds"),
                OPTION_TRADINGSYMBOL,
                action,
                round(price, 2),
                qty,
                round(spot, 2) if spot else "",
                round(pnl_pct, 2),
                reason,
                DRY_RUN,
            ])

    def _send_order(self, tx_type: str, qty: int, reason: str, ltp: float, pnl_pct: float = 0.0):
        spot = self.latest_spot_ltp or 0.0
        if DRY_RUN:
            log.info(
                "[DRY_RUN] %s %s qty=%d @ %.2f (spot=%.2f, pnl=%.2f%%) | %s",
                tx_type, OPTION_TRADINGSYMBOL, qty, ltp, spot, pnl_pct, reason,
            )
            self._log_row(tx_type, ltp, qty, spot, pnl_pct, reason)
            return

        order_kwargs = {
            "variety": self.kite.VARIETY_REGULAR,
            "exchange": self.kite.EXCHANGE_MCX,
            "tradingsymbol": OPTION_TRADINGSYMBOL,
            "transaction_type": tx_type,
            "quantity": qty,
            "product": self.kite.PRODUCT_MIS,
            "tag": "ws_scalper",
        }
        if ORDER_TYPE == "LIMIT":
            adj = (
                1.0 + (LIMIT_BUFFER_PCT / 100.0)
                if tx_type == self.kite.TRANSACTION_TYPE_BUY
                else 1.0 - (LIMIT_BUFFER_PCT / 100.0)
            )
            # Round to MCX crude option tick size (0.10)
            limit_price = round(round(ltp * adj / 0.1) * 0.1, 2)
            order_kwargs["order_type"] = self.kite.ORDER_TYPE_LIMIT
            order_kwargs["price"] = limit_price
        else:
            order_kwargs["order_type"] = self.kite.ORDER_TYPE_MARKET

        order_id = self.kite.place_order(**order_kwargs)
        log.info("LIVE ORDER %s id=%s qty=%d @ %.2f | %s", tx_type, order_id, qty, ltp, reason)
        self._log_row(tx_type, ltp, qty, spot, pnl_pct, reason)

    def _check_exit_on_tick(self, opt_ltp: float):
        with self.state_lock:
            if self.active_trade is None:
                return
            entry = self.active_trade["entry_price"]
            qty = self.active_trade["qty"]
            entry_ts = self.active_trade["entry_ts"]
            pnl_pct = ((opt_ltp - entry) / entry) * 100.0
            elapsed = time.time() - entry_ts

            reason = None
            if pnl_pct >= TARGET_PCT:
                reason = f"TARGET_HIT (+{pnl_pct:.2f}%)"
            elif pnl_pct <= -STOP_LOSS_PCT:
                reason = f"STOP_LOSS ({pnl_pct:.2f}%)"
            elif elapsed >= MAX_HOLD_SECONDS:
                reason = f"TIME_STOP ({int(elapsed)}s)"

            if reason:
                self._send_order(self.kite.TRANSACTION_TYPE_SELL, qty, reason, opt_ltp, pnl_pct=pnl_pct)
                self.active_trade = None

    def _evaluate_1m_entry(self):
        df = self.opt_builder.dataframe()
        min_needed = max(SLOW_EMA_PERIOD, RSI_PERIOD) + 3
        if len(df) < min_needed:
            return

        closes = df["close"].astype(float)
        ema_fast = closes.ewm(span=FAST_EMA_PERIOD, adjust=False).mean()
        ema_slow = closes.ewm(span=SLOW_EMA_PERIOD, adjust=False).mean()
        rsi_series = wilder_rsi(closes, period=RSI_PERIOD)

        last_bar = df.iloc[-1]
        prev_bar = df.iloc[-2]
        rsi_val = float(rsi_series.iloc[-1])
        vol_1m = int(last_bar["volume"])

        bullish_1m = (
            float(last_bar["close"]) > float(last_bar["open"])
            and float(last_bar["close"]) > float(prev_bar["high"])
            and float(ema_fast.iloc[-1]) > float(ema_slow.iloc[-1])
            and vol_1m >= MIN_1M_VOL_SPIKE
            and RSI_LONG_MIN <= rsi_val <= RSI_LONG_MAX
        )

        if not bullish_1m:
            return

        with self.state_lock:
            if self.active_trade is not None:
                return
            now = time.time()
            if now - self.last_entry_time < COOLDOWN_SECONDS:
                return

            opt_ltp = self.latest_opt_ltp or float(last_bar["close"])
            qty = LOT_SIZE * LOTS
            self.last_entry_time = now
            self.active_trade = {
                "entry_price": opt_ltp,
                "qty": qty,
                "entry_ts": now,
            }
            reason = (
                f"1M_BREAKOUT vol1m={vol_1m} rsi={rsi_val:.1f} "
                f"ema{FAST_EMA_PERIOD}>{SLOW_EMA_PERIOD}"
            )
            self._send_order(self.kite.TRANSACTION_TYPE_BUY, qty, reason, opt_ltp, pnl_pct=0.0)

    def on_ticks(self, ws, ticks):
        closed_opt_bar = None
        for tick in ticks:
            token = tick.get("instrument_token")
            ltp = tick.get("last_price")
            if ltp is None:
                continue
            ts = tick.get("exchange_timestamp")
            if not isinstance(ts, dt.datetime):
                ts = dt.datetime.now()
            else:
                ts = ts.replace(tzinfo=None)

            cum_vol = _extract_cum_vol(tick)

            if token == self.spot_token:
                self.latest_spot_ltp = float(ltp)
                self.spot_builder.on_tick(float(ltp), cum_vol, ts)
            elif token == self.opt_token:
                self.latest_opt_ltp = float(ltp)
                self._check_exit_on_tick(float(ltp))
                closed = self.opt_builder.on_tick(float(ltp), cum_vol, ts)
                if closed is not None:
                    closed_opt_bar = closed

        if closed_opt_bar is not None:
            self._evaluate_1m_entry()

    def on_connect(self, ws, response):
        tokens = [self.spot_token, self.opt_token]
        log.info("WebSocket connected. Subscribing to tokens: %s", tokens)
        ws.subscribe(tokens)
        ws.set_mode(ws.MODE_FULL, tokens)

    def on_close(self, ws, code, reason):
        log.warning("WebSocket closed (code=%s, reason=%s)", code, reason)

    def on_error(self, ws, code, reason):
        log.error("WebSocket error (code=%s, reason=%s)", code, reason)

    def run(self):
        api_key = self.kite.api_key
        access_token = self.kite.access_token
        kws = KiteTicker(api_key, access_token)
        kws.on_ticks = self.on_ticks
        kws.on_connect = self.on_connect
        kws.on_close = self.on_close
        kws.on_error = self.on_error
        log.info(
            "Starting MCX 1m WS Scalper on %s (DRY_RUN=%s, order=%s, target=+%.1f%%, sl=-%.1f%%)",
            OPTION_TRADINGSYMBOL, DRY_RUN, ORDER_TYPE, TARGET_PCT, STOP_LOSS_PCT,
        )
        kws.connect(threaded=False)


if __name__ == "__main__":
    kite_client = get_kite_client()
    bot = KiteScalperBot(kite_client)
    bot.run()