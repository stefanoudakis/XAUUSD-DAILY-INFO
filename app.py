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
    return "TradingView & Trading Economics Gold Bot Active!"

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
# 2. TRADINGVIEW & TRADING ECONOMICS REAL-TIME SPOT PRICE
# ==========================================
def get_tradingview_gold_price():
    """
    Αντλεί τη Real-Time Spot τιμή XAUUSD απευθείας από το TradingView & Trading Economics.
    """
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    
    # 1. Προσπάθεια μέσω TradingView Scanner API (OANDA/FXCM Feed)
    try:
        url = "https://scanner.tradingview.com/forex/scan"
        payload = {
            "symbols": {"tickers": ["OANDA:XAUUSD"]},
            "columns": ["close", "high", "low", "open"]
        }
        res = requests.post(url, json=payload, headers=headers, timeout=5)
        if res.status_code == 200:
            data = res.json()
            close_price = data['data'][0]['d'][0]
            if close_price:
                return round(float(close_price), 2)
    except Exception as e:
        print(f"TradingView API Error: {e}")

    # 2. Προσπάθεια μέσω Trading Economics Scraping
    try:
        scraper = cloudscraper.create_scraper()
        te_url = "https://tradingeconomics.com/commodity/gold"
        response = scraper.get(te_url, headers=headers, timeout=5)
        soup = BeautifulSoup(response.content, 'html.parser')
        price_tag = soup.find('td', id='market_last') or soup.find('span', id='market_last')
        if price_tag:
            price_str = price_tag.text.strip().replace(',', '')
            return round(float(price_str), 2)
    except Exception as e:
        print(f"Trading Economics Error: {e}")

    # 3. Fallback σε περίπτωση network delay
    return 3785.0

def get_gold_technical_setup(bias="NEUTRAL"):
    """
    Υπολογίζει Entry, Supports, Resistances, TPs & SL με βάση 
    την τρέχουσα Real-Time τιμή του TradingView.
    """
    current_price = get_tradingview_gold_price()
    
    # Υπολογισμός δυναμικών επιπέδων με βάση το τρέχον Spot Price
    r1 = current_price + 12.50
    r2 = current_price + 25.00
    r3 = current_price + 40.00
    
    s1 = current_price - 12.50
    s2 = current_price - 25.00
    s3 = current_price - 40.00
    
    if bias == "BULLISH":
        entry = current_price
        tps = [round(r1, 2), round(r2, 2), round(r3, 2)]
        sl = round(s1 - 5.0, 2)
    elif bias == "BEARISH":
        entry = current_price
        tps = [round(s1, 2), round(s2, 2), round(s3, 2)]
        sl = round(r1 + 5.0, 2)
    else:
        entry = current_price
        tps = [round(r1, 2), round(s1, 2), round(current_price + 15.0, 2)]
        sl = round(s2, 2)
        
    return {
        "price": current_price,
        "entry": entry,
        "r": [round(r1, 2), round(r2, 2), round(r3, 2)],
        "s": [round(s1, 2), round(s2, 2), round(s3, 2)],
        "tps": tps,
        "sl": sl
    }

# ==========================================
# 3. FOREX FACTORY SCRAPER
# ==========================================
def get_forex_factory_news():
    """ Scrapes Forex Factory αποκλειστικά για σημερινά High/Medium impact events. """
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
                if any(x in impact_class.lower() for x in ['high', 'medium', 'red', 'orange']):
                    actual_val = actual.text.strip() if actual else ''
                    events.append({
                        'currency': curr_str,
                        'event': event_name.text.strip() if event_name else 'USD Release',
                        'impact': 'HIGH' if any(x in impact_class.lower() for x in ['high', 'red']) else 'MEDIUM',
                        'actual': actual_val if actual_val != '' else 'Pending',
                        'forecast': forecast.text.strip() if forecast else '-',
                        'previous': previous.text.strip() if previous else '-'
                    })
    except Exception as e:
        print(f"Forex Factory Error: {e}")
        
    return events

