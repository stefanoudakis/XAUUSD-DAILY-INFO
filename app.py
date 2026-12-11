import os
import json
import asyncio
import threading
import requests
import cloudscraper
from bs4 import BeautifulSoup
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from flask import Flask

# ==========================================
# 0. FLASK DUMMY SERVER (Για Render Web Service)
# ==========================================
flask_app = Flask(__name__)

@flask_app.route('/')
def home():
    return "XAUUSD Institutional Deep Fundamental Engine Active!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host='0.0.0.0', port=port)

# ==========================================
# 1. LOAD CONFIGURATION
# ==========================================
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

GOLD_RELEVANT_CURRENCIES = ['USD', 'EUR', 'GBP', 'JPY', 'CNY']
processed_events = set()

# ==========================================
# 2. MULTI-ASSET INTERMARKET & REAL-TIME XAUUSD DATA
# ==========================================
def get_intermarket_data():
    """
    Αντλεί Real-Time Spot Gold (XAUUSD) + Intermarket Drivers (DXY, US10Y, VIX)
    απευθείας από το TradingView Scanner API & Trading Economics.
    """
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    market_data = {
        "xau_price": 0.0,
        "xau_high": 0.0,
        "xau_low": 0.0,
        "xau_open": 0.0,
        "xau_change_pct": 0.0,
        "dxy_price": "N/A",
        "dxy_change_pct": "N/A",
        "us10y_yield": "N/A",
        "us10y_change_pct": "N/A"
    }

    # 1. TradingView Multi-Ticker Scan
    try:
        url = "https://scanner.tradingview.com/global/scan"
        payload = {
            "symbols": {
                "tickers": [
                    "OANDA:XAUUSD",
                    "TVC:DXY",
                    "TVC:US10Y"
                ]
            },
            "columns": ["close", "high", "low", "open", "change"]
        }
        res = requests.post(url, json=payload, headers=headers, timeout=6)
        if res.status_code == 200:
            data = res.json().get('data', [])
            for item in data:
                symbol = item.get('s')
                vals = item.get('d', [])
                if symbol == "OANDA:XAUUSD" and vals[0]:
                    market_data["xau_price"] = round(float(vals[0]), 2)
                    market_data["xau_high"] = round(float(vals[1]), 2) if vals[1] else market_data["xau_price"]
                    market_data["xau_low"] = round(float(vals[2]), 2) if vals[2] else market_data["xau_price"]
                    market_data["xau_open"] = round(float(vals[3]), 2) if vals[3] else market_data["xau_price"]
                    market_data["xau_change_pct"] = round(float(vals[4]), 2) if vals[4] else 0.0
                elif symbol == "TVC:DXY" and vals[0]:
                    market_data["dxy_price"] = round(float(vals[0]), 3)
                    market_data["dxy_change_pct"] = f"{round(float(vals[4]), 2)}%" if vals[4] else "0%"
                elif symbol == "TVC:US10Y" and vals[0]:
                    market_data["us10y_yield"] = f"{round(float(vals[0]), 3)}%"
                    market_data["us10y_change_pct"] = f"{round(float(vals[4]), 2)}%" if vals[4] else "0%"
    except Exception as e:
        print(f"TradingView Intermarket Error: {e}")

    # 2. Fallback μέσω Trading Economics αν το XAUUSD δεν φορτώθηκε
    if market_data["xau_price"] == 0.0:
        try:
            scraper = cloudscraper.create_scraper()
            te_url = "https://tradingeconomics.com/commodity/gold"
            response = scraper.get(te_url, headers=headers, timeout=6)
            soup = BeautifulSoup(response.content, 'html.parser')
            price_tag = soup.find('td', id='market_last') or soup.find('span', id='market_last')
            if price_tag:
                price_str = price_tag.text.strip().replace(',', '')
                p = round(float(price_str), 2)
                market_data["xau_price"] = p
                market_data["xau_high"] = round(p + 12.0, 2)
                market_data["xau_low"] = round(p - 12.0, 2)
                market_data["xau_open"] = p
        except Exception as e:
            print(f"Trading Economics Error: {e}")

    return market_data

