import os
import time
import threading
from datetime import datetime
import pytz
import requests
import yfinance as yf
import pandas as pd
from flask import Flask

# ==========================================
# 1. ΡΥΘΜΙΣΕΙΣ & ENVIRONMENT VARIABLES
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "ΒΑΛΕ_ΤΟ_TOKEN_ΣΟΥ")
CHAT_ID = os.getenv("CHAT_ID", "ΒΑΛΕ_ΤΟ_CHAT_ID_ΣΟΥ")

# FTMO Account State (Δυναμικό μέσω /balance)
CURRENT_BALANCE = float(os.getenv("CURRENT_BALANCE", "97000.0"))
TARGET_BREAKEVEN = 100000.0
MAX_SL_PIPS = 50.0
MIN_SL_PIPS = 35.0

ATHENS_TZ = pytz.timezone("Europe/Athens")
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

app = Flask(__name__)

# ==========================================
# 2. TELEGRAM HELPER
# ==========================================
def send_telegram_message(text, target_chat_id=None):
    cid = target_chat_id or CHAT_ID
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": cid,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if not r.ok:
            print(f"Telegram API Error: {r.text}")
    except Exception as e:
        print(f"Telegram Connection Error: {e}")

# ==========================================
# 3. FTMO NEWS & SESSION FILTERS
# ==========================================
def is_valid_session():
    now = datetime.now(ATHENS_TZ)
    if now.weekday() >= 5:
        return False, "Weekend (Κλειστή Αγορά)"
    
    t = now.time()
    london_start = datetime.strptime("09:00", "%H:%M").time()
    london_end = datetime.strptime("11:30", "%H:%M").time()
    ny_start = datetime.strptime("15:00", "%H:%M").time()
    ny_end = datetime.strptime("18:00", "%H:%M").time()

    if london_start <= t <= london_end:
        return True, "London Open (High Momentum)"
    if ny_start <= t <= ny_end:
        return True, "New York Open (High Momentum)"
    return False, f"Off-Session ({now.strftime('%H:%M')} ώρα Ελλάδος)"