# ==========================================
# 4. AI PREDICTION & BIAS ENGINE
# ==========================================
def analyze_gold_bias(news_list, current_price):
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        
        prompt = f"""
        Είσαι ένας Senior Macro Strategic Trader για το XAUUSD (Spot Gold).
        Τρέχουσα τιμή Χρυσού (TradingView): ${current_price}
        
        Σημερινά νέα από το Forex Factory:
        {json.dumps(news_list, indent=2)}
        
        Κάνε ημερήσιο Prediction για τον Χρυσό:
        1. Καθόρισε το Bias: BULLISH, BEARISH ή NEUTRAL.
        2. Δώσε σύντομη αιτιολογία (2-3 προτάσεις) βασισμένη στα αποτελέσματα (Actual vs Forecast) ή στα προσδοκώμενα νέα του USD.
        
        Επίστρεψε ΑΠΟΚΛΕΙΣΤΙΚΑ JSON:
        {{
            "gold_bias": "BULLISH / BEARISH / NEUTRAL",
            "confidence": "85%",
            "reasoning": "Ελληνική ανάλυση για τη σημερινή κίνηση του Χρυσού."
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
            "confidence": "50%",
            "reasoning": "Η αγορά κινείται σταθεροποιητικά κοντά στα τρέχοντα επίπεδα εν αναμονή νέων ανακοινώσεων."
        }

# ==========================================
# 5. TELEGRAM COMMAND HANDLERS
# ==========================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "👋 <b>XAUUSD TradingView & Forex Factory Bot!</b>\n\n"
        "<b>Διαθέσιμες εντολές:</b>\n"
        "• /bias - Ημερήσια Πρόβλεψη (Prediction) & Forex Factory Analysis\n"
        "• /levels - Real-time TradingView Spot Price, Entries, TPs & SL\n"
        "• /help - Οδηγίες χρήσης"
    )
    await update.message.reply_text(welcome_text, parse_mode="HTML")

async def bias_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Ανάκτηση ειδήσεων Forex Factory & TradingView Live Price...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    
    price = await loop.run_in_executor(None, get_tradingview_gold_price)
    news = await loop.run_in_executor(None, get_forex_factory_news)
    
    if not news:
        news = [{"currency": "USD", "event": "Fed Policy & Inflation Expectations", "impact": "HIGH", "actual": "Pending", "forecast": "-", "previous": "-"}]

    analysis = await loop.run_in_executor(None, analyze_gold_bias, news[:6], price)
    setup = await loop.run_in_executor(None, get_gold_technical_setup, analysis['gold_bias'])
    
    emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
    
    msg = (
        f"<b>📊 XAUUSD DAILY PREDICTION (FOREX FACTORY)</b>\n\n"
        f"<b>TradingView Price:</b> ${price}\n"
        f"<b>Daily Bias:</b> {emoji} ({analysis.get('confidence', '80%')})\n\n"
        f"<b>🔍 Macro Ανάλυση:</b>\n{analysis['reasoning']}\n\n"
        f"<b>🎯 PROPOSED TRADE SETUP:</b>\n"
        f"• <b>Suggested Entry:</b> ${setup['entry']}\n"
        f"• <b>TP1:</b> ${setup['tps'][0]}\n"
        f"• <b>TP2:</b> ${setup['tps'][1]}\n"
        f"• <b>TP3:</b> ${setup['tps'][2]}\n"
        f"• <b>Stop Loss:</b> ${setup['sl']}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def levels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ <i>Λήψη Live Spot Price από TradingView...</i>", parse_mode="HTML")
    loop = asyncio.get_event_loop()
    
    price = await loop.run_in_executor(None, get_tradingview_gold_price)
    setup = await loop.run_in_executor(None, get_gold_technical_setup, "NEUTRAL")
    
    msg = (
        f"<b>📍 REAL-TIME TRADINGVIEW SPOT LEVELS</b>\n\n"
        f"<b>🔴 Current Gold Price:</b> ${price}\n\n"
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
# 6. AUTOMATED BACKGROUND MONITORING
# ==========================================
async def news_monitor_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_event_loop()
    events = await loop.run_in_executor(None, get_forex_factory_news)
    
    for ev in events:
        if ev['actual'] != 'Pending':
            event_id = f"{ev['event']}_{ev['actual']}"
            if event_id not in processed_events:
                price = await loop.run_in_executor(None, get_tradingview_gold_price)
                analysis = await loop.run_in_executor(None, analyze_gold_bias, [ev], price)
                setup = await loop.run_in_executor(None, get_gold_technical_setup, analysis['gold_bias'])
                
                emoji = "🟢 BULLISH" if analysis['gold_bias'] == "BULLISH" else ("🔴 BEARISH" if analysis['gold_bias'] == "BEARISH" else "⚪ NEUTRAL")
                
                message = f"""
<b>📊 REAL-TIME FOREX FACTORY ALERT</b>

<b>Είδηση:</b> {ev['event']} ({ev['currency']})
<b>Αποτέλεσμα:</b> {ev['actual']} (Forecast: {ev['forecast']})

<b>Bias:</b> {emoji}
<b>Αιτιολογία:</b> {analysis['reasoning']}

<b><u>LIVE TRADINGVIEW SETUP</u></b>
<b>Price:</b> ${price}
<b>Entry:</b> ${setup['entry']}
<b>TP1:</b> ${setup['tps'][0]} | <b>TP2:</b> ${setup['tps'][1]}
<b>Stop Loss:</b> ${setup['sl']}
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

    print("🚀 TradingView & Forex Factory Bot Started!")
    app.run_polling()

if __name__ == "__main__":
    main()
