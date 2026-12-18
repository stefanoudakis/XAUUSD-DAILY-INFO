import asyncio
import datetime as dt
import html
import json
import logging
import os
import re
import threading
import time
from typing import Literal

import feedparser
import requests
from flask import Flask
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ==========================================
# 0. LOGGING & CONFIGURATION
# ==========================================
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("xauusd-snipe-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
X_BEARER_TOKEN = os.getenv("X_BEARER_TOKEN", "").strip()

HEADERS = {"User-Agent": "Mozilla/5.0"}

RSS_FEEDS = [
    ("FXStreet News", "https://www.fxstreet.com/rss/news"),
    ("FXStreet Analysis", "https://www.fxstreet.com/rss/analysis"),
    ("ForexLive / investingLive", "https://www.forexlive.com/feed/news"),
]

GOLD_X_ACCOUNTS = [
    "@federalreserve", "@ECB", "@bankofengland",
    "@NickTimiraos", "@marcmakingsense", "@robin_j_brooks",
    "@PeterSchiff", "@PeterAGrant", "@KoosJansen", "@JavierBlas2",
    "@BloombergMarkets", "@Reuters",
]

GOLD_KEYWORDS = (
    "gold", "xau", "bullion", "fed", "fomc", "powell", "warsh", "cpi",
    "ppi", "pce", "nfp", "payroll", "yield", "treasury", "real yield",
    "dxy", "dollar", "rate hike", "rate cut", "interest rate", "inflation",
    "geopolit", "middle east", "iran", "israel", "china", "tariff",
    "safe-haven", "safe haven", "central bank", "boj", "ecb", "boe",
    "recession", "unemployment", "jobless", "gdp", "pmi", "ism",
)

_cache = {}
_processed_alerts = set()


def _esc(val) -> str:
    return html.escape(str(val or ""))


def cache_get(key: str, max_age_sec: int):
    item = _cache.get(key)
    if item and (time.time() - item["ts"]) < max_age_sec:
        return item["data"]
    return None


def cache_set(key: str, data):
    _cache[key] = {"ts": time.time(), "data": data}


# ==========================================
# 1. FLASK KEEP-ALIVE SERVER (RENDER FREE)
# ==========================================
flask_app = Flask(__name__)


@flask_app.route("/")
def health_check():
    return "XAUUSD Snipe Academy Bot is Live!", 200


def run_flask():
    port = int(os.environ.get("PORT", "10000"))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False)


# ==========================================
# 2. LIVE SPOT XAUUSD + INTERMARKET + CANDLES
# ==========================================
def fetch_tradingview_intermarket() -> dict:
    """Αντλεί live OANDA:XAUUSD, TVC:DXY, TVC:US10Y από TradingView Scanner."""
    cached = cache_get("tv_intermarket", 30)
    if cached:
        return cached

    data_out = {
        "xau_price": 0.0, "xau_high": 0.0, "xau_low": 0.0, "xau_open": 0.0,
        "xau_change_pct": 0.0, "xau_sma50": 0.0, "xau_sma200": 0.0,
        "tv_recommend": 0.0,
        "dxy_price": 0.0, "dxy_change_pct": 0.0,
        "us10y_yield": 0.0, "us10y_change_pct": 0.0,
    }
    payload = {
        "symbols": {"tickers": ["OANDA:XAUUSD", "TVC:DXY", "TVC:US10Y"]},
        "columns": [
            "close", "high", "low", "open", "change",
            "SMA50", "SMA200", "Recommend.All",
        ],
    }
    try:
        r = requests.post(
            "https://scanner.tradingview.com/global/scan",
            json=payload, headers=HEADERS, timeout=8,
        )
        r.raise_for_status()
        for row in r.json().get("data", []):
            sym = row.get("s")
            d = row.get("d", [])
            if sym == "OANDA:XAUUSD" and d[0]:
                data_out.update({
                    "xau_price": round(float(d[0]), 2),
                    "xau_high": round(float(d[1] or d[0]), 2),
                    "xau_low": round(float(d[2] or d[0]), 2),
                    "xau_open": round(float(d[3] or d[0]), 2),
                    "xau_change_pct": round(float(d[4] or 0.0), 2),
                    "xau_sma50": round(float(d[5] or 0.0), 2),
                    "xau_sma200": round(float(d[6] or 0.0), 2),
                    "tv_recommend": round(float(d[7] or 0.0), 2),
                })
            elif sym == "TVC:DXY" and d[0]:
                data_out["dxy_price"] = round(float(d[0]), 3)
                data_out["dxy_change_pct"] = round(float(d[4] or 0.0), 2)
            elif sym == "TVC:US10Y" and d[0]:
                data_out["us10y_yield"] = round(float(d[0]), 3)
                data_out["us10y_change_pct"] = round(float(d[4] or 0.0), 2)
        cache_set("tv_intermarket", data_out)
    except Exception as e:
        logger.warning(f"TradingView Scanner error: {e}")

    return data_out


