"""
daily_report.py -- one "Market Day Report" email at 5 PM: what happened in the
market today and the news behind it.

Sections
  1. Market close      Nifty, Sensex, Bank Nifty, India VIX, sector indices
  2. Nifty 50 movers   top gainers / losers, and every Nifty 50 stock that was
                       in the news with a bullish / bearish tag
                       -> also saved to nifty50_daily_log.csv: each index's %,
                          and under it each of its Nifty 50 stocks' % (one block
                          per day, appended -- open in Excel for weekly views)
  3. Global & macro    US / Asia / Europe, crude, gold, USD-INR, US 10y
  4. FII / DII flows   NSE provisional figures (often published after 5 PM --
                       shown as "not out yet" if missing)
  5. News              today's headlines from ~15 feeds, duplicates removed,
                       grouped by theme (RBI/policy, results, flows, global...)
  6. Summary           if ANTHROPIC_API_KEY is in .env: Claude writes "why the
                       market moved" + "what to watch tomorrow" from the data
                       above. Without a key: a keyword-based summary instead.

Runs WITHOUT a Kite login (market data comes from Yahoo Finance and NSE), so it
works from Task Scheduler even on days you didn't start the bots.

    python daily_report.py           # build + email + save to reports\\
    python daily_report.py --no-mail # build + save only (for testing)
    python daily_report.py --force   # run even if the market didn't trade today

Every source degrades gracefully: if one is down, that section says so and the
rest of the report still goes out.
"""

import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

import market_context as mc

# ---------------------------------------------------------------
# Settings
# ---------------------------------------------------------------
FOLDER = Path(__file__).parent
REPORT_DIR = FOLDER / "reports"
IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}