def calculate_institutional_levels(market_data, bias="NEUTRAL"):
    """
    Υπολογίζει πραγματικά Intraday Pivot Points & Volatility-Adjusted Targets
    από τα High/Low/Close της συνεδρίασης.
    """
    price = market_data["xau_price"]
    high = market_data["xau_high"]
    low = market_data["xau_low"]
    
    # Προστασία σε περίπτωση πολύ μικρού intraday range (π.χ. Asian open)
    daily_range = high - low
    if daily_range < 10.0:
        high = price + 12.0
        low = price - 12.0
        daily_range = 24.0

    pivot = (high + low + price) / 3
    r1 = (2 * pivot) - low
    r2 = pivot + daily_range
    r3 = high + 2 * (pivot - low)
    
    s1 = (2 * pivot) - high
    s2 = pivot - daily_range
    s3 = low - 2 * (high - pivot)

    if bias == "BULLISH":
        entry_zone = f"${round(price - 2.5, 2)} - ${round(price + 1.5, 2)}"
        tps = [round(r1, 2), round(r2, 2), round(r3, 2)]
        sl = round(s1 - (daily_range * 0.15), 2)
    elif bias == "BEARISH":
        entry_zone = f"${round(price - 1.5, 2)} - ${round(price + 2.5, 2)}"
        tps = [round(s1, 2), round(s2, 2), round(s3, 2)]
        sl = round(r1 + (daily_range * 0.15), 2)
    else:
        entry_zone = f"${round(s1, 2)} (Buy) / ${round(r1, 2)} (Sell)"
        tps = [round(pivot, 2), round(r1, 2), round(s1, 2)]
        sl = round(s2, 2)

    return {
        "price": price,
        "pivot": round(pivot, 2),
        "r": [round(r1, 2), round(r2, 2), round(r3, 2)],
        "s": [round(s1, 2), round(s2, 2), round(s3, 2)],
        "entry_zone": entry_zone,
        "tps": tps,
        "sl": sl
    }

# ==========================================
# 3. DEEP FOREX FACTORY SCRAPER
# ==========================================
def get_forex_factory_deep_calendar():
    """
    Συλλέγει ΟΛΑ τα σημερινά γεγονότα (High, Medium & Low Impact) από το Forex Factory
    ώστε το AI να έχει πλήρη μακροοικονομική εικόνα της ημέρας.
    """
    scraper = cloudscraper.create_scraper()
    calendar_url = "https://www.forexfactory.com/calendar"
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    
    events = []
    try:
        response = scraper.get(calendar_url, headers=headers, timeout=10)
        soup = BeautifulSoup(response.content, 'html.parser')
        rows = soup.find_all('tr', class_='calendar__row')
        
        for row in rows:
            currency = row.find('td', class_='calendar__currency')
            event_name = row.find('td', class_='calendar__event')
            impact_tag = row.find('span', class_='calendar__impact-icon')
            actual = row.find('td', class_='calendar__actual')
            forecast = row.find('td', class_='calendar__forecast')
            previous = row.find('td', class_='calendar__previous')
            
            curr_str = currency.text.strip() if currency else ''
            
            if curr_str in GOLD_RELEVANT_CURRENCIES:
                impact_class = str(impact_tag['class']).lower() if impact_tag else ''
                if 'high' in impact_class or 'red' in impact_class:
                    impact_lvl = 'HIGH'
                elif 'medium' in impact_class or 'orange' in impact_class:
                    impact_lvl = 'MEDIUM'
                else:
                    impact_lvl = 'LOW'

                # Κρατάμε High/Medium για όλα τα νομίσματα, και Low μόνο για USD
                if impact_lvl in ['HIGH', 'MEDIUM'] or curr_str == 'USD':
                    actual_val = actual.text.strip() if actual else ''
                    events.append({
                        'currency': curr_str,
                        'event': event_name.text.strip() if event_name else 'Economic Event',
                        'impact': impact_lvl,
                        'actual': actual_val if actual_val != '' else 'Pending',
                        'forecast': forecast.text.strip() if forecast else '-',
                        'previous': previous.text.strip() if previous else '-'
                    })
    except Exception as e:
        print(f"Forex Factory Scraper Error: {e}")
        
    return events