def fetch_yahoo_candles(interval: str = "1h", rng: str = "10d", spot_price: float = 0.0) -> list:
    """
    Λαμβάνει OHLCV κεριά GC=F από Yahoo v8 Chart endpoint (χωρίς API key)
    και εφαρμόζει basis offset ώστε να ταυτίζονται με το Spot XAUUSD.
    """
    cache_key = f"yahoo_{interval}_{rng}"
    raw = cache_get(cache_key, 120 if interval == "1h" else 600)

    if raw is None:
        raw = []
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
            f"?range={rng}&interval={interval}"
        )
        try:
            r = requests.get(url, headers=HEADERS, timeout=10)
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            timestamps = res.get("timestamp", [])
            q = res["indicators"]["quote"][0]
            for i, ts in enumerate(timestamps):
                o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                v = q["volume"][i] if "volume" in q and q["volume"][i] is not None else 0
                if None in (o, h, l, c):
                    continue
                raw.append({
                    "ts": ts,
                    "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                    "v": float(v),
                })
            cache_set(cache_key, raw)
        except Exception as e:
            logger.warning(f"Yahoo v8 candles ({interval}) error: {e}")
            return []

    if not raw:
        return []

    offset = (spot_price - raw[-1]["c"]) if spot_price > 0 else 0.0
    return [
        {
            "ts": k["ts"],
            "o": round(k["o"] + offset, 2),
            "h": round(k["h"] + offset, 2),
            "l": round(k["l"] + offset, 2),
            "c": round(k["c"] + offset, 2),
            "v": k["v"],
        }
        for k in raw
    ]


# ==========================================
# 3. SNIPE ACADEMY TECHNICAL ENGINE
# ==========================================
def _sma(values: list, period: int) -> float:
    if len(values) < period:
        return round(sum(values) / max(len(values), 1), 2)
    return round(sum(values[-period:]) / period, 2)


def _find_swings(candles: list, lookback: int = 2):
    highs, lows = [], []
    for i in range(lookback, len(candles) - lookback):
        h, l = candles[i]["h"], candles[i]["l"]
        if all(h >= candles[j]["h"] for j in range(i - lookback, i + lookback + 1) if j != i):
            highs.append((i, h))
        if all(l <= candles[j]["l"] for j in range(i - lookback, i + lookback + 1) if j != i):
            lows.append((i, l))
    return highs, lows


def _cluster_sr_zones(swings: list, tolerance: float = 4.0) -> list:
    """Ομαδοποιεί swing points σε ζώνες S/R με μέτρηση επαφών (3-touch rule)."""
    zones = []
    for idx, price in sorted(swings, key=lambda x: x[1]):
        matched = False
        for z in zones:
            if abs(price - z["mid"]) <= tolerance:
                z["prices"].append(price)
                z["touches"] += 1
                z["last_idx"] = max(z["last_idx"], idx)
                z["mid"] = round(sum(z["prices"]) / len(z["prices"]), 2)
                z["low"] = round(min(z["prices"]) - 1.2, 2)
                z["high"] = round(max(z["prices"]) + 1.2, 2)
                matched = True
                break
        if not matched:
            zones.append({
                "mid": round(price, 2),
                "low": round(price - 1.2, 2),
                "high": round(price + 1.2, 2),
                "prices": [price],
                "touches": 1,
                "last_idx": idx,
            })
    zones.sort(key=lambda z: (z["touches"], z["last_idx"]), reverse=True)
    return [
        {
            "zone": f"${z['low']} - ${z['high']}",
            "mid": z["mid"], "low": z["low"], "high": z["high"],
            "touches": z["touches"],
            "breakout_risk": "HIGH (3+ touches)" if z["touches"] >= 3 else "NORMAL",
        }
        for z in zones[:6]
    ]


def _detect_supply_demand(candles: list, avg_range: float, avg_vol: float) -> dict:
    """Snipe 3.3: Indecision candle ακολουθούμενο από full-bodied impulse candle."""
    supply_zones, demand_zones = [], []
    n = len(candles)
    for i in range(max(1, n - 80), n - 1):
        c1, c2 = candles[i], candles[i + 1]
        r1 = max(c1["h"] - c1["l"], 0.01)
        b1 = abs(c1["c"] - c1["o"])
        r2 = max(c2["h"] - c2["l"], 0.01)
        b2 = abs(c2["c"] - c2["o"])

        if not ((b1 / r1) <= 0.38 and (b2 / r2) >= 0.62 and r2 >= avg_range * 1.15):
            continue

        retests, broken = 0, False
        is_bull = c2["c"] > c2["o"]
        for k in range(i + 2, n):
            ck = candles[k]
            if (is_bull and ck["c"] < c1["l"]) or (not is_bull and ck["c"] > c1["h"]):
                broken = True
                break
            if ck["l"] <= c1["h"] and ck["h"] >= c1["l"]:
                retests += 1
        if broken:
            continue

        quality = "FRESH" if retests == 0 else ("MEDIUM" if retests == 1 else "HIGH_RISK")
        vol_ok = ((c1["v"] + c2["v"]) / 2 >= avg_vol * 1.1) if avg_vol > 0 else False
        zone = {
            "low": round(c1["l"], 2), "high": round(c1["h"], 2),
            "quality": quality, "retests": retests, "volume_confluence": vol_ok,
        }
        (demand_zones if is_bull else supply_zones).append(zone)

    return {
        "demand_zones": sorted(demand_zones, key=lambda z: z["high"], reverse=True)[:3],
        "supply_zones": sorted(supply_zones, key=lambda z: z["low"])[:3],
    }


