"""
volume_config.py -- MCX CRUDE OIL version

Same bot as Nifty / Sensex (every other .py file is identical); only this file
and the .bat differ. Runs in CONFIRMATION MODE, like the Sensex test.

Needs the MCX (commodity) segment enabled on your Zerodha account -- without
it the bot stops at start-up with "No live CRUDEOIL option expiries".

FIRST-DAY CHECKS (MCX numbers differ from NSE -- verify, then adjust):
  1. "lot size" printed at start-up. MCX CRUDEOIL = 100 barrels per lot. If the
     bot prints "lot size 1", set QTY_PER_LOT = 100 below so Rs-per-lot is right.
  2. MIN_VOLUME. If you never see a top-10 list, the console prints
     "(none above MIN_VOLUME ...; highest is X)" -- set MIN_VOLUME just under X.
"""

from datetime import time as dtime

# ---------------------------------------------------------------
# INSTRUMENT / EXCHANGE
# ---------------------------------------------------------------
INDEX_NAME      = "CRUDEOIL"       # instrument 'name' in the MCX dump
EXCHANGE        = "MCX"
SPOT_SYMBOL     = "AUTO_FUT"       # no spot index: use the futures contract the
                                   # options are written on (resolved daily)
STRIKE_STEP     = 50               # CRUDEOIL option strikes every Rs 50
QTY_PER_LOT     = 100              # Kite shows MCX lot size as 1; 1 lot = 100 bbl

# MCX session (Nov-Mar the US is on standard time and MCX runs to 23:55;
# 23:30 is safe all year).
SESSION_START   = "09:00"
SESSION_END     = "23:30"
EXIT_TIME       = "23:15"          # paper square-off for open trades

# ---------------------------------------------------------------
# EXPIRY -- crude options are MONTHLY; None = nearest live expiry
# ---------------------------------------------------------------
EXPIRY = None

# ---------------------------------------------------------------
# SCAN RANGE -- crude ~Rs 7,500-8,000/bbl; 400 = 8 strikes each side
# ---------------------------------------------------------------
SCAN_RANGE_PTS  = 400

# ---------------------------------------------------------------
# LIQUIDITY / MOMENTUM FILTERS
# ---------------------------------------------------------------
MIN_VOLUME      = 2_000      # STARTING GUESS -- tune on day one (see above)
TOP_N_VOLUME    = 10
MIN_MOVE_PCT    = 15.0       # monthly options with weeks left move less than
                             # weekly index options; 25% would almost never fire
RESCAN_SECONDS  = 30
MIN_PREMIUM     = 10.0
ONE_ALERT_PER_SYMBOL = True

# ---------------------------------------------------------------
# RISK / RULEBOOK
# ---------------------------------------------------------------
STOPLOSS_PCT        = 20.0
MAX_TRADES_PER_DAY  = 3
ALERT_COOLDOWN_MINUTES = 10
ALERT_ONLY_IN_ACTIVE_WINDOW = True

# Crude is thin in the Indian morning and most active when the US is open
# (EIA inventory data: Wednesdays ~21:00 IST in winter). Two windows:
ACTIVE_WINDOWS = [
    (dtime(9, 30), dtime(11, 30)),
    (dtime(17, 30), dtime(23, 0)),
]

# ---------------------------------------------------------------
# CONFIRMATION MODE (same rules as the Sensex test)
# ---------------------------------------------------------------
ALERT_SLOTS     = []               # no fixed time slots
MIN_GAP_MINUTES = 20               # at least 20 min between alerts
RSI_SUPPRESS_AGAINST   = True
RSI_SUPPRESS_STRETCHED = True

# ---------------------------------------------------------------
# LIQUIDITY FILTER -- crude option books are thinner than Nifty's
# ---------------------------------------------------------------
LIQUIDITY_FILTER = True
MAX_SPREAD_PCT   = 2.0
MIN_DEPTH_LOTS   = 5

# ---------------------------------------------------------------
# BREAKOUT CHECK -- opening range is 09:00-09:15 for MCX
# ---------------------------------------------------------------
BREAKOUT_FILTER     = True
BREAKOUT_REQUIRED   = True
OR_MINUTES          = 15
BREAKOUT_BUFFER_PTS = 5            # Rs 5 on crude futures

# ---------------------------------------------------------------
# EXIT PLANS (recorded for comparison; alerts are not affected)
# 1 point on a CRUDEOIL option = Rs 100 per lot (100 bbl). Premiums are
# ~Rs 250-470 with weeks to expiry, so targets are scaled to that.
# ---------------------------------------------------------------
POINT_TARGETS   = [20, 40, 60]     # Rs 2,000 / 4,000 / 6,000 per lot
TIGHT_SL_POINTS = [15, 20]         # Rs 1,500 / 2,000 per lot

# ---------------------------------------------------------------
# ALERT IDENTITY
# ---------------------------------------------------------------
BOT_NAME        = "crude_volume_bot"
ALERT_PREFIX    = "[CRUDE]"
TRADE_LOG_FILE  = "crude_trade_log.csv"

# ---------------------------------------------------------------
# RSI MOMENTUM FILTER
# ---------------------------------------------------------------
RSI_ENABLED          = True
RSI_INTERVAL         = "5minute"

# ---------------------------------------------------------------
# SCHEDULED DECISION CALLS -- built for index options, OFF for crude
# ---------------------------------------------------------------
SCHEDULED_CALLS      = False
CRUDE_UP_PCT         = 1.5
CRUDE_DOWN_PCT       = -1.5

# ---------------------------------------------------------------
# MAIL ALERTS
# ---------------------------------------------------------------
STATUS_EMAILS     = True
ERROR_ALERT_AFTER = 5