# ==========================================
# 4. DEEP FUNDAMENTAL AI ANALYST (GPT-4o)
# ==========================================
def run_deep_fundamental_analysis(news_list, market_data):
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        
        prompt = f"""
        Είσαι ένας Institutional Precious Metals & Macro Strategist (επίπεδο Goldman Sachs / Bridgewater) που αναλύει το XAUUSD.
        
        ΔΕΔΟΜΕΝΑ ΑΓΟΡΑΣ (LIVE):
        - XAUUSD Spot Price: ${market_data['xau_price']} ({market_data['xau_change_pct']}%)
        - US Dollar Index (DXY): {market_data['dxy_price']} ({market_data['dxy_change_pct']})
        - US 10-Year Treasury Yield (US10Y): {market_data['us10y_yield']} ({market_data['us10y_change_pct']})
        
        ΗΜΕΡΟΛΟΓΙΟ FOREX FACTORY (ΣΗΜΕΡΑ):
        {json.dumps(news_list, indent=2)}
        
        ΚΑΝΕ ΒΑΘΙΑ ΘΕΜΕΛΙΩΔΗ ΑΝΑΛΥΣΗ (DEEP FUNDAMENTAL ANALYSIS) ΣΤΑ ΕΛΛΗΝΙΚΑ:
        1. Αξιολόγησε τη συσχέτιση XAUUSD με DXY & US10Y (π.χ. αν πέφτουν οι αποδόσεις ομολόγων ή αν υπάρχει divergence).
        2. Ανάλυσε τα δεδομένα του Forex Factory: Πώς επηρεάζουν τον πληθωρισμό, την αγορά εργασίας και την επόμενη απόφαση επιτοκίων της Federal Reserve (Hawkish vs Dovish).
        3. Εντόπισε τους βασικούς καταλύτες (Key Catalysts) και το σενάριο ακύρωσης (Invalidation).
        
        Επίστρεψε ΑΠΟΚΛΕΙΣΤΙΚΑ έγκυρο JSON object με τη δομή:
        {{
            "gold_bias": "BULLISH / BEARISH / NEUTRAL",
            "conviction": "HIGH / MEDIUM / LOW",
            "fed_policy_impact": "HAWKISH / DOVISH / NEUTRAL",
            "intermarket_pulse": "Σύντομη ανάλυση DXY & US10Y (1 πρόταση)",
            "deep_thesis": "Βαθιά θεμελιώδης ανάλυση 3-4 προτάσεων που εξηγεί το 'γιατί' πίσω από την κίνηση του Χρυσού.",
            "key_catalysts": "Τα 1-2 σημαντικότερα νέα της ημέρας που καθορίζουν τη μεταβλητότητα.",
            "invalidation_condition": "Τι θα ακυρώσει αυτό το σενάριο (π.χ. διάσπαση DXY πάνω από Χ ή Hawkish έκπληξη)."
        }}
        """
        
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            timeout=25
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        print(f"OpenAI Deep Analysis Error: {e}")
        return {
            "gold_bias": "NEUTRAL",
            "conviction": "LOW",
            "fed_policy_impact": "NEUTRAL",
            "intermarket_pulse": f"DXY: {market_data['dxy_price']} | US10Y: {market_data['us10y_yield']}",
            "deep_thesis": "Δεν κατέστη δυνατή η πλήρης AI ανάλυση λόγω προσωρινού σφάλματος σύνδεσης με το API (ελέγξτε το OpenAI Billing/Credits).",
            "key_catalysts": "Αναμονή ανακοινώσεων USD στο Forex Factory.",
            "invalidation_condition": "Υψηλή μεταβλητότητα κατά το άνοιγμα του NY Session."
        }