def _detect_candlestick_patterns(candles: list) -> list:
    """Snipe Κεφάλαιο 5: Μοτίβα στο τελευταίο κλεισμένο κερί (-2)."""
    if len(candles) < 3:
        return []
    prev_c, last_c = candles[-3], candles[-2]
    patterns = []

    def metrics(c):
        rng = max(c["h"] - c["l"], 0.01)
        body = abs(c["c"] - c["o"])
        upper = c["h"] - max(c["o"], c["c"])
        lower = min(c["o"], c["c"]) - c["l"]
        return rng, body, upper, lower, (c["c"] >= c["o"])

    rng, body, upper, lower, bull = metrics(last_c)
    p_rng, p_body, _, _, p_bull = metrics(prev_c)

    if body / rng <= 0.12:
        if lower >= rng * 0.6:
            patterns.append("Dragonfly Doji (Bullish Rejection)")
        elif upper >= rng * 0.6:
            patterns.append("Gravestone Doji (Bearish Rejection)")
        else:
            patterns.append("Long-Legged Doji (Indecision)")
    elif body / rng <= 0.35:
        if lower >= body * 2.0 and upper <= body * 0.8:
            patterns.append("Hammer / Hanging Man (Lower Wick Rejection)")
        elif upper >= body * 2.0 and lower <= body * 0.8:
            patterns.append("Shooting Star / Inverted Hammer (Upper Wick Rejection)")
        elif p_body / p_rng <= 0.35:
            patterns.append("Spinning Tops / Twins (Indecision)")

    if bull and not p_bull and last_c["c"] > prev_c["o"] and last_c["o"] <= prev_c["c"]:
        patterns.append("Bullish Engulfing")
    elif not bull and p_bull and last_c["c"] < prev_c["o"] and last_c["o"] >= prev_c["c"]:
        patterns.append("Bearish Engulfing")

    return patterns or ["None (Standard Candle)"]


def _detect_manipulation(candles: list, sr_zones: list) -> list:
    """Snipe Κεφάλαιο 4: Compression, Fakeout & Quasimodo."""
    signals = []
    if len(candles) < 15:
        return signals

    recent = candles[-12:-1]
    last_closed = candles[-2]
    ranges = [c["h"] - c["l"] for c in recent]
    if sum(ranges[-4:]) / 4 < (sum(ranges[:4]) / 4) * 0.7:
        signals.append("Compression detected (order buildup ahead of catalyst)")

    prev_high = max(c["h"] for c in candles[-15:-4])
    prev_low = min(c["l"] for c in candles[-15:-4])
    for z in sr_zones:
        if any(c["h"] > z["high"] for c in candles[-6:-2]) and last_closed["c"] < z["high"]:
            label = "Quasimodo" if last_closed["l"] < prev_low else "Fakeout"
            signals.append(f"Bearish {label} around ${z['mid']}")
            break
        if any(c["l"] < z["low"] for c in candles[-6:-2]) and last_closed["c"] > z["low"]:
            label = "Quasimodo" if last_closed["h"] > prev_high else "Fakeout"
            signals.append(f"Bullish {label} around ${z['mid']}")
            break
    return signals or ["No clear manipulation pattern on 1H"]


def _current_session_info() -> str:
    h = dt.datetime.now(dt.timezone.utc).hour
    if 7 <= h < 12:
        return f"London Session ({h:02d}:00 UTC) - Υψηλό momentum"
    if 12 <= h < 16:
        return f"London/NY Overlap ({h:02d}:00 UTC) - Μέγιστος όγκος"
    if 16 <= h < 21:
        return f"New York Session ({h:02d}:00 UTC) - Εστίαση σε USD volume"
    return f"Asian / Low-Volume Session ({h:02d}:00 UTC) - Αυξημένος κίνδυνος fakeout"


