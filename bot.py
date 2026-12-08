import os
import json
import re
import asyncio
import gspread
from datetime import datetime
from dateutil.relativedelta import relativedelta
import pytz
from dotenv import load_dotenv
import routeros_api
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, MessageHandler, CommandHandler, filters, ContextTypes
)
from threading import Thread
from flask import Flask
from waitress import serve

load_dotenv()

# ================= কনফিগারেশন =================
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID")
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON")
DATA_SHEET_NAME = os.getenv("DATA_SHEET_NAME", "am internet")
STATE_SHEET_NAME = os.getenv("STATE_SHEET_NAME", "old info")

MIKROTIK_HOST = os.getenv("MIKROTIK_HOST")
MIKROTIK_PORT = int(os.getenv("MIKROTIK_PORT", 8728)) 
MIKROTIK_USER = os.getenv("MIKROTIK_USER")
MIKROTIK_PASS = os.getenv("MIKROTIK_PASS")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
OFF_TIME = os.getenv("OFF_TIME", "00:00")
WATCH_INTERVAL = int(os.getenv("WATCH_INTERVAL", "120"))
TZ = pytz.timezone('Asia/Dhaka')
# =============================================

web_app = Flask(__name__)

@web_app.route('/')
def health_check():
    return "Bot is running perfectly!", 200

def run_web():
    port = int(os.environ.get("PORT", 8080))
    serve(web_app, host='0.0.0.0', port=port)

# ---------- মেইন মেনু ----------
def get_main_menu():
    keyboard = [
        [InlineKeyboardButton("🔄 ম্যানুয়াল চেক", callback_data="menu_check"),
         InlineKeyboardButton("🔄 ডেটা সিঙ্ক", callback_data="menu_sync")],
        [InlineKeyboardButton("📋 সকল আইপি", callback_data="show_all_pass"),
         InlineKeyboardButton("⚠️ মেয়াদ শেষের তালিকা", callback_data="menu_expiry")],
        [InlineKeyboardButton("🔴 বন্ধ থাকা আইপি", callback_data="menu_offline"),
         InlineKeyboardButton("🔧 তারিখ ঠিক করুন", callback_data="menu_fixdates")],
        [InlineKeyboardButton("📅 আজকের মেয়াদ শেষ", callback_data="menu_today_expiry"),
         InlineKeyboardButton("📊 বটের অবস্থা", callback_data="menu_status")]
    ]
    return InlineKeyboardMarkup(keyboard)

# ---------- গুগল শিট -------------
def get_ws(name):
    gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
    sh = gc.open_by_key(SPREADSHEET_ID)
    try:
        return sh.worksheet(name)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=name, rows=1, cols=30)

def load_state():
    try:
        if os.path.exists('config.json'):
            with open('config.json', 'r', encoding='utf-8') as f:
                return json.load(f)
    except: pass
    return {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}

def save_local_state(state):
    try:
        with open('config.json', 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False)
    except: pass

def save_state(state):
    # শুধু ম্যানুয়াল সিঙ্কে am internet থেকে old info তে কপি হবে
    try:
        save_local_state(state)
        data_ws = get_ws(DATA_SHEET_NAME)
        state_ws = get_ws(STATE_SHEET_NAME)
        all_values = data_ws.get_all_values()
        if all_values:
            state_ws.clear()
            state_ws.update(values=all_values, range_name="A1", value_input_option="USER_ENTERED")
        return None
    except Exception as e: 
        return str(e)

def load_excel():
    try:
        sheet = get_ws(DATA_SHEET_NAME)
        all_values = sheet.get_all_values()
        if len(all_values) < 5: return None, None, 0, "শিটে ডেটা নেই"
        
        headers = [str(h).strip().lower() for h in all_values[2]]
        ip_idx = headers.index('ip') if 'ip' in headers else -1
        name_idx = headers.index('name') if 'name' in headers else -1
        mob_idx = headers.index('mob') if 'mob' in headers else -1
        date_idx = headers.index('date') if 'date' in headers else -1
        
        if ip_idx == -1 or date_idx == -1:
            return None, None, 0, "শিটে ip বা date কলাম নেই"

        parsed_data = []
        for row in all_values[4:]:
            if len(row) <= max(ip_idx, date_idx) or not str(row[ip_idx]).strip(): continue
            
            ip_val = str(row[ip_idx]).strip()
            name_val = str(row[name_idx]).strip() if name_idx != -1 and len(row) > name_idx else ""
            mob_val = str(row[mob_idx]).strip() if mob_idx != -1 and len(row) > mob_idx else ""
            if mob_val and not mob_val.startswith('0') and len(mob_val) > 5:
                mob_val = f"0{mob_val}"
            date_val = str(row[date_idx]).strip()
            
            parsed_data.append({'ip': ip_val, 'name': name_val, 'mob': mob_val, 'date': date_val})
            
        return parsed_data, sheet, len(parsed_data), None
    except Exception as e:
        return None, None, 0, str(e)

