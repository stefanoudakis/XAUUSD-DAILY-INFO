import os
import time
import threading
from datetime import datetime, timedelta
import pytz
import requests
import yfinance as yf
import pandas as pd
import numpy as np
from flask import Flask

# ==========================================
# 1. ΡΥΘΜΙΣΕΙΣ & ENVIRONMENT VARIABLES
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "ΒΑΛΕ_ΤΟ_TOKEN_ΣΟΥ")
CHAT_ID = os.getenv("CHAT_ID", "ΒΑΛΕ_ΤΟ_CHAT_ID_ΣΟΥ")

# FTMO Account State
CURRENT_BALANCE = 97000.0
TARGET_BREAKEVEN = 100000.0
MAX_SL_PIPS = 50.0  # 50 pips = $5.00 κίνηση στον χρυσό
MIN_SL_PIPS = 35.0  # Ελάχιστο SL για αποφυγή θορύβου

ATHENS_TZ = pytz.timezone("Europe/Athens")
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

app = Flask(__name__)

# ==========================================
# 2. TELEGRAM HELPER
# ==========================================
def send_telegram_message(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Telegram Error: {e}")

# ==========================================
# 3. FTMO NEWS & SESSION FILTERS
# ==========================================
def is_valid_session():
    """Επιτρέπει trades ΜΟΝΟ σε London Open (09:00-11:30) & NY Open (15:00-18:00) ώρα Ελλάδος."""
    now = datetime.now(ATHENS_TZ)
    if now.weekday() >= 5:  # Σαββατοκύριακο
        return False, "Weekend"
    
    t = now.time()
    london_start = datetime.strptime("09:00", "%H:%M").time()
    london_end = datetime.strptime("11:30", "%H:%M").time()
    ny_start = datetime.strptime("15:00", "%H:%M").time()
    ny_end = datetime.strptime("18:00", "%H:%M").time()

    if london_start <= t <= london_end:
        return True, "London Open (High Momentum)"
    if ny_start <= t <= ny_end:
        return True, "New York Open (High Momentum)"
    return False, "Off-Session"

def check_high_impact_usd_news():
    """Ελέγχει το Forex Factory για High-Impact USD νέα ±15 λεπτά (FTMO Rule & Compression)."""
    try:
        res = requests.get(FF_CALENDAR_URL, timeout=10)
        events = res.json()
        now_utc = datetime.now(pytz.utc)

        for event in events:
            if event.get("country") == "USD" and event.get("impact") == "High":
                event_time = datetime.fromisoformat(event["date"]).astimezone(pytz.utc)
                diff_minutes = (event_time - now_utc).total_seconds() / 60.0
                if -15 <= diff_minutes <= 15:
                    return True, event.get("title", "USD High Impact News"), round(diff_minutes)
        return False, None, None
    except Exception as e:
        print(f"News Fetch Error: {e}")
        return False, None, None

# ==========================================
# 4. ΔΕΔΟΜΕΝΑ ΧΡΥΣΟΥ & SNIPE ACADEMY LOGIC
# ==========================================
def get_gold_data():
    """Λαμβάνει δεδομένα 15m για XAUUSD (GC=F ή XAUUSD=X μέσω yfinance)."""
    df = yf.download("GC=F", period="5d", interval="15m", progress=False)
    if df.empty:
        df = yf.download("XAUUSD=X", period="5d", interval="15m", progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.dropna(inplace=True)
    return df

def calculate_lot_size(balance, sl_pips):
    """0.5% ρίσκο μέχρι τα $100k, 1.0% πάνω από τα $100k."""
    risk_pct = 0.005 if balance < TARGET_BREAKEVEN else 0.01
    risk_usd = balance * risk_pct
    # Στον χρυσό (XAUUSD): 1.00 lot = $10 ανά pip (0.10 κίνηση τιμής)
    lot_size = risk_usd / (sl_pips * 10.0)
    return round(lot_size, 2), round(risk_usd, 2), risk_pct * 100

def detect_a_plus_setup(df):
    """
    Αναζητά A+ Setup βάσει Snipe Academy:
    1. Fresh Supply/Demand Zone (Indecision candle -> Strong Momentum candle)
    2. Unmitigated (η τιμή δεν έχει ξαναπατήσει τη ζώνη)
    3. Liquidity Sweep / Fakeout + Confirmation Candle (Engulfing / Pinbar) στο Retest
    """
    if len(df) < 40:
        return None

    df["body"] = abs(df["Close"] - df["Open"])
    df["range"] = df["High"] - df["Low"]
    df["avg_body"] = df["body"].rolling(20).mean()

    current = df.iloc[-2]  # Τελευταίο κλεισμένο κερί επιβεβαίωσης
    prev = df.iloc[-3]     # Προηγούμενο κερί (retest)

    # Σάρωση των τελευταίων 30 κεριών για Fresh S&D Zone
    for i in range(len(df) - 25, len(df) - 5):
        indecision = df.iloc[i]
        impulse = df.iloc[i + 1]

        # Κριτήριο 1: Indecision candle (μικρό σώμα < 40% του range)
        if indecision["range"] == 0 or (indecision["body"] / indecision["range"]) > 0.40:
            continue

        # Κριτήριο 2: Strong Momentum candle (> 1.8x του μέσου όρου)
        if impulse["body"] < (impulse["avg_body"] * 1.8):
            continue

        # --- BULLISH DEMAND ZONE (BUY) ---
        if impulse["Close"] > impulse["Open"]:
            zone_top = max(indecision["Open"], indecision["Close"])
            zone_bottom = indecision["Low"]

            # Έλεγχος αν η ζώνη έμεινε ανέγγιχτη (Fresh) μέχρι το retest
            between = df.iloc[i + 2 : -3]
            if not between.empty and between["Low"].min() <= zone_top:
                continue

            # Έλεγχος Retest & Fakeout (σκούπισμα χαμηλού)
            touched_zone = prev["Low"] <= zone_top and prev["Low"] >= (zone_bottom - 1.5)
            
            # Κριτήριο 3: Bullish Engulfing ή Hammer επιβεβαίωση
            is_bullish_engulfing = (
                current["Close"] > current["Open"] and
                current["Close"] > prev["High"] and
                current["body"] > prev["body"]
            )
            lower_wick = min(current["Open"], current["Close"]) - current["Low"]
            is_hammer = lower_wick > (current["body"] * 2.0) and current["Close"] >= current["Open"]

            if touched_zone and (is_bullish_engulfing or is_hammer):
                entry = round(current["Close"], 2)
                sl = round(min(zone_bottom, prev["Low"], current["Low"]) - 1.0, 2)
                sl_pips = round((entry - sl) * 10, 1)

                if MIN_SL_PIPS <= sl_pips <= MAX_SL_PIPS:
                    tp1 = round(entry + (entry - sl), 2)       # 1:1 RR (Close 50% + BE)
                    tp2 = round(entry + 2 * (entry - sl), 2)   # 1:2 RR (Full Target)
                    return {
                        "direction": "BUY 🟢",
                        "zone_type": "Fresh Demand Zone + Liquidity Sweep",
                        "confirmation": "Bullish Engulfing" if is_bullish_engulfing else "Hammer Rejection",
                        "zone": f"{zone_bottom:.2f} - {zone_top:.2f}",
                        "entry": entry,
                        "sl": sl,
                        "sl_pips": sl_pips,
                        "tp1": tp1,
                        "tp2": tp2
                    }

        # --- BEARISH SUPPLY ZONE (SELL) ---
        elif impulse["Close"] < impulse["Open"]:
            zone_bottom = min(indecision["Open"], indecision["Close"])
            zone_top = indecision["High"]

            # Έλεγχος αν η ζώνη έμεινε ανέγγιχτη (Fresh) μέχρι το retest
            between = df.iloc[i + 2 : -3]
            if not between.empty and between["High"].max() >= zone_bottom:
                continue

            # Έλεγχος Retest & Fakeout (σκούπισμα υψηλού)
            touched_zone = prev["High"] >= zone_bottom and prev["High"] <= (zone_top + 1.5)

            # Κριτήριο 3: Bearish Engulfing ή Shooting Star επιβεβαίωση
            is_bearish_engulfing = (
                current["Close"] < current["Open"] and
                current["Close"] < prev["Low"] and
                current["body"] > prev["body"]
            )
            upper_wick = current["High"] - max(current["Open"], current["Close"])
            is_shooting_star = upper_wick > (current["body"] * 2.0) and current["Close"] <= current["Open"]

            if touched_zone and (is_bearish_engulfing or is_shooting_star):
                entry = round(current["Close"], 2)
                sl = round(max(zone_top, prev["High"], current["High"]) + 1.0, 2)
                sl_pips = round((sl - entry) * 10, 1)

                if MIN_SL_PIPS <= sl_pips <= MAX_SL_PIPS:
                    tp1 = round(entry - (sl - entry), 2)       # 1:1 RR (Close 50% + BE)
                    tp2 = round(entry - 2 * (sl - entry), 2)   # 1:2 RR (Full Target)
                    return {
                        "direction": "SELL 🔴",
                        "zone_type": "Fresh Supply Zone + Liquidity Sweep",
                        "confirmation": "Bearish Engulfing" if is_bearish_engulfing else "Shooting Star Rejection",
                        "zone": f"{zone_bottom:.2f} - {zone_top:.2f}",
                        "entry": entry,
                        "sl": sl,
                        "sl_pips": sl_pips,
                        "tp1": tp1,
                        "tp2": tp2
                    }

    return None

# ==========================================
# 5. ΚΥΡΙΟΣ ΒΡΟΧΟΣ ΣΑΡΩΣΗΣ (BACKGROUND WORKER)
# ==========================================
def scanner_loop():
    last_alert_key = None
    news_warned = set()

    while True:
        try:
            in_session, session_name = is_valid_session()
            if in_session:
                is_news, news_title, mins_to_news = check_high_impact_usd_news()
                
                if is_news:
                    if news_title not in news_warned:
                        send_telegram_message(
                            f"⚠️ <b>FTMO NEWS SHIELD (COMPRESSION ALERT)</b>\n"
                            f"📰 Είδηση: <b>{news_title}</b> (σε {mins_to_news} λεπτά)\n"
                            f"🛑 Απαγορεύονται οι είσοδοι για 15 λεπτά πριν/μετά."
                        )
                        news_warned.add(news_title)
                else:
                    df = get_gold_data()
                    setup = detect_a_plus_setup(df)
                    
                    if setup:
                        alert_key = f"{setup['direction']}_{setup['zone']}_{datetime.now(ATHENS_TZ).strftime('%Y-%m-%d')}"
                        if alert_key != last_alert_key:
                            lots, risk_usd, risk_pct = calculate_lot_size(CURRENT_BALANCE, setup["sl_pips"])
                            msg = (
                                f"🏆 <b>XAUUSD A+ SETUP DETECTED</b>\n"
                                f"━━━━━━━━━━━━━━━━━━\n"
                                f"📌 <b>Κατεύθυνση:</b> {setup['direction']}\n"
                                f"🕒 <b>Session:</b> {session_name}\n"
                                f"🧱 <b>Ζώνη S&D:</b> <code>{setup['zone']}</code>\n"
                                f"🕯️ <b>Επιβεβαίωση:</b> {setup['confirmation']}\n\n"
                                f"🎯 <b>Entry:</b> <code>{setup['entry']}</code>\n"
                                f"🛑 <b>SL:</b> <code>{setup['sl']}</code> ({setup['sl_pips']} pips)\n"
                                f"💰 <b>TP1 (1:1):</b> <code>{setup['tp1']}</code> <i>(Κλείσε 50% + SL Entry)</i>\n"
                                f"🚀 <b>TP2 (1:2):</b> <code>{setup['tp2']}</code>\n\n"
                                f"⚖️ <b>FTMO Risk Plan (${CURRENT_BALANCE:,.0f}):</b>\n"
                                f"• Ρίσκο: <b>{risk_pct}% (${risk_usd})</b>\n"
                                f"• Προτεινόμενο Lot: <b>{lots} lots</b>\n"
                                f"━━━━━━━━━━━━━━━━━━"
                            )
                            send_telegram_message(msg)
                            last_alert_key = alert_key

        except Exception as e:
            print(f"Loop Error: {e}")

        time.sleep(60)  # Έλεγχος κάθε 1 λεπτό

# ==========================================
# 6. RENDER WEB SERVICE ENDPOINT
# ==========================================
@app.route("/")
def health_check():
    return "XAUUSD FTMO A+ Bot is running!", 200

if __name__ == "__main__":
    t = threading.Thread(target=scanner_loop, daemon=True)
    t.start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