CLAUDE_MODEL = os.getenv("REPORT_CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_HEADLINES_PER_THEME = 8
MAX_HEADLINES_TO_CLAUDE = 120

INDIA = [("NIFTY 50", "^NSEI"), ("SENSEX", "^BSESN"), ("BANK NIFTY", "^NSEBANK"),
         ("INDIA VIX", "^INDIAVIX")]
SECTORS = [("IT", "^CNXIT"), ("Auto", "^CNXAUTO"), ("FMCG", "^CNXFMCG"),
           ("Pharma", "^CNXPHARMA"), ("Metal", "^CNXMETAL"), ("Realty", "^CNXREALTY"),
           ("Energy", "^CNXENERGY"), ("PSU Bank", "^CNXPSUBANK"), ("Media", "^CNXMEDIA"),
           ("Infra", "^CNXINFRA"), ("Fin Services", "NIFTY_FIN_SERVICE.NS")]

# NSE industry (from the Nifty 50 list) -> the index its stocks are compared to.
# Not every industry has its own index; those are compared to Nifty 50 itself.
INDUSTRY_TO_INDEX = [
    ("information technology", "IT"), ("automobile", "Auto"),
    ("fast moving consumer goods", "FMCG"), ("healthcare", "Pharma"),
    ("metals", "Metal"), ("oil gas", "Energy"), ("power", "Energy"),
    ("realty", "Realty"), ("construction", "Infra"), ("capital goods", "Infra"),
    ("telecommunication", "Infra"), ("media", "Media"),
]
DAILY_CSV = FOLDER / "nifty50_daily_log.csv"
DAILY_FIELDS = ["date", "group", "group_index_pct", "row_type", "symbol", "name",
                "industry", "close", "pct_change", "vs_group_index", "vs_nifty",
                "news_count", "news_tone", "news_score", "top_headline"]

# Short names headlines use for Nifty 50 companies (added to the official names).
STOCK_ALIASES = {
    "TCS": ["TCS"], "INFY": ["Infosys"], "HINDUNILVR": ["HUL", "Hindustan Unilever"],
    "M&M": ["M&M", "Mahindra & Mahindra", "Mahindra and Mahindra"], "LT": ["L&T", "Larsen"],
    "SBIN": ["SBI(?! Life| Card| MF| Mutual)", "State Bank"], "BHARTIARTL": ["Airtel"],
    "KOTAKBANK": ["Kotak Mahindra Bank", "Kotak Bank"], "MARUTI": ["Maruti"],
    "SUNPHARMA": ["Sun Pharma"], "TMPV": ["Tata Motors"], "HCLTECH": ["HCLTech", "HCL Tech"],
    "TECHM": ["Tech Mahindra"], "ADANIPORTS": ["Adani Ports"], "ADANIENT": ["Adani Enterprises"],
    "DRREDDY": ["Dr Reddy", "Dr. Reddy"], "EICHERMOT": ["Eicher", "Royal Enfield"],
    "HEROMOTOCO": ["Hero MotoCorp"], "BEL": ["Bharat Electronics", "BEL"],
    "ETERNAL": ["Eternal", "Zomato"], "JIOFIN": ["Jio Financial"], "INDIGO": ["IndiGo", "InterGlobe"],
    "BAJFINANCE": ["Bajaj Finance"], "BAJAJFINSV": ["Bajaj Finserv"], "BAJAJ-AUTO": ["Bajaj Auto"],
    "ULTRACEMCO": ["UltraTech"], "ASIANPAINT": ["Asian Paints"], "POWERGRID": ["Power Grid", "PowerGrid"],
    "COALINDIA": ["Coal India", "Mahanadi Coalfields", "South Eastern Coalfields",
                  "Northern Coalfields", "Western Coalfields", "Central Coalfields"], "HDFCLIFE": ["HDFC Life"], "SBILIFE": ["SBI Life"],
    "APOLLOHOSP": ["Apollo Hospitals"], "MAXHEALTH": ["Max Healthcare"],
    "SHRIRAMFIN": ["Shriram Finance"], "TATACONSUM": ["Tata Consumer"], "TATASTEEL": ["Tata Steel"],
    "JSWSTEEL": ["JSW Steel"], "INDUSINDBK": ["IndusInd"], "AXISBANK": ["Axis Bank"],
    "HDFCBANK": ["HDFC Bank"], "ICICIBANK": ["ICICI Bank"], "ITC": ["ITC"],
    "RELIANCE": ["Reliance Industries", "RIL",
                 "Reliance(?! Power| Infra| Capital| Communications| Home| Retail Ventures)"], "NESTLEIND": ["Nestle"],
}
GLOBAL = [("S&P 500 (last US session)", "^GSPC"), ("Nasdaq", "^IXIC"),
          ("Dow Jones", "^DJI"), ("Nikkei", "^N225"), ("Hang Seng", "^HSI"),
          ("FTSE 100", "^FTSE"), ("DAX", "^GDAXI")]
MACRO = [("Brent crude ($)", "BZ=F"), ("Gold ($)", "GC=F"), ("USD-INR", "INR=X"),
         ("Dollar index", "DX-Y.NYB"), ("US 10y yield", "^TNX")]

NIFTY50_CSV = "https://archives.nseindia.com/content/indices/ind_nifty50list.csv"


def _gnews(q):
    return ("https://news.google.com/rss/search?q=" + requests.utils.quote(q)
            + "+when:1d&hl=en-IN&gl=IN&ceid=IN:en")


NEWS_FEEDS = list(mc.NEWS_FEEDS) + [
    ("Moneycontrol Markets", "https://www.moneycontrol.com/rss/marketreports.xml"),
    ("Moneycontrol Economy", "https://www.moneycontrol.com/rss/economy.xml"),
    ("LiveMint Markets", "https://www.livemint.com/rss/markets"),
    ("Business Standard Markets", "https://www.business-standard.com/rss/markets-106.rss"),
    ("ET Stocks", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ("Google News (RBI/SEBI)", _gnews("RBI OR SEBI OR \"monetary policy\"")),
    ("Google News (FII/DII)", _gnews("FII OR FPI OR DII india stocks")),
    ("Google News (results)", _gnews("Q2 results OR quarterly results profit india")),
    ("Google News (India economy)", _gnews("india inflation OR GDP OR GST OR \"fiscal deficit\"")),
    ("Google News (Fed / US)", _gnews("Federal Reserve OR \"Wall Street\" OR \"US stocks\"")),
    ("Google News (crude)", _gnews("crude oil prices OPEC")),
]

THEMES = [   # first match wins, so order matters. Whole words; "*" = prefix.
    ("IPOs / listings", ["ipo", "listing", "subscribed", "grey market", "gmp", "drhp"]),
    ("RBI / SEBI / policy", ["rbi", "repo rate", "repo", "monetary policy", "sebi", "mpc",
                             "rbi governor", "rate hike", "rate cut"]),
    ("FII / DII flows", ["fii", "fpi", "dii", "foreign investor", "foreign fund",
                         "foreign inflow", "outflow", "inflow"]),
    ("Results / earnings", ["result*", "q1", "q2", "q3", "q4", "profit*", "earning*",
                            "revenue", "net loss", "ebitda", "guidance"]),
    ("Global markets / Fed", ["fed", "federal reserve", "wall street", "nasdaq", "dow jones",
                              "s&p", "us stock*", "treasury", "global market*", "global selloff",
                              "global sell-off", "global cue*", "asian market*", "nikkei",
                              "hang seng", "kospi", "ftse", "tech rout", "tech sell*"]),
    ("India economy / govt", ["gdp", "inflation", "cpi", "wpi", "gst", "budget", "fiscal",
                              "iip", "pmi", "trade deficit", "finance ministry", "ltcg"]),
    ("Crude / commodities / rupee", ["crude", "oil price*", "opec", "brent", "wti", "gold",
                                     "silver", "rupee", "commodit*"]),
    ("Market wrap", ["sensex", "nifty", "closing bell", "market close", "stock market",
                     "markets today", "dalal street", "d-street"]),
]
_THEME_RX = [(t, [re.compile(r"\b" + re.escape(w.rstrip("*")) +
                             (r"" if w.endswith("*") else r"s?\b"), re.I) for w in ws])
             for t, ws in THEMES]

# Relevance: India-market words, big-market words and main publishers rank first.
INDIA_WORDS = re.compile(r"\b(nifty|sensex|india|indian|rbi|sebi|rupee|d-street|dalal|"
                         r"fii|fpi|dii|nse|bse|bank nifty|midcap|smallcap)\b", re.I)
BIG_WORDS = re.compile(r"\b(wall street|nasdaq|fed|federal reserve|crude|brent|opec|"
                       r"treasury|dollar|selloff|sell-off|rout|rally)\b", re.I)
MAJOR_SOURCES = ("moneycontrol", "economic times", "et markets", "et stocks", "livemint",
                 "mint", "business standard", "reuters", "bloomberg", "cnbc", "ndtv profit",
                 "businessline", "financial express", "the hindu")
_nifty_symbols = set()     # filled from the Nifty 50 list, for "big company" bonus


def relevance(item):
    t, src = item["title"], item["source"].lower()
    score = 2 * bool(INDIA_WORDS.search(t)) + bool(BIG_WORDS.search(t))
    score += any(m in src for m in MAJOR_SOURCES)
    squashed = re.sub(r"[^A-Z&]", "", t.upper())
    if any(sym in squashed for sym in _nifty_symbols if len(sym) >= 3):
        score += 2
    return score


OTHER_THEME = "Stocks / sectors / other"


# ---------------------------------------------------------------
# Market data (Yahoo Finance daily bars)
# ---------------------------------------------------------------
def yahoo_daily(symbol):
    """Last two daily closes -> {'price', 'prev', 'pct', 'date'} or None."""
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                         params={"interval": "1d", "range": "7d"}, headers=UA, timeout=10)
        res = r.json()["chart"]["result"][0]
        closes = res["indicators"]["quote"][0]["close"]
        bars = [(t, c) for t, c in zip(res["timestamp"], closes) if c is not None]
        if len(bars) < 2:
            return None
        (_, prev), (t, last) = bars[-2], bars[-1]
        return {"price": round(last, 2), "prev": round(prev, 2),
                "pct": round((last - prev) / prev * 100, 2),
                "date": datetime.fromtimestamp(t, IST).date()}
    except Exception:
        return None


def yahoo_daily_bars(symbol, days="1mo"):
    """{date: (open, high, low, close)} for recent sessions, or {}."""
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                         params={"interval": "1d", "range": days}, headers=UA, timeout=10)
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        return {datetime.fromtimestamp(t, IST).date(): (o, h, l, c)
                for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"])
                if c is not None and o is not None}
    except Exception:
        return {}