def analyze_snipe_technicals(market_data: dict) -> dict:
    spot = market_data["xau_price"]
    h1 = fetch_yahoo_candles("1h", "10d", spot)
    d1 = fetch_yahoo_candles("1d", "1mo", spot)

    if len(h1) < 30:
        return {"error": "Insufficient 1H candles", "spot": spot}

    # Αν το TradingView δεν επέστρεψε spot, χρησιμοποιούμε το τελευταίο Yahoo close
    if spot <= 0:
        spot = h1[-1]["c"]
        market_data["xau_price"] = spot

    closes = [c["c"] for c in h1]
    avg_range = sum(c["h"] - c["l"] for c in h1[-25:]) / 25
    vols = [c["v"] for c in h1[-25:] if c["v"] > 0]
    avg_vol = sum(vols) / len(vols) if vols else 0.0

    sma15, sma50, sma200 = _sma(closes, 15), _sma(closes, 50), _sma(closes, 200)
    prev15, prev50 = _sma(closes[:-1], 15), _sma(closes[:-1], 50)
    ma_cross = "NONE"
    if prev15 <= prev50 and sma15 > sma50:
        ma_cross = "BULLISH 15/50 CROSS"
    elif prev15 >= prev50 and sma15 < sma50:
        ma_cross = "BEARISH 15/50 CROSS"

    s_highs, s_lows = _find_swings(h1[-100:], lookback=2)
    last_h = [p for _, p in s_highs[-2:]]
    last_l = [p for _, p in s_lows[-2:]]
    structure = "SIDEWAYS RANGE"
    if len(last_h) == 2 and len(last_l) == 2:
        if last_h[1] > last_h[0] and last_l[1] > last_l[0]:
            structure = "UPTREND (HH/HL)"
        elif last_h[1] < last_h[0] and last_l[1] < last_l[0]:
            structure = "DOWNTREND (LH/LL)"

    last3 = h1[-4:-1]
    bull_count = sum(1 for c in last3 if c["c"] > c["o"])
    avg_body3 = sum(abs(c["c"] - c["o"]) for c in last3) / 3
    vol_ratio = round(last3[-1]["v"] / avg_vol, 2) if avg_vol > 0 else 1.0
    if avg_body3 >= avg_range * 0.65 and bull_count in (0, 3):
        momentum = "STRONG BULLISH" if bull_count == 3 else "STRONG BEARISH"
    elif abs(spot - sma50) < avg_range * 0.6:
        momentum = "WEAK / INDECISIVE"
    else:
        momentum = "HEALTHY / MODERATE"

    hi_win = max(c["h"] for c in h1[-60:])
    lo_win = min(c["l"] for c in h1[-60:])
    pos_pct = (spot - lo_win) / max(hi_win - lo_win, 1.0)
    if structure == "UPTREND (HH/HL)":
        phase = "RE-ACCUMULATION" if pos_pct < 0.78 else "DISTRIBUTION RISK"
    elif structure == "DOWNTREND (LH/LL)":
        phase = "RE-DISTRIBUTION" if pos_pct > 0.22 else "ACCUMULATION RISK"
    else:
        phase = "ACCUMULATION" if pos_pct < 0.4 else ("DISTRIBUTION" if pos_pct > 0.6 else "RANGE CONSOLIDATION")

    sr_zones = _cluster_sr_zones(s_highs + s_lows, tolerance=max(3.5, avg_range * 0.35))
    sd = _detect_supply_demand(h1, avg_range, avg_vol)

    if len(d1) >= 2:
        pdh, pdl, pdc = d1[-2]["h"], d1[-2]["l"], d1[-2]["c"]
    else:
        pdh, pdl, pdc = market_data["xau_high"], market_data["xau_low"], spot
    pivot = round((pdh + pdl + pdc) / 3, 2)

    return {
        "spot": spot,
        "session": _current_session_info(),
        "structure_1h": structure,
        "market_phase": phase,
        "momentum": momentum,
        "volume_ratio": vol_ratio,
        "avg_hourly_range": round(avg_range, 2),
        "sma15": sma15, "sma50": sma50, "sma200": sma200,
        "ma_cross": ma_cross,
        "sr_zones": sr_zones,
        "demand_zones": sd["demand_zones"],
        "supply_zones": sd["supply_zones"],
        "candlestick_patterns_1h": _detect_candlestick_patterns(h1),
        "manipulation_signals": _detect_manipulation(h1, sr_zones),
        "daily_levels": {
            "PDH": round(pdh, 2), "PDL": round(pdl, 2), "P": pivot,
            "R1": round(2 * pivot - pdl, 2), "R2": round(pivot + (pdh - pdl), 2),
            "S1": round(2 * pivot - pdh, 2), "S2": round(pivot - (pdh - pdl), 2),
        },
    }