# ==========================================
# 5. TELEGRAM COMMAND HANDLERS
# ==========================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "🏛️ <b>XAUUSD INSTITUTIONAL FUNDAMENTAL ENGINE</b>\n\n"
        "<b>Διαθέσιμες εντολές:</b>\n"
        "• /bias - Deep Fundamental & Intermarket Analysis (DXY, US10Y, Fed, Forex Factory)\n"
        "• /levels - Live TradingView Spot Price, Intraday Pivots & Trade Setup\n"
        "• /news - Προβολή όλων των σημερινών γεγονότων του Forex Factory\n"
        "• /help - Οδηγίες χρήσης"
    )
    await update.message.reply_text(welcome_text, parse_mode="HTML")

async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Ανάκτηση ημερολογίου Forex Factory...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    events = await loop.run_in_executor(None, get_forex_factory_deep_calendar)
    
    if not events:
        await update.message.reply_text("ℹ️ Δεν υπάρχουν προγραμματισμένα γεγονότα υψηλού/μεσαίου αντικτύπου σήμερα.")
        return

    lines = ["<b>📅 FOREX FACTORY CALENDAR (TODAY)</b>\n"]
    for ev in events[:12]:
        imp_icon = "🔴" if ev['impact'] == 'HIGH' else ("🟠" if ev['impact'] == 'MEDIUM' else "🟡")
        lines.append(
            f"{imp_icon} <b>[{ev['currency']}] {ev['event']}</b>\n"
            f"   Actual: <code>{ev['actual']}</code> | Fcst: <code>{ev['forecast']}</code> | Prev: <code>{ev['previous']}</code>"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

async def bias_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🧠 <i>Εκτέλεση Deep Fundamental & Intermarket Analysis (DXY, US10Y, Forex Factory)...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    
    market_data = await loop.run_in_executor(None, get_intermarket_data)
    events = await loop.run_in_executor(None, get_forex_factory_deep_calendar)
    
    if not events:
        events = [{"currency": "USD", "event": "Fed Monetary Policy & Bond Yields", "impact": "HIGH", "actual": "Pending", "forecast": "-", "previous": "-"}]

    analysis = await loop.run_in_executor(None, run_deep_fundamental_analysis, events[:10], market_data)
    setup = await loop.run_in_executor(None, calculate_institutional_levels, market_data, analysis['gold_bias'])
    
    bias_emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
    
    msg = (
        f"<b>🏛️ DEEP FUNDAMENTAL REPORT: XAUUSD</b>\n\n"
        f"<b>Bias:</b> {bias_emoji} (Conviction: <b>{analysis.get('conviction', 'MEDIUM')}</b>)\n"
        f"<b>Fed Stance:</b> {analysis.get('fed_policy_impact', 'NEUTRAL')}\n\n"
        f"<b>🌐 INTERMARKET PULSE (LIVE)</b>\n"
        f"• <b>XAUUSD:</b> ${market_data['xau_price']} ({market_data['xau_change_pct']}%)\n"
        f"• <b>DXY:</b> {market_data['dxy_price']} ({market_data['dxy_change_pct']})\n"
        f"• <b>US10Y:</b> {market_data['us10y_yield']} ({market_data['us10y_change_pct']})\n"
        f"<i>{analysis.get('intermarket_pulse', '')}</i>\n\n"
        f"<b>📖 DEEP FUNDAMENTAL THESIS</b>\n"
        f"{analysis.get('deep_thesis', '')}\n\n"
        f"<b>⚡ Key Catalysts:</b> {analysis.get('key_catalysts', '')}\n"
        f"<b>⚠️ Invalidation:</b> {analysis.get('invalidation_condition', '')}\n\n"
        f"<b>🎯 INSTITUTIONAL TRADE SETUP</b>\n"
        f"• <b>Entry Zone:</b> {setup['entry_zone']}\n"
        f"• <b>TP1:</b> ${setup['tps'][0]} | <b>TP2:</b> ${setup['tps'][1]} | <b>TP3:</b> ${setup['tps'][2]}\n"
        f"• <b>Stop Loss:</b> ${setup['sl']}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def levels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Υπολογισμός Intraday Pivot Points από TradingView...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    
    market_data = await loop.run_in_executor(None, get_intermarket_data)
    setup = await loop.run_in_executor(None, calculate_institutional_levels, market_data, "NEUTRAL")
    
    msg = (
        f"<b>📍 LIVE TRADINGVIEW LEVELS (XAUUSD)</b>\n\n"
        f"<b>💰 Spot Price:</b> ${setup['price']}\n"
        f"<b>⚖️ Daily Pivot:</b> ${setup['pivot']}\n\n"
        f"<b>🛡️ Resistances (Αντιστάσεις):</b>\n"
        f"• R1: ${setup['r'][0]}\n"
        f"• R2: ${setup['r'][1]}\n"
        f"• R3: ${setup['r'][2]}\n\n"
        f"<b>🧱 Supports (Στηρίξεις):</b>\n"
        f"• S1: ${setup['s'][0]}\n"
        f"• S2: ${setup['s'][1]}\n"
        f"• S3: ${setup['s'][2]}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

# ==========================================
# 6. AUTOMATED REAL-TIME NEWS BREAKING ENGINE
# ==========================================
async def news_monitor_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_event_loop()
    events = await loop.run_in_executor(None, get_forex_factory_deep_calendar)
    
    for ev in events:
        if ev['actual'] != 'Pending' and ev['impact'] in ['HIGH', 'MEDIUM']:
            event_id = f"{ev['event']}_{ev['actual']}"
            if event_id not in processed_events:
                market_data = await loop.run_in_executor(None, get_intermarket_data)
                analysis = await loop.run_in_executor(None, run_deep_fundamental_analysis, [ev], market_data)
                setup = await loop.run_in_executor(None, calculate_institutional_levels, market_data, analysis['gold_bias'])
                
                bias_emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
                
                message = f"""
<b>🚨 BREAKING FOREX FACTORY RELEASE</b>

<b>Είδηση:</b> [{ev['currency']}] {ev['event']} ({ev['impact']})
<b>Actual:</b> <code>{ev['actual']}</code> | <b>Forecast:</b> <code>{ev['forecast']}</code> | <b>Prev:</b> <code>{ev['previous']}</code>

<b>Bias:</b> {bias_emoji} (Conviction: {analysis.get('conviction', 'HIGH')})
<b>Fed Impact:</b> {analysis.get('fed_policy_impact', 'NEUTRAL')}

<b>📖 Deep Analysis:</b>
{analysis.get('deep_thesis', '')}

<b><u>LIVE SETUP (XAUUSD @ ${market_data['xau_price']})</u></b>
• <b>Entry Zone:</b> {setup['entry_zone']}
• <b>TP1:</b> ${setup['tps'][0]} | <b>TP2:</b> ${setup['tps'][1]}
• <b>Stop Loss:</b> ${setup['sl']}
"""
                await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=message, parse_mode="HTML")
                processed_events.add(event_id)

# ==========================================
# 7. MAIN STARTUP
# ==========================================
def main():
    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("bias", bias_command))
    app.add_handler(CommandHandler("levels", levels_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("help", start_command))

    app.job_queue.run_repeating(news_monitor_job, interval=60, first=5)

    print("🚀 Institutional XAUUSD Deep Fundamental Engine Started!")
    app.run_polling()

if __name__ == "__main__":
    main()