# ---------- মাইক্রোটিক -------------
def get_mikrotik():
    pool = routeros_api.RouterOsApiPool(MIKROTIK_HOST, username=MIKROTIK_USER, password=MIKROTIK_PASS, port=MIKROTIK_PORT, plaintext_login=True)
    return pool, pool.get_api()

def normalize(s):
    return re.sub(r'[\s\-_.]+', '', str(s).strip().lower()) if s else ""

def enable_line(ip_val):
    try:
        pool, api = get_mikrotik()
        ppp = api.get_resource('/ppp/secret')
        secrets = [s for s in ppp.get() if normalize(s.get('name', '')) == normalize(ip_val)]
        if not secrets:
            pool.disconnect()
            return False, f"❌ মাইক্রোটিকে `{ip_val}` পাওয়া যায়নি।"
        for s in secrets:
            ppp.set(id=s['id'], disabled='no')
        pool.disconnect()
        return True, f"🟢 সফলভাবে চালু করা হয়েছে: `{ip_val}`"
    except Exception as e:
        return False, f"❌ সংযোগে সমস্যা: {e}"

# ---------- ডেট পার্সার -------------
def parse_date_from_string(text):
    if not text or str(text).strip() == "": return None
    s = str(text).strip()
    m = re.search(r'(\d{1,2})[.\-=/ ](\d{1,2})[.\-=/ ](\d{2,4})', s)
    if m:
        d, mo, y = m.groups()
        if len(y) == 2: y = "20" + y
        try: return datetime(int(y), int(mo), int(d))
        except: return None
    return None