def yahoo_ohlc_on(symbol, day, bars=None):
    """Open/high/low/close on `day` plus the previous session's close, or None."""
    bars = bars if bars is not None else yahoo_daily_bars(symbol)
    days = sorted(bars)
    if day not in bars or days.index(day) == 0:
        return None
    o, h, l, c = bars[day]
    prev = bars[days[days.index(day) - 1]][3]
    return {"open": round(o, 2), "high": round(h, 2), "low": round(l, 2),
            "close": round(c, 2), "prev_close": round(prev, 2)}


def yahoo_ohlc_today(symbol):
    """Today's open/high/low/close and the previous close, or None."""
    return yahoo_ohlc_on(symbol, date.today())


# ---------------------------------------------------------------
# Morning-report scorecard (morning_log.csv)
# morning_report.py writes the prediction at 8:45; this 5 PM report fills in
# what Nifty actually did, so weekly_report.py can show how far to trust it.
# ---------------------------------------------------------------
MORNING_LOG = FOLDER / "morning_log.csv"
MORNING_SECTIONS = ["us", "crude", "yields", "rupee", "gift", "adr", "war", "data"]
MORNING_FIELDS = (["date", "generated", "score", "outlook", "predicted_open"]
                  + [f"{k}_verdict" for k in MORNING_SECTIONS]
                  + ["gift_points", "gift_source", "nifty_prev_close",
                     # filled at 5 PM
                     "nifty_open", "nifty_high", "nifty_low", "nifty_close",
                     "open_gap_pts", "open_gap_pct", "actual_open", "open_correct",
                     "close_vs_prev_pct", "after_open", "gift_error_pts"])
GAP_FLAT_PCT = 0.15          # an open within +/-0.15% of the previous close is "FLAT"


def read_morning_log():
    import csv
    if not MORNING_LOG.exists():
        return []
    with MORNING_LOG.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:                      # survive an Excel re-save (11/12/2026)
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                r["date"] = datetime.strptime(r["date"].strip(), fmt).date().isoformat()
                break
            except ValueError:
                continue
    return rows


def write_morning_log(rows):
    import csv
    try:
        with MORNING_LOG.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=MORNING_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(sorted(rows, key=lambda r: r["date"]))
        return True
    except PermissionError:
        print(f"[warn] {MORNING_LOG.name} is open in Excel -- close it; not updated this time.")
        return False


def _fill_morning_row(row, o):
    prev = float(row.get("nifty_prev_close") or o["prev_close"])
    gap = o["open"] - prev
    gap_pct = gap / prev * 100
    actual = "UP" if gap_pct >= GAP_FLAT_PCT else "DOWN" if gap_pct <= -GAP_FLAT_PCT else "FLAT"
    if actual == "UP":
        after = "FADED" if o["close"] < o["open"] else "EXTENDED"
    elif actual == "DOWN":
        after = "RECOVERED" if o["close"] > o["open"] else "EXTENDED"
    else:
        after = "UP DAY" if o["close"] > o["open"] else "DOWN DAY"
    gp = row.get("gift_points")
    row.update({
        "nifty_open": o["open"], "nifty_high": o["high"], "nifty_low": o["low"],
        "nifty_close": o["close"], "open_gap_pts": round(gap, 2),
        "open_gap_pct": round(gap_pct, 2), "actual_open": actual,
        "open_correct": "YES" if actual == row.get("predicted_open") else "NO",
        "close_vs_prev_pct": round((o["close"] - prev) / prev * 100, 2),
        "after_open": after,
        "gift_error_pts": round(gap - float(gp), 1) if gp not in (None, "") else "",
    })
    return gap, actual, after


def fill_morning_log():
    """5 PM: add Nifty's real open/close to today's morning prediction, and to any
    earlier day that is still empty (e.g. the 5 PM report did not run that day)."""
    rows = read_morning_log()
    if not rows:
        return "no morning predictions logged yet"
    bars = yahoo_daily_bars("^NSEI")
    if not bars:
        return "Nifty open/close not available"
    today = date.today().isoformat()
    backfilled, msg = [], "no morning prediction logged today"
    for row in rows:
        if row.get("actual_open") and row["date"] != today:
            continue
        try:
            day = datetime.strptime(row["date"][:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        o = yahoo_ohlc_on("^NSEI", day, bars)
        if not o:
            if row["date"] == today:
                msg = "Nifty open/close not available"
            continue
        gap, actual, after = _fill_morning_row(row, o)
        if row["date"] == today:
            msg = (f"predicted {row.get('predicted_open')}, opened {actual} ({gap:+.0f} pts) -> "
                   f"{'correct' if row['open_correct'] == 'YES' else 'wrong'}; after the open: {after}")
        else:
            backfilled.append(row["date"])
    write_morning_log(rows)
    if backfilled:
        msg += f" | filled in missed day(s): {', '.join(backfilled)}"
    return msg


def fetch_many(pairs):
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda p: yahoo_daily(p[1]), pairs))
    return [(name, sym, q) for (name, sym), q in zip(pairs, results)]


