"""
market_context.py -- the "outside the chain" inputs for a scheduled call:
crude oil, India VIX, and news headlines.

Everything here degrades gracefully: if a source is unreachable (no MCX
subscription, feed down), it returns None/empty and the call simply carries
fewer inputs instead of failing.
"""

import re
import xml.etree.ElementTree as ET
from datetime import date

import requests

NEWS_FEEDS = [
    ("ET Markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/business.xml"),
    (
        "Google News (Nifty)",
        "https://news.google.com/rss/search?q=nifty+OR+sensex+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    ),
    (
        "Google News (global markets)",
        "https://news.google.com/rss/search?q=%22global+markets%22+OR+%22crude+oil%22+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    ),
]

BULLISH_PHRASES = (
    "record high", "outperform", "inflow", "inflows", "rate cut",
    "profit booking" ,
)
BULLISH_WORDS = (
    "rally", "surge", "jump", "gain", "gains", "rise", "rises", "higher",
    "upgrade", "upgraded", "buying", "recovery", "rebound", "optimism",
    "boost", "beats", "strong", "stimulus", "dovish",
)

BEARISH_PHRASES = (
    "sell-off", "rate hike",
)
BEARISH_WORDS = (
    "fall", "falls", "drop", "drops", "slump", "plunge", "crash", "decline",
    "lower", "selloff", "downgrade", "downgraded", "outflow", "outflows",
    "selling", "fear", "panic", "weak", "tumble", "sinks", "hawkish",
    "tariff", "war", "sanctions", "recession", "inflation", "correction",
)

_TAG = re.compile(r"<[^>]+>")
_WORD_RE_CACHE: dict[str, re.Pattern] = {}


def _has_word(text: str, word: str) -> bool:
    pat = _WORD_RE_CACHE.get(word)
    if pat is None:
        pat = re.compile(rf"\b{re.escape(word)}\b")
        _WORD_RE_CACHE[word] = pat
    return bool(pat.search(text))


# ---------------------------------------------------------------
# Crude oil
# ---------------------------------------------------------------
def _crude_from_kite(kite) -> dict | None:
    """MCX crude futures (WTI-linked). Needs the MCX segment on your Kite login."""
    try:
        today = date.today()
        futs = [
            i for i in kite.instruments("MCX")
            if i.get("name") == "CRUDEOIL"
            and i.get("instrument_type") == "FUT"
            and i.get("expiry") and i["expiry"] >= today
        ]
        if not futs:
            return None
        near = min(futs, key=lambda i: i["expiry"])
        key = f"MCX:{near['tradingsymbol']}"
        q = kite.quote([key])[key]
        prev = q.get("ohlc", {}).get("close") or 0
        ltp = q.get("last_price", 0)
        return {
            "source": f"MCX {near['tradingsymbol']} (WTI-linked)",
            "price": ltp,
            "prev_close": prev,
            "pct_change": ((ltp - prev) / prev * 100) if prev else None,
            "currency": "INR",
        }
    except Exception:
        return None


def _crude_from_yahoo(symbol="BZ=F", label="Brent") -> dict | None:
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "5m", "range": "2d"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        meta = r.json()["chart"]["result"][0]["meta"]
        ltp = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        if not (ltp and prev):
            return None
        return {
            "source": f"{label} ({symbol}, Yahoo)",
            "price": round(ltp, 2),
            "prev_close": round(prev, 2),
            "pct_change": (ltp - prev) / prev * 100,
            "currency": "USD",
        }
    except Exception:
        return None


def get_crude(kite=None) -> dict | None:
    """Brent first (the India-relevant benchmark), then MCX, then WTI."""
    return (
        _crude_from_yahoo("BZ=F", "Brent")
        or (_crude_from_kite(kite) if kite else None)
        or _crude_from_yahoo("CL=F", "WTI")
    )


def crude_bias(crude: dict | None, up_pct=1.5, down_pct=-1.5) -> tuple[int, str]:
    """(-1 bearish / 0 neutral / +1 bullish for Nifty, explanation)."""
    if not crude or crude.get("pct_change") is None:
        return 0, "Crude: unavailable."
    ch = crude["pct_change"]
    head = f"{crude['source']} {crude['price']} ({ch:+.2f}%)"
    if ch >= up_pct:
        return -1, f"{head} -- crude spiking, a headwind for Indian equities (import cost)."
    if ch <= down_pct:
        return 1, f"{head} -- crude falling, a tailwind for Indian equities."
    return 0, f"{head} -- move too small to read anything into."


# ---------------------------------------------------------------
# India VIX
# ---------------------------------------------------------------
def get_vix(kite) -> dict | None:
    try:
        q = kite.quote(["NSE:INDIA VIX"])["NSE:INDIA VIX"]
        prev = q.get("ohlc", {}).get("close") or 0
        ltp = q.get("last_price", 0)
        return {
            "value": ltp,
            "prev_close": prev,
            "pct_change": ((ltp - prev) / prev * 100) if prev else None,
        }
    except Exception:
        return None


def vix_note(vix: dict | None) -> str:
    if not vix:
        return "India VIX: unavailable."
    v, ch = vix["value"], vix.get("pct_change")
    chs = f" ({ch:+.1f}%)" if ch is not None else ""
    if v >= 20:
        state = "high -- option premiums are rich; buyers pay up and IV can crush"
    elif v <= 12:
        state = "low -- premiums are cheap, but moves may be small"
    else:
        state = "normal"
    return f"India VIX {v:.2f}{chs} -- {state}."


# ---------------------------------------------------------------
# News
# ---------------------------------------------------------------
def _score(title: str) -> int:
    t = title.lower()
    bull = sum(1 for p in BULLISH_PHRASES if p in t) + sum(1 for w in BULLISH_WORDS if _has_word(t, w))
    bear = sum(1 for p in BEARISH_PHRASES if p in t) + sum(1 for w in BEARISH_WORDS if _has_word(t, w))
    # "profit booking" can follow a rally; keep it mild rather than strongly bearish
    if "profit booking" in t:
        bear = max(0, bear - 1)
    return bull - bear


def get_news(limit_per_feed=6, timeout=8) -> list[dict]:
    """Headlines with a keyword/phrase score."""
    items = []
    seen_titles = set()
    for name, url in NEWS_FEEDS:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
            root = ET.fromstring(r.content)
            count = 0
            for node in root.iter("item"):
                raw_title = (node.findtext("title") or "").strip()
                title = _TAG.sub("", raw_title).strip()
                norm = title.lower()
                if not title or norm in seen_titles:
                    continue
                seen_titles.add(norm)
                items.append({"feed": name, "title": title, "score": _score(title)})
                count += 1
                if count >= limit_per_feed:
                    break
        except Exception:
            continue
    return items


def news_bias(items: list[dict]) -> tuple[int, str]:
    if not items:
        return 0, "News: no headlines fetched."
    total = sum(i["score"] for i in items)
    pos = sum(1 for i in items if i["score"] > 0)
    neg = sum(1 for i in items if i["score"] < 0)
    summary = f"News: {len(items)} headlines, {pos} positive / {neg} negative (net {total:+d})."
    if total >= 4 and pos >= 2:
        return 1, summary + " Tone leans positive."
    if total <= -4 and neg >= 2:
        return -1, summary + " Tone leans negative."
    return 0, summary + " Tone is mixed or inconclusive."


def top_headlines(items: list[dict], n=5) -> list[dict]:
    """The most strongly-worded headlines, positive or negative."""
    return sorted(items, key=lambda i: -abs(i["score"]))[:n]