# ---------- বাটন হ্যান্ডলার -------------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    await query.answer("প্রসেস হচ্ছে...")

    if data.startswith("on|"):
        ip_val = data.split("|")[1]
        ok, msg = await asyncio.to_thread(enable_line, ip_val)
        await query.edit_message_text(msg, parse_mode="Markdown")

    elif data == "menu_sync":
        await query.message.reply_text("⏳ ডেটা সিঙ্ক হচ্ছে...")
        state = load_state()
        parsed_data, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await query.message.reply_text(f"❌ এরর: {err}")
            return
        new_lines = {item['ip']: {"name": item['name']} for item in parsed_data}
        state["lines"] = new_lines
        state_err = save_state(state)
        if state_err:
            await query.message.reply_text(f"❌ সেভ এরর: {state_err}")
        else:
            await query.message.reply_text(f"✅ সিঙ্ক সম্পন্ন! {len(new_lines)} টি আইপি old info তে কপি হয়েছে।")

    elif data == "menu_expiry":
        await query.message.reply_text("📅 **অনুগ্রহ করে দিন এবং মাস লিখুন (যেমন: 11.08 বা 8-12)**")
        context.chat_data['waiting_for_expiry'] = True

    elif data == "menu_today_expiry":
        parsed_data, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await query.message.reply_text(f"❌ এরর: {err}")
            return
        today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        expired, kb = [], []
        for item in parsed_data:
            ed = parse_date_from_string(item['date'])
            if not ed: continue
            expiry_date = ed + relativedelta(months=1)
            if today >= expiry_date: # ১ মাস পার হয়েছে কিনা
                expired.append(f"• `{item['ip']}` | {item['name']} | 📞 `{item['mob']}`")
                kb.append([InlineKeyboardButton(f"📞 কল করুন {item['mob']}", url=f"tel:{item['mob']}")])
        msg = "⚠️ **আজ ১ মাস পূর্ণ হয়েছে:**\n\n" + "\n".join(expired) if expired else "✅ আজ কোনো আইপির ১ মাস পূর্ণ হয়নি।"
        kb.append([InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")])
        await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

    elif data == "menu_check":
        parsed_data, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await query.message.reply_text(f"❌ এরর: {err}")
            return
        today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        disabled, not_matched, kb = [], [], []
        for item in parsed_data:
            ed = parse_date_from_string(item['date'])
            if not ed: continue
            if today >= (ed + relativedelta(months=1)):
                disabled.append(item)
                kb.append([InlineKeyboardButton(f"📞 কল {item['mob']}", url=f"tel:{item['mob']}")])
                kb.append([InlineKeyboardButton(f"🟢 চালু {item['ip']}", callback_data=f"on|{item['ip']}")])
        msg = f"🔴 মেয়াদ শেষ: {len(disabled)} টি\n" + "\n".join(f"• `{i['ip']}` | {i['name']} | 📞 `{i['mob']}`" for i in disabled)
        kb.append([InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")])
        await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

    elif data == "menu_status":
        now = datetime.now(TZ)
        await query.message.reply_text(f"🤖 চলমান\n⏰ সময়: `{now.strftime('%I:%M %p, %d-%m-%Y')}`", parse_mode="Markdown")

    elif data == "show_all_pass":
        await query.message.reply_text("এই ফিচারটি ডেভেলপমেন্টের অধীনে আছে।")

    elif data == "menu_offline":
        await query.message.reply_text("এই ফিচারটি ডেভেলপমেন্টের অধীনে আছে।")

    elif data == "menu_fixdates":
        await query.message.reply_text("এই ফিচারটি ডেভেলপমেন্টের অধীনে আছে।")

# ---------- মেসেজ হ্যান্ডলার -------------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.chat_data.get('waiting_for_expiry'):
        context.chat_data['waiting_for_expiry'] = False
        text = update.message.text.strip()
        try:
            parts = re.split(r'[.\-=/ ]+', text)
            if len(parts) < 2: raise ValueError
            day, month = int(parts[0]), int(parts[1])
            if not (1 <= day <= 31 and 1 <= month <= 12): raise ValueError
            
            parsed_data, _, _, err = await asyncio.to_thread(load_excel)
            if err:
                await update.message.reply_text(f"❌ এরর: {err}")
                return
                
            expiring, kb = [], []
            for item in parsed_data:
                ed = parse_date_from_string(item['date'])
                if not ed: continue
                expiry_date = ed + relativedelta(months=1)
                if expiry_date.day == day and expiry_date.month == month:
                    expiring.append(f"• `{item['ip']}` | {item['name']} | 📞 `{item['mob']}`")
                    kb.append([InlineKeyboardButton(f"📞 কল করুন {item['mob']}", url=f"tel:{item['mob']}")])
            
            msg = f"📅 **{day:02d}-{month:02d} তারিখে মেয়াদ শেষ:**\n\n" + "\n".join(expiring) if expiring else f"✅ {day:02d}-{month:02d} তারিখে কিছু নেই।"
            kb.append([InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")])
            await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
        except:
            await update.message.reply_text("❌ ভুল ফরম্যাট! `11.08` বা `8-12` এরকম লিখুন।")
        return

    await update.message.reply_text("🤖 মেইন মেনু ব্যবহার করুন:", reply_markup=get_main_menu())

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 স্বাগতম! বাটনগুলো ব্যবহার করুন:", reply_markup=get_main_menu())

# ---------- জবস -------------
async def watch_job(context: ContextTypes.DEFAULT_TYPE):
    print("⏳ চেকিং...", flush=True)
    state = load_state()
    parsed_data, _, _, err = await asyncio.to_thread(load_excel)
    if err: return
        
    new_lines = {item['ip']: {"name": item['name']} for item in parsed_data} if parsed_data else {}
    old_lines = state.get("lines", {})
    
    added = [{"ip": k, **v} for k, v in new_lines.items() if k not in old_lines]
    deleted = [{"ip": k, **v} for k, v in old_lines.items() if k not in new_lines]

    bot = Bot(token=TELEGRAM_TOKEN)
    if not old_lines:
        pass # ফার্স্ট টাইমে নোটিফিকেশন দেবে না
    elif added:
        t = "🆕 **নতুন এন্ট্রি**\n\n" + "\n".join(f"• `{a['ip']}` | {a['name']}" for a in added[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
    if deleted:
        t = "🗑️ **ডিলিট এন্ট্রি**\n\n" + "\n".join(f"• `{d['ip']}` | {d['name']}" for d in deleted[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    expiry_warned = state.get("expiry_warned", {})
    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    
    for item in parsed_data:
        ed = parse_date_from_string(item['date'])
        if not ed: continue
        expiry_date = ed + relativedelta(months=1)
        days_left = (expiry_date - today).days
        
        if 0 <= days_left <= 3:
            warn_key = f"{item['ip']}_{expiry_date.strftime('%Y-%m')}"
            if warn_key not in expiry_warned:
                t = f"⚠️ **৩ দিন পর মেয়াদ শেষ**\n\n• আইপি: `{item['ip']}`\n• নাম: {item['name']}\n• 📞 মোবাইল: `{item['mob']}`\n• মেয়াদ: {expiry_date.strftime('%d-%m-%Y')}"
                kb = [[InlineKeyboardButton(f"📞 কল করুন {item['mob']}", url=f"tel:{item['mob']}")]]
                await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                expiry_warned[warn_key] = True

    state["lines"] = new_lines
    state["expiry_warned"] = expiry_warned
    save_local_state(state) # লোকাল সেভ হবে, গুগল শিটে নয়

# ---------- মেইন -------------
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.job_queue.run_repeating(watch_job, interval=WATCH_INTERVAL, first=10)
    print("🤖 Bot Started...", flush=True)
    Thread(target=run_web, daemon=True).start()
    app.run_polling()

if __name__ == "__main__":
    main()