def check_high_impact_usd_news():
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
    df = yf.download("GC=F", period="5d", interval="15m", progress=False)
    if df.empty:
        df = yf.download("XAUUSD=X", period="5d", interval="15m", progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.dropna(inplace=True)
    return df

def calculate_lot_size(balance, sl_pips=45.0):
    risk_pct = 0.005 if balance < TARGET_BREAKEVEN else 0.01
    risk_usd = balance * risk_pct
    lot_size = risk_usd / (sl_pips * 10.0)
    return round(lot_size, 2), round(risk_usd, 2), risk_pct * 100

def detect_a_plus_setup(df):
    if len(df) < 40:
        return None

    df["body"] = abs(df["Close"] - df["Open"])
    df["range"] = df["High"] - df["Low"]
    df["avg_body"] = df["body"].rolling(20).mean()

    current = df.iloc[-2]
    prev = df.iloc[-3]

    for i in range(len(df) - 25, len(df) - 5):
        indecision = df.iloc[i]
        impulse = df.iloc[i + 1]

        if indecision["range"] == 0 or (indecision["body"] / indecision["range"]) > 0.40:
            continue
        if impulse["body"] < (impulse["avg_body"] * 1.8):
            continue

        # --- BULLISH DEMAND ZONE (BUY) ---
        if impulse["Close"] > impulse["Open"]:
            zone_top = max(indecision["Open"], indecision["Close"])
            zone_bottom = indecision["Low"]

            between = df.iloc[i + 2 : -3]
            if not between.empty and between["Low"].min() <= zone_top:
                continue

            touched_zone = prev["Low"] <= zone_top and prev["Low"] >= (zone_bottom - 1.5)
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
                    tp1 = round(entry + (entry - sl), 2)
                    tp2 = round(entry + 2 * (entry - sl), 2)
                    return {
                        "direction": "BUY 🟢",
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

            between = df.iloc[i + 2 : -3]
            if not between.empty and between["High"].max() >= zone_bottom:
                continue

            touched_zone = prev["High"] >= zone_bottom and prev["High"] <= (zone_top + 1.5)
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
                    tp1 = round(entry - (sl - entry), 2)
                    tp2 = round(entry - 2 * (sl - entry), 2)
                    return {
                        "direction": "SELL 🔴",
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
# 5. TELEGRAM COMMANDS LISTENER (/status, /balance)
# ==========================================
def command_listener():
    global CURRENT_BALANCE
    offset = 0
    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            res = requests.get(url, params={"offset": offset, "timeout": 20}, timeout=25).json()
            for update in res.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                text = msg.get("text", "").strip()
                cid = str(msg.get("chat", {}).get("id", ""))

                if text.startswith("/start") or text.startswith("/status"):
                    in_sess, sess_name = is_valid_session()
                    lots, risk_usd, risk_pct = calculate_lot_size(CURRENT_BALANCE, 45.0)
                    reply = (
                        f"🤖 <b>FTMO XAUUSD A+ Bot Status</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🟢 <b>Κατάσταση:</b> Ενεργό & Σκανάρει\n"
                        f"🕒 <b>Session:</b> {sess_name}\n"
                        f"💰 <b>Υπόλοιπο:</b> ${CURRENT_BALANCE:,.2f}\n"
                        f"⚖️ <b>Ρίσκο/Trade:</b> {risk_pct}% (${risk_usd}) ➔ <b>~{lots} lots</b> (45 pips SL)\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"<i>Εντολή: /balance 98500 για αλλαγή υπολοίπου</i>"
                    )
                    send_telegram_message(reply, cid)

                elif text.startswith("/balance"):
                    parts = text.split()
                    if len(parts) == 2:
                        try:
                            CURRENT_BALANCE = float(parts[1])
                            lots, risk_usd, risk_pct = calculate_lot_size(CURRENT_BALANCE, 45.0)
                            send_telegram_message(
                                f"✅ Το υπόλοιπο ενημερώθηκε σε <b>${CURRENT_BALANCE:,.2f}</b>\n"
                                f"📊 Νέο Ρίσκο: <b>{risk_pct}% (${risk_usd})</b> | Lots (45p): <b>{lots}</b>",
                                cid
                            )
                        except ValueError:
                            send_telegram_message("❌ Λάθος μορφή. Γράψε π.χ. <code>/balance 98500</code>", cid)
        except Exception as e:
            print(f"Command Listener Error: {e}")
            time.sleep(5)

# ==========================================
# 6. ΚΥΡΙΟΣ ΒΡΟΧΟΣ ΣΑΡΩΣΗΣ
# ==========================================
def scanner_loop():
    last_alert_key = None
    news_warned = set()

    # Αυτόματο μήνυμα επιβεβαίωσης εκκίνησης!
    in_sess, sess_name = is_valid_session()
    send_telegram_message(
        f"✅ <b>Το FTMO Gold A+ Bot ξεκίνησε!</b>\n"
        f"🕒 Τρέχουσα φάση: <b>{sess_name}</b>\n"
        f"💰 Balance: <b>${CURRENT_BALANCE:,.0f}</b> (Ρίσκο 0.5%)\n"
        f"<i>Γράψε /status οποιαδήποτε στιγμή για έλεγχο.</i>"
    )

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

        time.sleep(60)

# ==========================================
# 7. ΕΚΚΙΝΗΣΗ THREADS (ΣΥΜΒΑΤΟ ΜΕ GUNICORN)
# ==========================================
@app.route("/")
def health_check():
    return "XAUUSD FTMO A+ Bot is running!", 200

if not os.environ.get("BOT_STARTED"):
    os.environ["BOT_STARTED"] = "1"
    threading.Thread(target=scanner_loop, daemon=True).start()
    threading.Thread(target=command_listener, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
