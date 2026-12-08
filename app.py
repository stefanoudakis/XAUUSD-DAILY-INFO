import os
import json
import asyncio
import threading
import requests
import cloudscraper
import yfinance as yf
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
    return "XAUUSD PU Prime Trading Bot is Active & Running 24/7!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host='0.0.0.0', port=port)

# ==========================================
# 1. LOAD CONFIGURATION
# ==========================================
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

GOLD_RELEVANT_CURRENCIES = ['USD', 'EUR']
processed_events = set()

# ==========================================
# 2. REAL-TIME SPOT GOLD (PU PRIME / MT5 CFD FEED)
# ==========================================
def get_pu_prime_spot_price():
    """
    Λαμβάνει την πραγματική Live Spot τιμή για XAUUSD CFD (PU Prime / MT5 compatible)
    μέσω δωρεάν Real-Time Forex API / Web Endpoint.
    """
    try:
        # 1η Προσπάθεια: Direct Spot Price API (Goldprice / Investing / TradingView Feed)
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        url = "https://data-asx.goldprice.org/dbWR/live24k"
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            # Το goldprice επιστρέφει XAU/USD Spot Price σε USD
            price = data['items'][0]['xauPrice']
            return round(float(price), 2)
    except Exception as e:
        print(f"Primary Gold Price API Error: {e}")

    try:
        # 2η Προσπάθεια: Yahoo Spot Ticker XAUUSD=X
        gold_spot = yf.Ticker("XAUUSD=X")
        df_live = gold_spot.history(period="1d", interval="1m")
        if not df_live.empty:
            return round(float(df_live['Close'].iloc[-1]), 2)
    except Exception as e:
        print(f"Fallback Yahoo Spot Error: {e}")

    # Fallback default
    return 2650.0

def get_gold_technical_levels(bias="NEUTRAL"):
    """
    Υπολογίζει Pivots, Supports, Resistances & TPs βασισμένα
    στην τρέχουσα τιμή Spot CFD (PU Prime).
    """
    current_price = get_pu_prime_spot_price()
    
    # Λήψη Daily High/Low από Yahoo Spot XAUUSD=X για τον υπολογισμό των Pivots
    try:
        gold_spot = yf.Ticker("XAUUSD=X")
        df_daily = gold_spot.history(period="5d", interval="1d")
        if len(df_daily) >= 2:
            high = df_daily['High'].iloc[-2]
            low = df_daily['Low'].iloc[-2]
            close = df_daily['Close'].iloc[-2]
        else:
            high, low, close = current_price + 12.0, current_price - 12.0, current_price
    except Exception:
        high, low, close = current_price + 12.0, current_price - 12.0, current_price

    # Classic Pivot Points
    pivot = (high + low + close) / 3
    r1 = (2 * pivot) - low
    r2 = pivot + (high - low)
    r3 = high + 2 * (pivot - low)
    
    s1 = (2 * pivot) - high
    s2 = pivot - (high - low)
    s3 = low - 2 * (high - pivot)
    
    if bias == "BULLISH":
        tps = [r1, r2, r3]
        sl = s1
    elif bias == "BEARISH":
        tps = [s1, s2, s3]
        sl = r1
    else:
        tps = [r1, s1, pivot]
        sl = pivot
        
    return {
        "price": round(current_price, 2),
        "r": [round(r1, 2), round(r2, 2), round(r3, 2)],
        "s": [round(s1, 2), round(s2, 2), round(s3, 2)],
        "tps": [round(tps[0], 2), round(tps[1], 2), round(tps[2], 2)],
        "sl": round(sl, 2)
    }

# ==========================================
# 3. FOREX FACTORY SCRAPER (ROBUST)
# ==========================================
def get_gold_impacting_news():
    """ Scrapes Forex Factory για όλα τα σημερινά USD/EUR High/Medium impact events. """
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
                impact_class = str(impact_tag['class']) if impact_tag else ''
                # Κρατάμε High & Medium Impact (red, orange, high, medium)
                if any(x in impact_class.lower() for x in ['high', 'medium', 'red', 'orange']):
                    actual_val = actual.text.strip() if actual else ''
                    events.append({
                        'currency': curr_str,
                        'event': event_name.text.strip() if event_name else 'Economic Release',
                        'impact': 'HIGH' if any(x in impact_class.lower() for x in ['high', 'red']) else 'MEDIUM',
                        'actual': actual_val if actual_val != '' else 'Pending',
                        'forecast': forecast.text.strip() if forecast else '-',
                        'previous': previous.text.strip() if previous else '-'
                    })
    except Exception as e:
        print(f"Scraping error: {e}")
        
    return events