def load_nifty50():
    """[{symbol, name, industry}] from NSE's official Nifty 50 list."""
    import csv, io
    cache = FOLDER / "nifty50_list_cache.csv"
    rows = []
    try:
        r = requests.get(NIFTY50_CSV, headers=UA, timeout=10)
        rows = list(csv.DictReader(io.StringIO(r.text)))
        if len(rows) >= 45:                       # looks like the real list -> keep a copy
            cache.write_text(r.text, encoding="utf-8")
        else:
            rows = []
    except Exception:
        pass
    if not rows and cache.exists():               # NSE blocked/down: use last good list
        print("[warn] NSE Nifty 50 list not reachable -- using the saved copy.")
        rows = list(csv.DictReader(io.StringIO(cache.read_text(encoding="utf-8"))))
    out = []
    for row in rows:
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if row.get("symbol"):
            out.append({"symbol": row["symbol"], "name": row.get("company name", ""),
                        "industry": row.get("industry", "")})
    _nifty_symbols.update(st["symbol"].upper() for st in out)
    return out


def nifty50_quotes(stocks):
    """Adds today's quote to each stock (q = None if not traded today)."""
    data = fetch_many([(st["symbol"], f"{st['symbol']}.NS") for st in stocks])
    for st, (_, _, q) in zip(stocks, data):
        st["q"] = q if q and q["date"] == date.today() else None
    return stocks


def nifty50_movers(stocks, n=5):
    ok = [(st["symbol"], st["q"]) for st in stocks if st.get("q")]
    if not ok:
        return None
    ok.sort(key=lambda x: x[1]["pct"], reverse=True)
    adv = sum(1 for _, q in ok if q["pct"] > 0)
    return {"gainers": ok[:n], "losers": ok[-n:][::-1],
            "breadth": f"{adv} up / {len(ok) - adv} down of {len(ok)}"}


# Extra wording that headlines use about single stocks (on top of the
# market-level word lists in market_context.py).
STOCK_BULL = re.compile(r"\b(impress\w*|raises? (estimates|target)|target raised|"
                        r"soar\w*|shines?|record high|52[- ]w(ee)?k high|"
                        r"profit (up|rises?|jumps?|surges?|grows?)|2x profit|"
                        r"bullish|buy rating|order win|wins? order|bags?|top gainer)\b", re.I)
STOCK_BEAR = re.compile(r"\b(slips?|retreats?|retreated|cuts? (estimates|target)|target cut|miss(es|ed)?|"
                        r"52[- ]w(ee)?k low|tank\w*|woes|profit (falls?|drops?|slumps?|declines?)|"
                        r"loss widens|sell rating|probe|penalty|raid\w*|top loser|drags?)\b", re.I)
_GENERIC_FIRST = {"tata", "bajaj", "adani", "hdfc", "state", "bharat", "power", "coal", "asian",
                  "hero", "max", "larsen", "oil", "national", "indian", "hindustan", "mahindra",
                  "kotak", "reliance", "apollo", "eicher", "jio", "interglobe", "shriram", "life"}


# Headlines that just LIST stocks ("...; HDFC Bank, SBI, L&T among top buzz") carry
# the market's tone, not the stock's. For those, only stock-specific wording counts.
_LIST_CUE = re.compile(r"\b(in focus|top buzz|stocks? to (watch|buy|track)|stocks in news|"
                       r"gainers and losers|top gainers|top losers|check list|"
                       r"buzzing stocks|stocks in the news|trade setup|top stocks)\b", re.I)
_INDEX_WORD = re.compile(r"\b(sensex|nifty ?50|nifty)\b(?! ?(it|bank|pharma|auto|fmcg|metal|"
                         r"realty|energy|psu|media|infra|fin))|\bgift nifty\b", re.I)


# "retreat / slip / fall FROM record highs" is a fall, not a bullish record
_OFF_HIGH = re.compile(r"\b(from|off)\s+(its\s+|their\s+|the\s+)?(record|all[- ]time|day'?s|"
                       r"52[- ]w(ee)?k|lifetime)\s+highs?\b", re.I)


def stock_tone_score(title, n_stocks=1):
    title = _OFF_HIGH.sub("", title)
    stock_only = len(STOCK_BULL.findall(title)) - len(STOCK_BEAR.findall(title))
    if _LIST_CUE.search(title):
        return 0
    # A headline naming 4+ Nifty stocks is a sector/group story ("HDFC Bank, SBI,
    # ICICI, Axis rally up 6%") -- it can't say which of them actually moved.
    if n_stocks >= 4:
        return 0
    if n_stocks >= 2 and _INDEX_WORD.search(title):
        return stock_only
    return mc._score(title) + stock_only


def _stock_patterns(st):
    """Regexes that find this company in a headline."""
    name = re.sub(r"\b(ltd|limited|corporation|corp|company|co)\b\.?", "", st["name"], flags=re.I)
    name = re.sub(r"\s+", " ", name).strip(" .,")
    names = [re.escape(name)] if len(name) >= 4 else []
    first = name.split(" ")[0] if name else ""
    if len(first) >= 5 and first.lower() not in _GENERIC_FIRST and first.lower() != name.lower():
        names.append(re.escape(first))          # "Hindalco Industries" -> also "Hindalco"
    names += STOCK_ALIASES.get(st["symbol"], [])
    pats = []
    for n in names:
        # short all-caps aliases (TCS, ITC, RIL, BEL) must match in capitals
        flags = 0 if re.fullmatch(r"[A-Z&]{2,5}", n.split("(")[0]) else re.I
        pats.append(re.compile(r"(?<![A-Za-z])" + n + r"(?![A-Za-z])", flags))
    return pats


