import re
import random
import os
import pytz
import requests
import sqlite3
import xml.etree.ElementTree as ET
import dateparser
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, MessageHandler, CommandHandler,
    CallbackQueryHandler, filters, ContextTypes
)
from groq import Groq
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")

def send_telegram(text):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": CHAT_ID, "text": text}, timeout=5)
    except Exception as e:
        print(f"--- [HATA] Telegram: {e}")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
API_URL = "http://127.0.0.1:5050/api/send_message"
DB_PATH = os.path.expanduser("~/theia/theia.db")
istanbul_tz = pytz.timezone('Europe/Istanbul')
groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

HABER_KEYWORDS = ["haber", "gelisme", "tarar msin", "yeni ne var", "gündem", "aihaber"]

MOTIVASYON = [
    "Karmaşıklığı sadeleştir, öze odaklan.",
    "Düşünceyi canlı tutan, onun akış hızıdır.",
    "Bugün bilişsel dengeyi koruyarak dönüşümü hızlandır.",
    "Underthinking: En basit çözüm, genellikle en doğru olandır.",
    "Sınırları esnet ama zemini terk etme.",
    "Sistem kuran kazanır, sistem içinde kalan kalır.",
    "Huzur, dışarıda değil; kurduğun düzende gizli."
]

def motivasyon_gonder():
    secilen = random.choice(MOTIVASYON)
    send_telegram(f"🔔 {secilen}")
    print(f"--- [MOTIVASYON] {secilen}")

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            message TEXT NOT NULL,
            target_time TEXT NOT NULL,
            check_delay INTEGER DEFAULT 15,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message TEXT NOT NULL,
            run_at TEXT NOT NULL,
            sent INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        )
    ''')
    conn.commit()
    conn.close()

def get_ai_news():
    url = "https://news.google.com/rss/search?q=yapay+zeka&hl=tr&gl=TR&ceid=TR:tr"
    try:
        r = requests.get(url, timeout=10)
        root = ET.fromstring(r.content)
        items = root.findall('./channel/item')[:5]
        haberler = [item.find('title').text for item in items]
        return "\n".join(f"{i+1}. {h}" for i, h in enumerate(haberler))
    except Exception as e:
        return f"Haber çekilemedi: {e}"

def ask_groq(user_text):
    if not groq_client:
        return "Groq API anahtarı ayarlanmamış."
    try:
        now = datetime.now(istanbul_tz).strftime("%d.%m.%Y %H:%M")
        response = groq_client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[
                {"role": "system", "content": f"Sen THEIA'sın. Kaptan İsmail Karabulut'un dijital asistanısın. Kısa, öz ve net cevaplar ver. Türkçe konuş. Şu anki tarih ve saat: {now}"},
                {"role": "user", "content": user_text}
            ],
            max_tokens=300
        )
        return response.choices[0].message.content
    except Exception as e:
        return f"Groq bağlantı hatası: {e}"

def transcribe_voice(file_path):
    if not groq_client:
        return "Ses tanıma için Groq API anahtarı gerekli."
    with open(file_path, "rb") as audio_file:
        transcription = groq_client.audio.transcriptions.create(
            model="whisper-large-v3-turbo",
            file=audio_file,
            language="tr"
        )
    return transcription.text

def parse_target_time(text):
    settings = {
        'PREFER_DATES_FROM': 'future',
        'TIMEZONE': 'Europe/Istanbul',
        'RETURN_AS_TIMEZONE_AWARE': True,
    }
    parsed = dateparser.parse(text, languages=["tr"], settings=settings)
    if parsed and parsed > datetime.now(istanbul_tz):
        return parsed
    return None

def extract_message_and_time(text):
    time_patterns = [
        r'bu\s+gece\s+\d{1,2}[:-]\d{2}',
        r'bu\s+sabah\s+\d{1,2}[:-]\d{2}',
        r'bu\s+\d{1,2}[:-]\d{2}',
        r'yarın\s+\d{1,2}[:-]\d{2}',
        r'saat\s+\d{1,2}[:-]\d{2}',
        r'\d{1,2}\s*saat\s*sonra',
        r'\d+\s*dakika\s*sonra',
    ]
    for pattern in time_patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            time_str = m.group(0)
            parsed = parse_target_time(time_str)
            if parsed:
                rest = (text[:m.start()] + text[m.end():]).strip()
                rest = re.sub(r'\s+', ' ', rest).strip(' ,.')
                return (rest if rest else text), parsed
    words = text.split()
    for i in range(len(words)):
        for j in range(len(words), i, -1):
            substr = ' '.join(words[i:j])
            t = parse_target_time(substr)
            if t:
                rest = ' '.join(words[:i] + words[j:]).strip()
                if rest:
                    return rest, t
    return text, None

def extract_check_delay(text):
    match = re.search(
        r'(?<!:)(?<!\d)(\d+)\s*(dakika|dk)\s*(sonra\s+)?(kontrol|takip|sor)',
        text, re.IGNORECASE
    )
    if match:
        return int(match.group(1))
    return None

async def schedule_task(user_id: str, message: str, target_time: datetime, check_delay: int, context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    target_str = target_time.astimezone(istanbul_tz).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("""
        INSERT INTO tasks (user_id, message, target_time, check_delay, status)
        VALUES (?, ?, ?, ?, 'pending')
    """, (user_id, message, target_str, check_delay))
    task_id = c.lastrowid
    conn.commit()
    conn.close()

    context.application.job_queue.run_once(
        callback=send_task_reminder,
        when=target_time,
        data={"task_id": task_id, "user_id": user_id, "message": message, "check_delay": check_delay},
        name=f"task_reminder_{task_id}"
    )

    followup_time = target_time + timedelta(minutes=check_delay)
    context.application.job_queue.run_once(
        callback=send_task_followup,
        when=followup_time,
        data={"task_id": task_id, "user_id": user_id, "message": message},
        name=f"task_followup_{task_id}"
    )

    await context.bot.send_message(
        chat_id=user_id,
        text=f"📌 Görev kaydedildi.\n{message}\n⏰ {target_time.strftime('%d.%m.%Y %H:%M')}\n🔔 {check_delay} dakika sonra durumunu soracağım."
    )

async def send_task_reminder(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    await context.bot.send_message(
        chat_id=data["user_id"],
        text=f"⏰ HATIRLATMA: {data['message']}\n🔔 {data['check_delay']} dakika sonra tamamlayıp tamamlamadığını soracağım."
    )

async def send_task_followup(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    keyboard = [
        [
            InlineKeyboardButton("✅ Tamamlandı", callback_data=f"task_done_{data['task_id']}"),
            InlineKeyboardButton("❌ İptal", callback_data=f"task_cancel_{data['task_id']}"),
            InlineKeyboardButton("⏳ Ertele (dk)", callback_data=f"task_snooze_{data['task_id']}")
        ]
    ]
    await context.bot.send_message(
        chat_id=data["user_id"],
        text=f"🔔 {data['message']} görevini tamamladın mı?",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def handle_task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = str(update.effective_user.id)

    if data.startswith("task_done_"):
        task_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE tasks SET status='completed' WHERE id=?", (task_id,))
        conn.commit()
        conn.close()
        await query.edit_message_text("✅ Görev tamamlandı, tebrikler!")
    elif data.startswith("task_cancel_"):
        task_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task_id,))
        conn.commit()
        conn.close()
        await query.edit_message_text("❌ Görev iptal edildi.")
    elif data.startswith("task_snooze_"):
        task_id = int(data.split("_")[2])
        context.user_data["snooze_task_id"] = task_id
        await query.edit_message_text("⏳ Kaç dakika erteleyeyim? (Sadece sayı girin)")

async def handle_snooze_response(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if 'snooze_task_id' not in context.user_data:
        return False
    try:
        delay_min = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Lütfen geçerli bir sayı girin (dakika).")
        return True

    task_id = context.user_data.pop('snooze_task_id')
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id, message, check_delay FROM tasks WHERE id=?", (task_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        await update.message.reply_text("Görev bulunamadı.")
        return True

    user_id, message, check_delay = row
    new_target = datetime.now(istanbul_tz) + timedelta(minutes=delay_min)
    new_target_str = new_target.strftime("%Y-%m-%d %H:%M:%S")
    c.execute("UPDATE tasks SET target_time=?, status='pending' WHERE id=?", (new_target_str, task_id))
    conn.commit()
    conn.close()

    context.application.job_queue.run_once(
        callback=send_task_reminder,
        when=new_target,
        data={"task_id": task_id, "user_id": user_id, "message": message, "check_delay": check_delay},
        name=f"task_reminder_{task_id}"
    )
    followup_time = new_target + timedelta(minutes=check_delay)
    context.application.job_queue.run_once(
        callback=send_task_followup,
        when=followup_time,
        data={"task_id": task_id, "user_id": user_id, "message": message},
        name=f"task_followup_{task_id}"
    )
    await update.message.reply_text(f"⏰ Görev {delay_min} dakika ertelendi. Yeni zaman: {new_target.strftime('%d.%m.%Y %H:%M')}")
    return True

async def process_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    text_lower = text.lower()

    if any(k in text_lower for k in HABER_KEYWORDS):
        await update.message.reply_chat_action("typing")
        haberler = get_ai_news()
        ozet = ask_groq(f"Bu haber başlıklarını kısaca Türkçe özetle:\n{haberler}")
        await update.message.reply_text(f"📰 Günün AI Haberleri\n\n{haberler}\n\n📌 Özet:\n{ozet}")
        return

    if await handle_snooze_response(update, context):
        return

    minutes_match = re.search(r'(\d+)\s*dk?\s*sonra', text_lower)
    if minutes_match and not parse_target_time(text):
        mins = int(minutes_match.group(1))
        msg = re.sub(r'\d+\s*dk?\s*sonra', '', text).strip()
        if not msg:
            msg = "Hatırlatma"
        run_time = datetime.now(istanbul_tz) + timedelta(minutes=mins)
        run_at_str = run_time.strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("INSERT INTO reminders (message, run_at) VALUES (?, ?)", (msg, run_at_str))
        reminder_id = c.lastrowid
        conn.commit()
        conn.close()
        context.application.job_queue.run_once(
            callback=send_task_reminder,
            when=run_time,
            data={"task_id": reminder_id, "user_id": str(update.effective_user.id), "message": msg, "check_delay": 15},
            name=f"reminder_{reminder_id}"
        )
        await update.message.reply_text(f"⏰ {mins} dakika sonra hatırlatacağım: {msg}")
        return

    cleaned_message, target_time = extract_message_and_time(text)
    if target_time:
        delay = extract_check_delay(text)
        if delay:
            await schedule_task(
                user_id=str(update.effective_user.id),
                message=cleaned_message,
                target_time=target_time,
                check_delay=delay,
                context=context
            )
            return
        else:
            context.user_data['pending_task'] = {
                'message': cleaned_message,
                'target_time': target_time.isoformat()
            }
            await update.message.reply_text(
                f"⏰ Zaman: *{target_time.strftime('%d.%m.%Y %H:%M')}*\n"
                f"Kontrol süresi? (dakika)",
                parse_mode='Markdown'
            )
            return

    if 'pending_task' in context.user_data and text.isdigit():
        delay = int(text)
        task_data = context.user_data.pop('pending_task')
        target_time = datetime.fromisoformat(task_data['target_time'])
        if target_time.tzinfo is None:
            target_time = istanbul_tz.localize(target_time)
        await schedule_task(
            user_id=str(update.effective_user.id),
            message=task_data['message'],
            target_time=target_time,
            check_delay=delay,
            context=context
        )
        return

    await update.message.reply_chat_action("typing")
    response = ask_groq(text)
    await update.message.reply_text(response)

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    await process_text(update, context, text)

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_chat_action("typing")
    try:
        voice_file = await update.message.voice.get_file()
        file_path = f"voice_{update.message.from_user.id}.ogg"
        await voice_file.download_to_drive(file_path)
    except Exception as e:
        await update.message.reply_text(f"Ses dosyası indirilemedi: {str(e)[:50]}")
        return
    try:
        text = transcribe_voice(file_path)
        await update.message.reply_text(f"🎤 Ses metne çevrildi: {text}")
    except Exception as e:
        await update.message.reply_text(f"Ses metne çevrilemedi: {str(e)[:50]}")
        return
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)
    await process_text(update, context, text)

async def aihaber(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_chat_action("typing")
    haberler = get_ai_news()
    ozet = ask_groq(f"Bu haber başlıklarını kısaca Türkçe özetle:\n{haberler}")
    await update.message.reply_text(f"📰 Günün AI Haberleri\n\n{haberler}\n\n📌 Özet:\n{ozet}")

async def liste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT message, target_time FROM tasks WHERE status='pending' AND user_id=? ORDER BY target_time ASC", (str(update.effective_user.id),))
    tasks = c.fetchall()
    conn.close()
    if not tasks:
        await update.message.reply_text("Bekleyen görev yok.")
        return
    metin = "*Bekleyen Görevler*\n\n"
    for msg, t in tasks:
        metin += f"• {msg} – {t}\n"
    await update.message.reply_text(metin, parse_mode='Markdown')

async def ozet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT message, target_time, status FROM tasks WHERE user_id=? AND created_at >= datetime('now','-7 days') ORDER BY target_time ASC", (str(update.effective_user.id),))
    tasks = c.fetchall()
    conn.close()
    if not tasks:
        await update.message.reply_text("Bu hafta kayıt yok.")
        return
    metin = "*Haftalık Özet*\n\n"
    for msg, t, status in tasks:
        durum = "✅ Tamamlandı" if status == 'completed' else "⏳ Bekliyor" if status == 'pending' else "❌ İptal"
        metin += f"• {msg} ({t}) - {durum}\n"
    await update.message.reply_text(metin, parse_mode='Markdown')

if __name__ == "__main__":
    init_db()
    print("--- THEIA Guard v4.1 (Düzeltilmiş Görev Takibi) Çalışıyor ---")
    app = ApplicationBuilder().token(BOT_TOKEN).connect_timeout(30).read_timeout(30).build()
    app.add_handler(CommandHandler("aihaber", aihaber))
    app.add_handler(CommandHandler("liste", liste))
    app.add_handler(CommandHandler("ozet", ozet))
    app.add_handler(CallbackQueryHandler(handle_task_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.run_polling()

if __name__ == "__main__":
    init_db()
    load_pending_reminders()
    scheduler.add_job(motivasyon_gonder, 'cron', hour='*', minute=0, timezone='Europe/Istanbul')
    scheduler.start()
    app.run(host='0.0.0.0', port=5050, debug=False)