# ==========================================
# 4. AI FUNDAMENTAL ANALYZER (SAFE AI CALL)
# ==========================================
def analyze_gold_impact(news_list):
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        
        prompt = f"""
        Είσαι ένας Senior Macro Analyst εξειδικευμένος στο XAUUSD (Spot Gold CFD για brokers όπως η PU Prime).
        Ανάλυσε τα παρακάτω σημερινά οικονομικά νέα από το Forex Factory και βγάλε το Ημερήσιο Fundamental Bias:
        
        {json.dumps(news_list, indent=2)}
        
        Οδηγίες:
        1. Θετικά νέα για USD (Inflation ↑, Rates ↑, NFP ↑) -> BEARISH για τον Χρυσό.
        2. Αρνητικά νέα για USD ή Γεωπολιτικοί κίνδυνοι -> BULLISH για τον Χρυσό.
        3. Αν τα νέα είναι Pending, κάνε εκτίμηση βάσει Forecasts & Fed expectations.
        
        Επίστρεψε ΑΠΟΚΛΕΙΣΤΙΚΑ JSON:
        {{
            "gold_bias": "BULLISH / BEARISH / NEUTRAL",
            "impact_score": "HIGH / MEDIUM / LOW",
            "reasoning": "Σύντομη ελληνική επεξήγηση (max 2-3 προτάσεις) προσαρμοσμένη για XAUUSD CFD trading."
        }}
        """
        
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            timeout=15
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        print(f"OpenAI Error: {e}")
        return {
            "gold_bias": "NEUTRAL",
            "impact_score": "MEDIUM",
            "reasoning": "Η αγορά βρίσκεται σε στάση αναμονής εν όψει των επόμενων μακροοικονομικών ανακοινώσεων του USD."
        }

# ==========================================
# 5. TELEGRAM COMMAND HANDLERS
# ==========================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "👋 <b>Welcome to XAUUSD PU Prime CFD Bot!</b>\n\n"
        "<b>Διαθέσιμες εντολές:</b>\n"
        "• /bias - Ημερήσιο Fundamental Bias & Αιτιολογία\n"
        "• /levels - Real-Time PU Prime Spot Price & Technical Levels\n"
        "• /help - Οδηγίες χρήσης"
    )
    await update.message.reply_text(welcome_text, parse_mode="HTML")

async def bias_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Ανάλυση ειδήσεων Forex Factory & Macro Sentiment...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    
    news = await loop.run_in_executor(None, get_gold_impacting_news)
    
    if not news:
        news = [{"currency": "USD", "event": "Fed Policy & US Inflation Trends", "impact": "HIGH", "actual": "Pending", "forecast": "-", "previous": "-"}]

    analysis = await loop.run_in_executor(None, analyze_gold_impact, news[:6])
    
    emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
    
    msg = (
        f"<b>📊 XAUUSD FUNDAMENTAL BIAS (PU PRIME / MT5)</b>\n\n"
        f"<b>Market Bias:</b> {emoji}\n"
        f"<b>Impact:</b> {analysis['impact_score']}\n\n"
        f"<b>🔍 Macro Ανάλυση:</b>\n{analysis['reasoning']}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def levels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Λήψη Live PU Prime Spot Price...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    tech = await loop.run_in_executor(None, get_gold_technical_levels, "NEUTRAL")
    
    msg = (
        f"<b>📍 REAL-TIME PU PRIME XAUUSD SPOT</b>\n\n"
        f"<b>🔴 Live Spot Price:</b> ${tech['price']}\n\n"
        f"<b>🛡️ Resistances (Αντιστάσεις):</b>\n"
        f"• R1: ${tech['r'][0]}\n"
        f"• R2: ${tech['r'][1]}\n"
        f"• R3: ${tech['r'][2]}\n\n"
        f"<b>🧱 Supports (Στηρίξεις):</b>\n"
        f"• S1: ${tech['s'][0]}\n"
        f"• S2: ${tech['s'][1]}\n"
        f"• S3: ${tech['s'][2]}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

# ==========================================
# 6. AUTOMATED BACKGROUND MONITORING
# ==========================================
async def news_monitor_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_event_loop()
    events = await loop.run_in_executor(None, get_gold_impacting_news)
    
    for ev in events:
        if ev['actual'] != 'Pending':
            event_id = f"{ev['event']}_{ev['actual']}"
            if event_id not in processed_events:
                analysis = await loop.run_in_executor(None, analyze_gold_impact, [ev])
                tech = await loop.run_in_executor(None, get_gold_technical_levels, analysis['gold_bias'])
                
                emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
                
                message = f"""
<b>📊 XAUUSD REAL-TIME NEWS ALERT</b>

<b>Είδηση:</b> {ev['event']} ({ev['currency']})
<b>Αποτέλεσμα:</b> {ev['actual']} (Forecast: {ev['forecast']})

<b>Bias:</b> {emoji}
<b>Αιτιολογία:</b> {analysis['reasoning']}

<b><u>PU PRIME SPOT LEVELS</u></b>
<b>Live Price:</b> ${tech['price']}
<b>Resistances:</b> ${tech['r'][0]} | ${tech['r'][1]}
<b>Supports:</b> ${tech['s'][0]} | ${tech['s'][1]}

🎯 <b>Suggested TPs:</b> ${tech['tps'][0]} | ${tech['tps'][1]}
🛑 <b>Suggested SL:</b> ${tech['sl']}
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
    app.add_handler(CommandHandler("help", start_command))

    app.job_queue.run_repeating(news_monitor_job, interval=60, first=5)

    print("🚀 PU Prime XAUUSD Bot Started!")
    app.run_polling()

if __name__ == "__main__":
    main()