# Headlines that name a company but are not about it: "excess ITC" is input tax
# credit, "SBI Nifty ETF" is a fund, "says HDFC Bank's treasury head" is a source.
NOT_ABOUT = {
    "ITC": re.compile(r"input tax credit|\b(excess|ineligible|wrong|fake|bogus|claim(ed)?|availed)\s+ITC\b|"
                      r"\bITC\s+(notice|claim|refund|reversal|mismatch|demand|credit|availment)", re.I),
    "SBIN": re.compile(r"\bSBI\s+(Nifty|Sensex|ETF|Funds?|General|Securities|Caps|Pension|Research|"
                       r"Ecowrap|economists?|report)\b|\bSBI\s+(warns?|says|sees|expects|flags|estimates)\b|"
                       r"\bETF\b", re.I),
    "ICICIBANK": re.compile(r"ICICI\s+(Prudential|Pru|Securities|Sec'?s?|Lombard|Direct)\b|\bETF\b", re.I),
    "KOTAKBANK": re.compile(r"Kotak\s+(Securities|Mutual|MF|AMC|Institutional|Alternate)\b|\bETF\b", re.I),
    "HDFCBANK": re.compile(r"HDFC Bank'?s?\s+(treasury|chief economist|economist|head of|"
                           r"principal economist|analysts?)|says HDFC Bank|HDFC\s+(Mutual|MF|AMC|"
                           r"Securities|Sky|Life|Ergo)\b|\bETF\b", re.I),
}


# Auto-generated ticker pages ("X Share Price Live Updates") say nothing about why
# a stock moved, so they don't count as news for it.
_BOILERPLATE = re.compile(r"share price live|live updates?:|stock (price )?update\b|"
                          r"share price today live|trading update", re.I)


def stock_news(stocks, items):
    """Attach the headlines that mention each Nifty 50 stock, plus a tone tag."""
    pats_by = {st["symbol"]: _stock_patterns(st) for st in stocks}
    n_in = {id(i): sum(1 for ps in pats_by.values() if any(p.search(i["title"]) for p in ps))
            for i in items}
    for st in stocks:
        pats = pats_by[st["symbol"]]
        skip = NOT_ABOUT.get(st["symbol"])
        hits = [i for i in items if any(p.search(i["title"]) for p in pats)
                and not _BOILERPLATE.search(i["title"])
                and not (skip and skip.search(i["title"]))]
        for i in hits:
            i["stock_score"] = stock_tone_score(i["title"], n_in[id(i)])
        hits.sort(key=lambda i: (abs(i["stock_score"]), i.get("rel", 0)), reverse=True)
        score = sum(i["stock_score"] for i in hits)
        st["news"] = hits
        st["news_score"] = score
        pos = any(i["stock_score"] > 0 for i in hits)
        neg = any(i["stock_score"] < 0 for i in hits)
        st["tone"] = ("" if not hits else "MIXED" if pos and neg and abs(score) <= 1
                      else "BULLISH" if score > 0 else "BEARISH" if score < 0 else "NEUTRAL")
    return stocks


def group_of(st):
    ind = st["industry"].lower()
    if "financial" in ind:
        return "BANK NIFTY" if "bank" in st["name"].lower() else "Fin Services"
    for key, group in INDUSTRY_TO_INDEX:
        if key in ind:
            return group
    return "NIFTY 50 (no sector index)"


def write_daily_csv(india, sectors, stocks):
    """One block per day: each index row, then its Nifty 50 stocks under it.
    Re-running on the same day replaces that day's block."""
    import csv
    today = date.today().isoformat()
    idx = {n: q for n, _, q in india + sectors}
    nifty = idx.get("NIFTY 50")
    nifty_pct = nifty["pct"] if nifty else None

    def pct(v):
        return "" if v is None else round(v, 2)

    rows = []
    for name in ("NIFTY 50", "SENSEX", "BANK NIFTY", "INDIA VIX"):
        q = idx.get(name)
        rows.append({"date": today, "group": name, "group_index_pct": pct(q and q["pct"]),
                     "row_type": "INDEX", "symbol": name, "name": name,
                     "close": q["price"] if q else "", "pct_change": pct(q and q["pct"])})

    groups = {}
    for st in stocks:
        groups.setdefault(group_of(st), []).append(st)
    order = sorted(groups, key=lambda g: (g.startswith("NIFTY 50"), g))
    for g in order:
        gq = idx.get(g) if not g.startswith("NIFTY 50") else nifty
        gpct = gq["pct"] if gq else None
        if not g.startswith("NIFTY 50") and g not in ("BANK NIFTY",):
            rows.append({"date": today, "group": g, "group_index_pct": pct(gpct),
                         "row_type": "INDEX", "symbol": g, "name": f"Nifty {g} index",
                         "close": gq["price"] if gq else "", "pct_change": pct(gpct)})
        for st in sorted(groups[g], key=lambda x: -(x["q"]["pct"] if x.get("q") else -999)):
            q = st.get("q")
            top = st["news"][0]["title"] if st.get("news") else ""
            rows.append({
                "date": today, "group": g, "group_index_pct": pct(gpct), "row_type": "STOCK",
                "symbol": st["symbol"], "name": st["name"], "industry": st["industry"],
                "close": q["price"] if q else "", "pct_change": pct(q and q["pct"]),
                "vs_group_index": pct(q["pct"] - gpct) if q and gpct is not None else "",
                "vs_nifty": pct(q["pct"] - nifty_pct) if q and nifty_pct is not None else "",
                "news_count": len(st.get("news", [])), "news_tone": st.get("tone", ""),
                "news_score": st.get("news_score", 0) if st.get("news") else "",
                "top_headline": top})

    old = []
    if DAILY_CSV.exists():
        with DAILY_CSV.open(newline="", encoding="utf-8-sig") as f:
            old = [r for r in csv.DictReader(f) if r.get("date") != today]
    target = DAILY_CSV
    try:
        with target.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=DAILY_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(old + rows)
    except PermissionError:
        target = FOLDER / f"nifty50_daily_log_{today}.csv"
        print(f"[warn] {DAILY_CSV.name} is open in Excel -- saved today's block to "
              f"{target.name} instead. Close Excel and re-run to merge it.")
        with target.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=DAILY_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    return target