# ==========================================
# 4. FOREX FACTORY + SHOWMYTRADES CALENDAR
# ==========================================
def fetch_economic_calendar() -> list:
    """
    Συνδυάζει ShowMyTrades public API (με actual values) και το εβδομαδιαίο JSON
    του Forex Factory (cached 30m ώστε να τηρείται το όριο 2 req / 5 min / IP).
    """
    cached = cache_get("econ_calendar", 600)
    if cached is not None:
        return cached

    events = []
    try:
        smt_url = (
            "https://showmytrades.com/api/public/calendar/v1"
            "?currency=USD,EUR,GBP,JPY,CNY&impact=high,medium&days=1"
        )
        r = requests.get(smt_url, headers=HEADERS, timeout=8)
        if r.status_code == 200:
            payload = r.json()
            raw_list = payload.get("events", payload if isinstance(payload, list) else [])
            for ev in raw_list:
                events.append({
                    "currency": ev.get("currency", ""),
                    "impact": str(ev.get("impact", "")).upper(),
                    "title": ev.get("title", ""),
                    "time": ev.get("time", ""),
                    "actual": ev.get("actual") or "Pending",
                    "forecast": ev.get("forecast") or "-",
                    "previous": ev.get("previous") or "-",
                    "source": "ShowMyTrades",
                })
    except Exception as e:
        logger.warning(f"ShowMyTrades API error: {e}")

    ff_events = cache_get("ff_raw_week", 1800)
    if ff_events is None:
        try:
            r = requests.get(
                "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                headers=HEADERS, timeout=8,
            )
            if r.status_code == 200 and r.text.strip().startswith("["):
                ff_events = r.json()
                cache_set("ff_raw_week", ff_events)
            else:
                ff_events = []
        except Exception as e:
            logger.warning(f"Forex Factory JSON error: {e}")
            ff_events = []

    today_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    seen_titles = {e["title"].lower() for e in events}
    for ev in ff_events:
        if ev.get("country") not in ("USD", "EUR", "GBP", "JPY", "CNY"):
            continue
        if ev.get("impact") not in ("High", "Medium"):
            continue
        if str(ev.get("date", ""))[:10] != today_str:
            continue
        title = ev.get("title", "")
        if title.lower() in seen_titles:
            continue
        events.append({
            "currency": ev.get("country", ""),
            "impact": ev.get("impact", "").upper(),
            "title": title,
            "time": ev.get("date", ""),
            "actual": ev.get("actual") or "Pending",
            "forecast": ev.get("forecast") or "-",
            "previous": ev.get("previous") or "-",
            "source": "ForexFactory",
        })

    cache_set("econ_calendar", events)
    return events


# ==========================================
# 5. GOLD-ONLY RSS HEADLINES & OPTIONAL X API
# ==========================================
def fetch_gold_headlines_and_tweets(limit: int = 12) -> list:
    cached = cache_get("gold_headlines", 300)
    if cached is not None:
        return cached[:limit]

    items = []
    if X_BEARER_TOKEN:
        try:
            query = "(XAUUSD OR gold OR Powell OR FOMC OR \"real yields\") -is:retweet lang:en"
            r = requests.get(
                "https://api.twitter.com/2/tweets/search/recent",
                params={"query": query, "max_results": 10, "tweet.fields": "created_at"},
                headers={"Authorization": f"Bearer {X_BEARER_TOKEN}"},
                timeout=8,
            )
            if r.status_code == 200:
                for tw in r.json().get("data", []):
                    items.append({
                        "source": "X API",
                        "title": tw.get("text", "")[:220],
                        "published": tw.get("created_at", ""),
                    })
        except Exception as e:
            logger.warning(f"X API error: {e}")

    for src_name, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:25]:
                title = entry.get("title", "")
                summary = re.sub(r"<[^>]+>", "", entry.get("summary", ""))[:180]
                if any(kw in f"{title} {summary}".lower() for kw in GOLD_KEYWORDS):
                    items.append({
                        "source": src_name,
                        "title": title.strip(),
                        "published": entry.get("published", ""),
                    })
        except Exception as e:
            logger.warning(f"RSS error ({src_name}): {e}")

    cache_set("gold_headlines", items)
    return items[:limit]


# ==========================================
# 6. GEMINI 2.5 FLASH DEEP ANALYSIS ENGINE
# ==========================================
class TradePlan(BaseModel):
    direction: Literal["BUY", "SELL"]
    entry_zone: str = Field(description="Ζώνη εισόδου σε $ βάσει Snipe S&D ή S/R retest")
    stop_loss: str = Field(description="Σφιχτό SL 5-10 pips / λίγα $ εκτός ζώνης")
    rationale: str = Field(description="Αιτιολόγηση βάσει Snipe Academy (1 πρόταση)")


class GoldDeepReport(BaseModel):
    bias: Literal["BULLISH", "BEARISH", "NEUTRAL"]
    conviction: Literal["HIGH", "MEDIUM", "LOW"]
    fed_stance: Literal["HAWKISH", "DOVISH", "NEUTRAL"]
    intermarket_summary: str = Field(description="Σχέση XAUUSD με DXY & US10Y (1-2 προτάσεις)")
    deep_fundamental_thesis: str = Field(description="Βαθιά ανάλυση 3-4 προτάσεων: Forex Factory, yields, headlines")
    key_catalysts: str = Field(description="Τα 1-2 βασικά events/headlines της ημέρας")
    dominance_winner: Literal["BUYERS", "SELLERS", "BALANCED"]
    dominance_percentage: int = Field(ge=50, le=100)
    dominance_reason: str = Field(description="Γιατί υπερισχύουν Buyers ή Sellers")
    buy_setup: TradePlan
    sell_setup: TradePlan
    single_daily_tp: str = Field(description="ΕΝΑ ενιαίο ημερήσιο TP ($)")
    daily_tp_reason: str = Field(description="Αιτιολογία επιλογής αυτού του μοναδικού TP")
    invalidation: str = Field(description="Τι ακυρώνει το ημερήσιο bias/setup")


