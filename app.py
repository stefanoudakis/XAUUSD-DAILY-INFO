import os
import json
import asyncio
import threading
import cloudscraper
import yfinance as yf
from bs4 import BeautifulSoup
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from flask import Flask

# ==========================================
# 0. FLASK DUMMY SERVER (Για Δωρεάν Render Web Service)
# ==========================================
flask_app = Flask(__name__)

@flask_app.route('/')
def home():
    return "Gold Bias Bot is Running 24/7!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host='0.0.0.0', port=port)

# ==========================================
# 1. LOAD CONFIGURATION
# ==========================================
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

GOLD_RELEVANT_CURRENCIES = ['USD', 'EUR', 'CNY']
processed_events = set()

# ==========================================
# 2. TECHNICAL ANALYSIS ENGINE
# ==========================================
def get_gold_technical_levels(bias="NEUTRAL"):
    gold = yf.Ticker("GC=F")
    
    # 1. Λήψη ημερήσιων δεδομένων για Pivots
    df = gold.history(period="5d", interval="1d")
    
    # 2. Λήψη τρέχουσας τιμής με ασφαλή τρόπο
    df_1m = gold.history(period="1d", interval="1m")
    
    if not df_1m.empty:
        current_price = df_1m['Close'].iloc[-1]
    elif not df.empty:
        current_price = df['Close'].iloc[-1]
    else:
        current_price = 2650.0  # Fallback τιμή σε περίπτωση προσωρινού API timeout

    if len(df) >= 2:
        high = df['High'].iloc[-2]
        low = df['Low'].iloc[-2]
        close = df['Close'].iloc[-2]
    else:
        high, low, close = current_price, current_price, current_price
    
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
# 3. FOREX FACTORY SCRAPER
# ==========================================
def get_gold_impacting_news():
    scraper = cloudscraper.create_scraper()
    calendar_url = "https://www.forexfactory.com/calendar"
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    
    events = []
    try:
        response = scraper.get(calendar_url, headers=headers)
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
                impact_class = impact_tag['class'][-1] if impact_tag else ''
                if 'high' in impact_class or 'medium' in impact_class:
                    actual_val = actual.text.strip() if actual else ''
                    if actual_val != '':
                        events.append({
                            'currency': curr_str,
                            'event': event_name.text.strip() if event_name else '',
                            'impact': 'HIGH' if 'high' in impact_class else 'MEDIUM',
                            'actual': actual_val,
                            'forecast': forecast.text.strip() if forecast else '',
                            'previous': previous.text.strip() if previous else ''
                        })
    except Exception as e:
        print(f"Scraping error: {e}")
        
    return events

# ==========================================
# 4. AI FUNDAMENTAL ANALYZER
# ==========================================
def analyze_gold_impact(news_list):
    client = OpenAI(api_key=OPENAI_API_KEY)
    
    prompt = f"""
    Είσαι ένας εξειδικευμένος Gold Macro Analyst.
    Ανάλυσε τα παρακάτω οικονομικά νέα και καθόρισε το Fundamental Bias για τον Χρυσό (XAU/USD):
    
    {json.dumps(news_list, indent=2)}
    
    Επίστρεψε ΑΠΟΚΛΕΙΣΤΙΚΑ JSON object:
    {{
        "is_relevant": true,
        "gold_bias": "BULLISH / BEARISH / NEUTRAL",
        "impact_score": "HIGH / MEDIUM / LOW",
        "reasoning": "Σύντομη ελληνική επεξήγηση (max 2 προτάσεις)."
    }}
    """
    
    response = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"}
    )
    return json.loads(response.choices[0].message.content)

# ==========================================
# 5. TELEGRAM COMMAND HANDLERS
# ==========================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "👋 <b>Καλώς ήρθατε στο Gold Bias Bot!</b>\n\n"
        "Διαθέσιμες εντολές:\n"
        "• /bias - Τρέχον Fundamental Bias & Αιτιολογία\n"
        "• /levels - Live Τιμή, Αντιστάσεις, Στηρίξεις & TPs\n"
        "• /help - Οδηγίες χρήσης"
    )
    await update.message.reply_text(welcome_text, parse_mode="HTML")

async def bias_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Ανάλυση ειδήσεων Forex Factory...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    news = await loop.run_in_executor(None, get_gold_impacting_news)
    
    if not news:
        await update.message.reply_text("ℹ️ Δεν βρέθηκαν νέες ειδήσεις υψηλού αντικτύπου για το USD.")
        return

    analysis = await loop.run_in_executor(None, analyze_gold_impact, news[:3])
    emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
    
    msg = (
        f"<b>📊 CURRENT GOLD FUNDAMENTAL BIAS</b>\n\n"
        f"<b>Bias:</b> {emoji}\n"
        f"<b>Impact:</b> {analysis['impact_score']}\n\n"
        f"<b>🔍 Αιτιολογία:</b>\n{analysis['reasoning']}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def levels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Υπολογισμός τεχνικών επιπέδων XAUUSD...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    tech = await loop.run_in_executor(None, get_gold_technical_levels, "NEUTRAL")
    
    msg = (
        f"<b>📍 LIVE TECHNICAL LEVELS (XAUUSD)</b>\n\n"
        f"<b>Current Price:</b> ${tech['price']}\n\n"
        f"<b>🛡️ Resistances:</b> ${tech['r'][0]} | ${tech['r'][1]} | ${tech['r'][2]}\n"
        f"<b>🧱 Supports:</b> ${tech['s'][0]} | ${tech['s'][1]} | ${tech['s'][2]}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

# ==========================================
# 6. AUTOMATED BACKGROUND MONITORING
# ==========================================
async def news_monitor_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_event_loop()
    events = await loop.run_in_executor(None, get_gold_impacting_news)
    
    for ev in events:
        event_id = f"{ev['event']}_{ev['actual']}"
        if event_id not in processed_events:
            analysis = await loop.run_in_executor(None, analyze_gold_impact, [ev])
            
            if analysis.get('is_relevant', False):
                tech = await loop.run_in_executor(None, get_gold_technical_levels, analysis['gold_bias'])
                emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
                
                message = f"""
<b>📊 GOLD (XAUUSD) REAL-TIME ALERT</b>

<b>Είδηση:</b> {ev['event']} ({ev['currency']})
<b>Αποτέλεσμα:</b> {ev['actual']} (Forecast: {ev['forecast']})

<b>Bias:</b> {emoji}
<b>Αιτιολογία:</b> {analysis['reasoning']}

<b><u>LIVE TECHNICAL LEVELS</u></b>
<b>Price:</b> ${tech['price']}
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
    # Ξεκινάμε τον Flask Web Server σε ξεχωριστό thread
    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("bias", bias_command))
    app.add_handler(CommandHandler("levels", levels_command))
    app.add_handler(CommandHandler("help", start_command))

    app.job_queue.run_repeating(news_monitor_job, interval=60, first=5)

    print("🚀 Το Gold Bias Bot ξεκίνησε!")
    app.run_polling()

if __name__ == "__main__":
    main()