def fii_dii():
    """NSE provisional cash-market FII/DII figures (Rs crore). Needs a cookie
    from the NSE homepage first; returns None if NSE blocks or hasn't published."""
    try:
        s = requests.Session()
        s.headers.update(UA | {"Accept": "application/json", "Referer": "https://www.nseindia.com/"})
        s.get("https://www.nseindia.com/", timeout=10)
        rows = s.get("https://www.nseindia.com/api/fiidiiTradeReact", timeout=10).json()
        out = {}
        for row in rows:
            cat = str(row.get("category", "")).upper()
            key = "FII" if "FII" in cat or "FPI" in cat else "DII" if "DII" in cat else None
            if key:
                out[key] = {"net": float(str(row.get("netValue", 0)).replace(",", "")),
                            "date": row.get("date", "")}
        return out or None
    except Exception:
        return None


# ---------------------------------------------------------------
# News
# ---------------------------------------------------------------
_TAG = re.compile(r"<[^>]+>")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "as", "at", "is",
         "with", "by", "from", "after", "its", "it", "this", "today", "live", "updates"}


HOLIDAY_CACHE = FOLDER / "nse_holidays_cache.json"


def nse_holidays() -> set:
    """NSE trading holidays (dates). Fetched from NSE and cached to a file, so a
    day when NSE blocks the request still knows the holidays."""
    try:
        sess = requests.Session()
        sess.headers.update(UA | {"Accept": "application/json",
                                  "Referer": "https://www.nseindia.com/"})
        sess.get("https://www.nseindia.com/", timeout=10)
        data = sess.get("https://www.nseindia.com/api/holiday-master?type=trading",
                        timeout=10).json()
        days = sorted({datetime.strptime(h["tradingDate"], "%d-%b-%Y").date().isoformat()
                       for h in data.get("CM", []) if h.get("tradingDate")})
        if days:
            HOLIDAY_CACHE.write_text(json.dumps(days))
            return {date.fromisoformat(d) for d in days}
    except Exception:
        pass
    try:
        return {date.fromisoformat(d) for d in json.loads(HOLIDAY_CACHE.read_text())}
    except Exception:
        return set()


_holidays = None


def is_trading_day(d: date) -> bool:
    global _holidays
    if _holidays is None:
        _holidays = nse_holidays()
    return d.weekday() < 5 and d not in _holidays


def previous_trading_day(d: date | None = None) -> date:
    d = (d or date.today()) - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def news_since() -> datetime:
    """From 17:00 on the previous TRADING day -- i.e. since the last report
    (skips weekends and NSE holidays, so no news is missed after a holiday)."""
    d = previous_trading_day()
    return datetime.combine(d, datetime.min.time()).replace(hour=17, tzinfo=IST)


# Words too common in market headlines to show two stories are the same one
_COMMON = {"sensex", "nifty", "india", "indian", "stock", "stocks", "market", "markets",
           "share", "shares", "pts", "points", "crore", "cr", "rs", "price", "today",
           "news", "gets", "says", "check", "rises", "falls", "up", "down"}


def _same_story(a: set, b: set) -> bool:
    """Same story if the distinctive words mostly overlap. Uses overlap of the
    shorter headline, so 'Mahanadi Coalfields IPO gets Sebi nod' matches a
    longer headline about the same thing."""
    sa, sb = a - _COMMON, b - _COMMON
    shared = sa & sb
    if len(shared) < 3 or not sa or not sb:
        return len(a & b) / max(len(a | b), 1) >= 0.6
    return len(shared) / min(len(sa), len(sb)) >= 0.5


def _words(title):
    return {w for w in _WORD.findall(title.lower()) if w not in _STOP}


def fetch_news(feeds=None, since=None):
    """Headlines from `feeds` (default NEWS_FEEDS) published after `since`
    (default: 17:00 on the previous weekday). Also used by morning_report.py."""
    feeds = feeds or NEWS_FEEDS
    since = since or news_since()

    def one(feed):
        name, url = feed
        out = []
        try:
            r = requests.get(url, headers=UA, timeout=10)
            for node in ET.fromstring(r.content).iter("item"):
                title = html.unescape(_TAG.sub("", (node.findtext("title") or ""))).strip()
                if not title:
                    continue
                source = name
                if "news.google.com" in url and " - " in title:   # "Headline - Publisher"
                    title, source = title.rsplit(" - ", 1)
                when = None
                try:
                    when = parsedate_to_datetime(node.findtext("pubDate") or "")
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=IST)
                except Exception:
                    pass
                if when and when < since:
                    continue
                out.append({"title": title.strip(), "source": source.strip(),
                            "time": when.astimezone(IST) if when else None,
                            "link": (node.findtext("link") or "").strip()})
        except Exception:
            pass
        return name, out

    with ThreadPoolExecutor(max_workers=8) as ex:
        per_feed = list(ex.map(one, feeds))

    # de-duplicate: the same story shows up on several sites
    # (keeps the first version and counts how many other sites ran it)
    items, seen = [], []
    for _, feed_items in per_feed:
        for it in feed_items:
            w = _words(it["title"])
            if not w:
                continue
            dup = next((k for k, s in enumerate(seen) if _same_story(w, s)), None)
            if dup is not None:
                items[dup]["copies"] += 1
                continue
            seen.append(w)
            it["copies"] = 0
            it["score"] = mc._score(it["title"])
            it["theme"] = theme_of(it["title"])
            items.append(it)
    for it in items:   # a story many sites carry is a bigger story
        it["rel"] = relevance(it) + (2 if it["copies"] >= 3 else 1 if it["copies"] >= 1 else 0)
    items.sort(key=lambda i: i["time"] or datetime.min.replace(tzinfo=IST), reverse=True)
    feeds_ok = sum(1 for _, f in per_feed if f)
    return items, feeds_ok