def _build_fallback_report(market: dict, tech: dict, reason: str) -> GoldDeepReport:
    spot = market["xau_price"]
    dl = tech.get("daily_levels", {
        "PDH": spot + 15, "PDL": spot - 15, "P": spot,
        "R1": spot + 10, "S1": spot - 10,
    })
    winner = "BUYERS" if market["xau_change_pct"] > 0.25 else ("SELLERS" if market["xau_change_pct"] < -0.25 else "BALANCED")
    return GoldDeepReport(
        bias="BULLISH" if winner == "BUYERS" else ("BEARISH" if winner == "SELLERS" else "NEUTRAL"),
        conviction="LOW",
        fed_stance="NEUTRAL",
        intermarket_summary=f"DXY: {market['dxy_price']} ({market['dxy_change_pct']}%) | US10Y: {market['us10y_yield']}% ({market['us10y_change_pct']}%)",
        deep_fundamental_thesis=f"Fallback ανάλυση ({reason}). Ελέγξτε ότι το GEMINI_API_KEY είναι σωστό στο Render.",
        key_catalysts="Αναμονή επιβεβαίωσης από τα σημερινά USD νέα.",
        dominance_winner=winner,
        dominance_percentage=55,
        dominance_reason=f"Βάσει live μεταβολής {market['xau_change_pct']}% και δομής {tech.get('structure_1h', 'N/A')}.",
        buy_setup=TradePlan(direction="BUY", entry_zone=f"${round(dl['S1'], 2)}", stop_loss=f"${round(dl['S1'] - 4.0, 2)}", rationale="Επαναφορά σε S1/Demand ζώνη."),
        sell_setup=TradePlan(direction="SELL", entry_zone=f"${round(dl['R1'], 2)}", stop_loss=f"${round(dl['R1'] + 4.0, 2)}", rationale="Απόρριψη σε R1/Supply ζώνη."),
        single_daily_tp=f"${round(dl['P'], 2)}",
        daily_tp_reason="Κεντρικό Daily Pivot ως ουδέτερος ημερήσιος στόχος.",
        invalidation=f"Καθαρό κλείσιμο εκτός PDH (${dl['PDH']}) ή PDL (${dl['PDL']}).",
    )


def run_gemini_deep_analysis(market: dict, tech: dict, events: list, headlines: list) -> GoldDeepReport:
    if not GEMINI_API_KEY:
        return _build_fallback_report(market, tech, "Λείπει το GEMINI_API_KEY")

    prompt = f"""
Είσαι Institutional Precious Metals Strategist & Snipe Academy Price Action Expert.
Απάντησε ΑΠΟΚΛΕΙΣΤΙΚΑ στα ΕΛΛΗΝΙΚΑ, ακολουθώντας αυστηρά το JSON schema.

LIVE MARKET DATA (TradingView Spot XAUUSD):
{json.dumps(market, ensure_ascii=False)}

SNIPE ACADEMY TECHNICAL SNAPSHOT (1H & Daily Basis-Aligned):
{json.dumps(tech, ensure_ascii=False)}

ECONOMIC CALENDAR (Forex Factory & ShowMyTrades - Σήμερα):
{json.dumps(events[:12], ensure_ascii=False)}

GOLD / FED / MACRO HEADLINES (FXStreet, ForexLive/investingLive, optional X):
{json.dumps(headlines[:12], ensure_ascii=False)}

ΟΔΗΓΙΕΣ:
1. Σύνδεσε DXY, US10Y, Fed expectations, actual vs forecast και headlines σε βαθιά θεμελιώδη ανάλυση.
2. Εφάρμοσε Snipe Academy: HH/HL ή LH/LL, τάση (Strong/Healthy/Weak), φρέσκες vs ριψοκίνδυνες S&D ζώνες, 3-touch breakout rule, Fakeout/Quasimodo/Compression, candlesticks και όγκο/session.
3. Πες ξεκάθαρα ποιοι υπερισχύουν (BUYERS ή SELLERS), το ποσοστό κυριαρχίας και το γιατί.
4. Δώσε πιθανό BUY setup ΚΑΙ SELL setup με σφιχτό SL εκτός ζώνης.
5. Όρισε ΕΝΑ ΜΟΝΟ ενιαίο ημερήσιο Take Profit (`single_daily_tp`) στο πιο λογικό ημερήσιο στόχο ρευστότητας.
"""
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=GoldDeepReport,
                temperature=0.2,
            ),
        )
        raw_text = re.sub(r"^```json\s*|\s*```$", "", (resp.text or "").strip(), flags=re.IGNORECASE)
        return GoldDeepReport.model_validate_json(raw_text)
    except Exception as e:
        logger.error(f"Gemini error: {e}")
        return _build_fallback_report(market, tech, f"Gemini error: {str(e)[:80]}")


# ==========================================
# 7. COLLECTOR & FORMATTERS (SAFE HTML)
# ==========================================
def collect_full_snapshot():
    market = fetch_tradingview_intermarket()
    tech = analyze_snipe_technicals(market)
    events = fetch_economic_calendar()
    headlines = fetch_gold_headlines_and_tweets(12)
    report = run_gemini_deep_analysis(market, tech, events, headlines)
    return market, tech, events, headlines, report


def _bias_emoji(b: str) -> str:
    return "🟢 BULLISH" if b == "BULLISH" else ("🔴 BEARISH" if b == "BEARISH" else "⚪ NEUTRAL")