def theme_of(title):
    for theme, patterns in _THEME_RX:
        if any(p.search(title) for p in patterns):
            return theme
    return OTHER_THEME


# ---------------------------------------------------------------
# Summary
# ---------------------------------------------------------------
def claude_summary(facts: str, items: list, instructions: str | None = None) -> str | None:
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    heads = "\n".join(f"- [{i['theme']}] {i['title']} ({i['source']}"
                      f"{', ' + i['time'].strftime('%H:%M') if i['time'] else ''})"
                      for i in sorted(items, key=lambda i: -i.get("rel", 0))[:MAX_HEADLINES_TO_CLAUDE])
    prompt = instructions.format(facts=facts, heads=heads) if instructions else (
        "You are writing the end-of-day market note for an Indian index options "
        "trader (Nifty / Sensex weekly options). Use ONLY the market data and "
        "headlines below. Never invent numbers, and if the cause of a move is "
        "unclear from the headlines, say so rather than guessing.\n\n"
        "Write plain text (no markdown symbols like # or **), about 300-400 words, "
        "with exactly these four headings on their own lines:\n"
        "WHAT MOVED THE MARKET TODAY\n"
        "KEY NEWS BY THEME\n"
        "GLOBAL CUES\n"
        "WHAT TO WATCH TOMORROW\n"
        "Under each, use short '- ' bullet lines. In 'what to watch', list concrete "
        "scheduled events or open risks mentioned in the headlines, and note any "
        "level or flow that matters for the next session.\n\n"
        f"=== MARKET DATA ===\n{facts}\n\n=== TODAY'S HEADLINES ===\n{heads}"
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": CLAUDE_MODEL, "max_tokens": 8000,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=120)
        r.raise_for_status()
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content", [])
                       if b.get("type") == "text").strip()
        if data.get("stop_reason") == "max_tokens":
            text += "\n[note: Claude's answer was cut off at the length limit]"
        return text or None
    except Exception as e:
        print(f"[warn] Claude summary failed, using keyword summary: {e}")
        return None


def keyword_summary(india, items, crude):
    lines = []
    nifty = next((q for n, _, q in india if n == "NIFTY 50" and q), None)
    if nifty:
        word = "gained" if nifty["pct"] > 0 else "fell" if nifty["pct"] < 0 else "was flat"
        lines.append(f"- Nifty {word} {abs(nifty['pct']):.2f}% to {nifty['price']:,.2f}.")
    _, news_note = mc.news_bias(items)
    lines.append("- " + news_note)
    counts = defaultdict(int)
    for i in items:
        counts[i["theme"]] += 1
    busiest = sorted(((c, t) for t, c in counts.items() if t != OTHER_THEME), reverse=True)[:3]
    if busiest:
        lines.append("- Most-covered themes: " + ", ".join(f"{t} ({c})" for c, t in busiest) + ".")
    lines.append("- " + mc.crude_bias(crude)[1])
    lines.append("- (Keyword summary. Add ANTHROPIC_API_KEY to .env for a written "
                 "explanation of why the market moved.)")
    return "WHAT MOVED THE MARKET TODAY\n" + "\n".join(lines)


# ---------------------------------------------------------------
# Report
# ---------------------------------------------------------------
def fmt_row(name, q, width=28):
    if not q:
        return f"  {name:<{width}} unavailable"
    if "yield" in name.lower():      # yields move in basis points, not %
        bp = (q["price"] - q["prev"]) * 100
        return f"  {name:<{width}} {q['price']:>11.2f}%  {bp:+5.0f} bp"
    return f"  {name:<{width}} {q['price']:>12,.2f}  {q['pct']:+6.2f}%"