def format_bias(market: dict, r: GoldDeepReport) -> str:
    return (
        f"<b>🏛️ DEEP FUNDAMENTAL BIAS (XAUUSD)</b>\n"
        f"<b>Spot Price:</b> ${market['xau_price']} ({market['xau_change_pct']}%)\n"
        f"<b>Bias:</b> {_bias_emoji(r.bias)} | <b>Conviction:</b> {r.conviction}\n"
        f"<b>Fed Stance:</b> {r.fed_stance}\n\n"
        f"<b>🌐 Intermarket Pulse</b>\n"
        f"• DXY: {market['dxy_price']} ({market['dxy_change_pct']}%)\n"
        f"• US10Y: {market['us10y_yield']}% ({market['us10y_change_pct']}%)\n"
        f"<i>{_esc(r.intermarket_summary)}</i>\n\n"
        f"<b>📖 Deep Thesis</b>\n{_esc(r.deep_fundamental_thesis)}\n\n"
        f"<b>⚡ Key Catalysts:</b> {_esc(r.key_catalysts)}\n"
        f"<b>⚠️ Invalidation:</b> {_esc(r.invalidation)}"
    )


def format_power(market: dict, tech: dict, r: GoldDeepReport) -> str:
    icon = "🟢 BUYERS" if r.dominance_winner == "BUYERS" else ("🔴 SELLERS" if r.dominance_winner == "SELLERS" else "⚖️ BALANCED")
    return (
        f"<b>⚔️ BUYERS vs SELLERS (WHO CONTROLS XAUUSD)</b>\n"
        f"<b>Κυρίαρχοι:</b> {icon} ({r.dominance_percentage}%)\n"
        f"<b>Γιατί:</b> {_esc(r.dominance_reason)}\n\n"
        f"<b>📊 Snipe Structure & Momentum</b>\n"
        f"• Session: {_esc(tech.get('session', 'N/A'))}\n"
        f"• 1H Structure: {_esc(tech.get('structure_1h', 'N/A'))}\n"
        f"• Phase: {_esc(tech.get('market_phase', 'N/A'))}\n"
        f"• Momentum: {_esc(tech.get('momentum', 'N/A'))} (Vol x{tech.get('volume_ratio', 1.0)})\n"
        f"• Candlesticks (1H): {_esc(', '.join(tech.get('candlestick_patterns_1h', [])))}\n"
        f"• Manipulation: {_esc(', '.join(tech.get('manipulation_signals', [])))}"
    )


def format_setup(market: dict, tech: dict, r: GoldDeepReport) -> str:
    dl = tech.get("daily_levels", {})
    dem = "\n".join(
        f"  • ${z['low']}-${z['high']} [{z['quality']}{' + VOL' if z['volume_confluence'] else ''}]"
        for z in tech.get("demand_zones", [])
    ) or "  • Καμία καθαρή 1H Demand"
    sup = "\n".join(
        f"  • ${z['low']}-${z['high']} [{z['quality']}{' + VOL' if z['volume_confluence'] else ''}]"
        for z in tech.get("supply_zones", [])
    ) or "  • Καμία καθαρή 1H Supply"

    return (
        f"<b>🎯 SNIPE ACADEMY DAILY SETUP (XAUUSD @ ${market['xau_price']})</b>\n"
        f"<b>Bias:</b> {_bias_emoji(r.bias)} | <b>MA Cross:</b> {_esc(tech.get('ma_cross', 'NONE'))}\n\n"
        f"<b>🟢 BUY SCENARIO</b>\n"
        f"• Entry: {_esc(r.buy_setup.entry_zone)}\n"
        f"• SL: {_esc(r.buy_setup.stop_loss)}\n"
        f"• <i>{_esc(r.buy_setup.rationale)}</i>\n\n"
        f"<b>🔴 SELL SCENARIO</b>\n"
        f"• Entry: {_esc(r.sell_setup.entry_zone)}\n"
        f"• SL: {_esc(r.sell_setup.stop_loss)}\n"
        f"• <i>{_esc(r.sell_setup.rationale)}</i>\n\n"
        f"<b>🏁 SINGLE DAILY TP:</b> <code>{_esc(r.single_daily_tp)}</code>\n"
        f"<i>{_esc(r.daily_tp_reason)}</i>\n\n"
        f"<b>🧱 Demand Zones (1H):</b>\n{dem}\n"
        f"<b>🛡️ Supply Zones (1H):</b>\n{sup}\n"
        f"<b>Daily Levels:</b> PDH ${dl.get('PDH')} | P ${dl.get('P')} | PDL ${dl.get('PDL')}"
    )


# ==========================================
# 8. TELEGRAM COMMANDS & AUTO ALERTS
# ==========================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = (
        "<b>🏛️ XAUUSD SNIPE ACADEMY & DEEP MACRO BOT</b>\n\n"
        "• /full — Ολόκληρη ημερήσια αναφορά (Bias + Power + Setup)\n"
        "• /bias — Deep Fundamental & Intermarket Bias\n"
        "• /power — Ποιοι υπερισχύουν (Buyers vs Sellers) & γιατί\n"
        "• /setup — Buy/Sell Entries, SL & 1 Daily TP (Snipe Academy)\n"
        "• /news — Σημερινό ημερολόγιο Forex Factory / ShowMyTrades\n"
        "• /tweets — Τελευταία Gold/Fed Headlines & Key X Accounts"
    )
    await update.message.reply_text(txt, parse_mode="HTML")


async def bias_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Deep fundamental ανάλυση XAUUSD...</i>", parse_mode="HTML")
    market, _, _, _, report = await asyncio.get_running_loop().run_in_executor(None, collect_full_snapshot)
    await update.message.reply_text(format_bias(market, report), parse_mode="HTML")


async def power_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Έλεγχος κυριαρχίας Buyers vs Sellers...</i>", parse_mode="HTML")
    market, tech, _, _, report = await asyncio.get_running_loop().run_in_executor(None, collect_full_snapshot)
    await update.message.reply_text(format_power(market, tech, report), parse_mode="HTML")


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Υπολογισμός Snipe S&D, Entries, SL & Daily TP...</i>", parse_mode="HTML")
    market, tech, _, _, report = await asyncio.get_running_loop().run_in_executor(None, collect_full_snapshot)
    await update.message.reply_text(format_setup(market, tech, report), parse_mode="HTML")


async def full_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🧠 <i>Εκτέλεση πλήρους Deep + Snipe Academy αναφοράς...</i>", parse_mode="HTML")
    market, tech, _, _, report = await asyncio.get_running_loop().run_in_executor(None, collect_full_snapshot)
    await update.message.reply_text(format_bias(market, report), parse_mode="HTML")
    await update.message.reply_text(format_power(market, tech, report), parse_mode="HTML")
    await update.message.reply_text(format_setup(market, tech, report), parse_mode="HTML")


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    events = await asyncio.get_running_loop().run_in_executor(None, fetch_economic_calendar)
    if not events:
        await update.message.reply_text("ℹ️ Δεν υπάρχουν High/Medium events για σήμερα.")
        return
    lines = ["<b>📅 FOREX FACTORY / CALENDAR (TODAY)</b>\n"]
    for ev in events[:12]:
        dot = "🔴" if ev["impact"] == "HIGH" else "🟠"
        lines.append(
            f"{dot} <b>[{_esc(ev['currency'])}] {_esc(ev['title'])}</b>\n"
            f"   Act: <code>{_esc(ev['actual'])}</code> | Fcst: <code>{_esc(ev['forecast'])}</code> | Prev: <code>{_esc(ev['previous'])}</code>"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def tweets_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items = await asyncio.get_running_loop().run_in_executor(None, fetch_gold_headlines_and_tweets, 10)
    lines = ["<b>🐦 GOLD-MOVING HEADLINES & X WATCHLIST</b>\n"]
    if items:
        for it in items:
            lines.append(f"• <b>[{_esc(it['source'])}]</b> {_esc(it['title'])}")
    else:
        lines.append("ℹ️ Δεν βρέθηκαν νέα gold-specific headlines αυτή τη στιγμή.")
    lines.append("\n<b>Key X Accounts:</b> " + ", ".join(GOLD_X_ACCOUNTS[:8]))
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def auto_news_alert_job(context: ContextTypes.DEFAULT_TYPE):
    if not TELEGRAM_CHAT_ID:
        return
    loop = asyncio.get_running_loop()
    events = await loop.run_in_executor(None, fetch_economic_calendar)
    new_releases = [
        ev for ev in events
        if ev["impact"] == "HIGH" and ev["actual"] not in ("Pending", "", "-")
        and f"{ev['currency']}_{ev['title']}_{ev['actual']}" not in _processed_alerts
    ]
    if not new_releases:
        return

    for ev in new_releases:
        _processed_alerts.add(f"{ev['currency']}_{ev['title']}_{ev['actual']}")

    market, tech, _, _, report = await loop.run_in_executor(None, collect_full_snapshot)
    header = "<b>🚨 HIGH-IMPACT RELEASE AFFECTING XAUUSD</b>\n" + "\n".join(
        f"• [{_esc(e['currency'])}] {_esc(e['title'])}: <b>{_esc(e['actual'])}</b> (Fcst {_esc(e['forecast'])})"
        for e in new_releases
    )
    await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=header, parse_mode="HTML")
    await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=format_bias(market, report), parse_mode="HTML")
    await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=format_setup(market, tech, report), parse_mode="HTML")


# ==========================================
# 9. STARTUP
# ==========================================
def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("Λείπει το TELEGRAM_BOT_TOKEN από τα Environment Variables!")

    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "help"], start_command))
    app.add_handler(CommandHandler("bias", bias_command))
    app.add_handler(CommandHandler("power", power_command))
    app.add_handler(CommandHandler("setup", setup_command))
    app.add_handler(CommandHandler("full", full_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("tweets", tweets_command))

    app.job_queue.run_repeating(auto_news_alert_job, interval=180, first=20)

    logger.info("🚀 XAUUSD Snipe Academy & Deep Macro Bot started.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