def build_report():
    india = fetch_many(INDIA)
    sectors = fetch_many(SECTORS)
    world = fetch_many(GLOBAL + MACRO)
    stocks = nifty50_quotes(load_nifty50())     # also feeds news relevance
    movers = nifty50_movers(stocks)
    flows = fii_dii()
    items, feeds_ok = fetch_news()
    stock_news(stocks, items)
    crude = mc.get_crude()

    nifty = next((q for n, _, q in india if n == "NIFTY 50"), None)
    traded = bool(nifty and nifty["date"] == date.today())

    out = []
    out.append("1. MARKET CLOSE")
    out += [fmt_row(n, q) for n, _, q in india]
    sec = sorted([(n, q) for n, _, q in sectors if q], key=lambda x: -x[1]["pct"])
    if sec:
        out.append("  Sectors (best to worst):")
        out += [fmt_row("  " + n, q) for n, q in sec]

    out.append("\n2. NIFTY 50 MOVERS")
    if movers:
        out.append(f"  Breadth: {movers['breadth']}")
        out.append("  Top gainers:")
        out += [fmt_row("  " + n, q) for n, q in movers["gainers"]]
        out.append("  Top losers:")
        out += [fmt_row("  " + n, q) for n, q in movers["losers"]]
    else:
        out.append("  unavailable (NSE constituent list or quotes not reachable)")

    in_news = sorted((st for st in stocks if st.get("news")),
                     key=lambda st: (len(st["news"]), abs(st["news_score"])), reverse=True)
    out.append(f"\n  Nifty 50 stocks in the news ({len(in_news)} of {len(stocks)}):"
               "  tone = headline wording, move = what the stock actually did")
    for st in in_news[:15]:
        q = st.get("q")
        move = f"{q['pct']:+.2f}%" if q else "  n/a"
        agree = ""
        if q and st["tone"] in ("BULLISH", "BEARISH"):
            same = (q["pct"] > 0) == (st["tone"] == "BULLISH")
            agree = "" if same else "  <- moved against the news"
        out.append(f"    {st['symbol']:<12} {move:>7}  {st['tone']:<8} "
                   f"{len(st['news'])} headline(s){agree}")
        out.append(f"        {st['news'][0]['title'][:110]}")
    if len(in_news) > 15:
        out.append(f"    ... and {len(in_news) - 15} more (all in nifty50_daily_log.csv)")

    out.append("\n3. GLOBAL & MACRO")
    out += [fmt_row(n, q) for n, _, q in world]

    out.append("\n4. FII / DII (cash market, provisional, Rs crore)")
    if flows:
        for k in ("FII", "DII"):
            if k in flows:
                v = flows[k]
                out.append(f"  {k}: net {'BUY' if v['net'] >= 0 else 'SELL'} "
                           f"{abs(v['net']):,.0f} cr  ({v['date']})")
        if not any(str(date.today().strftime('%d-%b-%Y')).lower() in
                   str(v.get("date", "")).lower() for v in flows.values()):
            out.append("  (these look like the previous session's figures -- today's "
                       "usually come out in the evening)")
    else:
        out.append("  not available yet -- NSE usually publishes these in the evening")

    facts = "\n".join(out)

    news = [f"\n5. NEWS ({len(items)} stories from {feeds_ok} feeds, since "
            f"{news_since():%a %d %b %H:%M})"]
    by_theme = defaultdict(list)
    for i in items:
        by_theme[i["theme"]].append(i)
    for theme in [t for t, _ in THEMES] + [OTHER_THEME]:
        group = by_theme.get(theme)
        if not group:
            continue
        news.append(f"\n  {theme.upper()} ({len(group)})")
        group.sort(key=lambda i: (i["rel"], i["time"] or datetime.min.replace(tzinfo=IST)),
                   reverse=True)
        for i in group[:MAX_HEADLINES_PER_THEME]:
            tone = "+" if i["score"] > 0 else "-" if i["score"] < 0 else " "
            if not i["time"]:
                t = "         "
            elif i["time"].date() == date.today():
                t = "    " + i["time"].strftime("%H:%M")
            else:
                t = i["time"].strftime("%a %H:%M")
            more = f" +{i['copies']} more" if i["copies"] else ""
            news.append(f"  {tone} {t}  {i['title']}  [{i['source']}{more}]")
        if len(group) > MAX_HEADLINES_PER_THEME:
            news.append(f"           ... and {len(group) - MAX_HEADLINES_PER_THEME} more")

    summary = claude_summary(facts, items) or keyword_summary(india, items, crude)
    header = (f"MARKET DAY REPORT -- {date.today():%A %d %b %Y}\n"
              f"Generated {datetime.now():%H:%M}\n" + "=" * 70)
    body = "\n\n".join([header, summary, "=" * 70, facts]) + "\n" + "\n".join(news)

    nifty_txt = (f"Nifty {nifty['price']:,.0f} ({nifty['pct']:+.2f}%)" if traded else "")
    return body, traded, nifty_txt, (india, sectors, stocks)


def run_trade_updates():
    """Fill in the bots' trade-log results (update_trades.py) for this folder and
    any sibling bot folder, e.g. ...\\Sensex next to ...\\Nifty. Each runs with its
    own venv, config and Kite login."""
    import subprocess
    folders = [FOLDER] + [d for d in sorted(FOLDER.parent.iterdir())
                          if d.is_dir() and d != FOLDER
                          and (d / "volume_watcher.py").exists()
                          and (d / "update_trades.py").exists()]
    for d in folders:
        if not (d / "update_trades.py").exists():
            print(f"[{d.name}] update_trades.py not found -- trade results not updated.")
            continue
        py = d / "venv" / "Scripts" / "python.exe"
        cmd = [str(py) if py.exists() else sys.executable, "update_trades.py"]
        try:
            out = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=300)
            lines = [l for l in (out.stdout + out.stderr).splitlines()
                     if l.startswith("[") or "Outcome" in l or "Error" in l]
            print("\n".join(lines[-12:]) or f"[{d.name}] trade update ran (no output)")
        except Exception as e:
            print(f"[{d.name}] trade update failed: {e}")


def main():
    try:   # Windows console can't print some characters (Rs symbol etc.)
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    args = set(sys.argv[1:])
    body, traded, nifty_txt, data = build_report()
    if not traded and "--force" not in args:
        print("Nifty has no bar for today -- market holiday/weekend (or Yahoo is down). "
              "No report sent. Use --force to send anyway.")
        return

    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"market_report_{date.today():%Y-%m-%d}.txt"
    path.write_text(body, encoding="utf-8")
    print(body)
    print(f"\nSaved to {path}")
    if data[2]:
        try:
            print(f"Index / stock % saved to {write_daily_csv(*data)}")
        except Exception as e:
            print(f"[warn] could not write {DAILY_CSV.name}: {e}")
    run_trade_updates()
    try:
        print(f"Morning-report scorecard: {fill_morning_log()}")
    except Exception as e:
        print(f"[warn] could not update {MORNING_LOG.name}: {e}")

    if "--no-mail" not in args:
        subject = (f"[MARKET] Day report {date.today():%d %b}"
                   + (f" -- {nifty_txt}" if nifty_txt else ""))
        try:
            import alerts
            if hasattr(alerts, "send_report"):
                ok = alerts.send_report(subject, body)
            else:   # older alerts.py
                alerts.send_notice(subject, body, "info")
                ok = True
            print("Emailed." if ok else "[warn] email not sent -- see message above.")
        except Exception as e:
            print(f"[warn] email failed: {e} (report is still saved in {REPORT_DIR})")


if __name__ == "__main__":
    main()
