import os
import json
import re
import asyncio
import gspread
import pandas as pd
from datetime import datetime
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

# ================= কনফিগারেশন (.env থেকে) =================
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
# =============================================

# ---------- Flask ডামি পোর্ট (Render এর জন্য) ----------
web_app = Flask(__name__)

@web_app.route('/')
def health_check():
    return "Bot is running perfectly!", 200

def run_web():
    port = int(os.environ.get("PORT", 8080))
    print(f"Starting web server on port {port}", flush=True)
    serve(web_app, host='0.0.0.0', port=port)

# ---------- মেইন মেনু বাটন ----------
def get_main_menu():
    keyboard = [
        [InlineKeyboardButton("🔄 Check Now (Manual)", callback_data="menu_check")],
        [InlineKeyboardButton("📋 All IP & Pass", callback_data="show_all_pass")],
        [InlineKeyboardButton("🔧 Fix Dates", callback_data="menu_fixdates")],
        [InlineKeyboardButton("📊 Bot Status", callback_data="menu_status")]
    ]
    return InlineKeyboardMarkup(keyboard)

# ---------- গুগল শিট ও স্টেট ----------
def get_data_sheet():
    gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
    sh = gc.open_by_key(SPREADSHEET_ID)
    return sh.worksheet(DATA_SHEET_NAME)

def get_state_sheet():
    gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
    sh = gc.open_by_key(SPREADSHEET_ID)
    try:
        return sh.worksheet(STATE_SHEET_NAME)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=STATE_SHEET_NAME, rows=1, cols=1)

def load_state():
    try:
        ws = get_state_sheet()
        val = ws.cell(1, 1).value
        if val: return json.loads(val)
    except Exception as e: 
        print(f"State read failed: {e}", flush=True)
    return {"lines": {}, "mikrotik_secrets": {}, "warned_dates": {}}

def save_state(state):
    try:
        ws = get_state_sheet()
        ws.update('A1', json.dumps(state, ensure_ascii=False))
    except Exception as e: 
        print(f"State save failed: {e}", flush=True)

def load_excel():
    try:
        sheet = get_data_sheet()
        all_values = sheet.get_all_values()
        
        print(f"✅ Google Sheet Connected! Total rows found: {len(all_values)}", flush=True)
        
        if len(all_values) < 4:
            print("❌ Error: Sheet has less than 4 rows.", flush=True)
            return None, None
            
        # হেডার ৩ নাম্বার রো-তে (index 2)
        headers = [str(h).strip().lower() for h in all_values[2]]
        data_rows = all_values[3:]
        
        df = pd.DataFrame(data_rows, columns=headers)
        return df, sheet
    except Exception as e:
        print(f"❌ Google Sheet Connection Failed: {e}", flush=True)
        return None, None

# ---------- মাইক্রোটিক হেল্পার ----------
def get_mikrotik():
    try:
        print(f"⏳ Trying to connect to MikroTik {MIKROTIK_HOST}:{MIKROTIK_PORT}...", flush=True)
        pool = routeros_api.RouterOsApiPool(
            MIKROTIK_HOST, 
            username=MIKROTIK_USER,
            password=MIKROTIK_PASS, 
            port=MIKROTIK_PORT,
            plaintext_login=True
        )
        api = pool.get_api()
        print("✅ MikroTik Connected Successfully!", flush=True)
        return pool, api
    except Exception as e:
        print(f"❌ MikroTik Connection Failed: {e}", flush=True)
        raise e

def normalize(s):
    if s is None: return ""
    return re.sub(r'[\s\-_.]+', '', str(s).strip().lower())

def find_secret(all_secrets, ip_value):
    target = normalize(ip_value)
    if not target: return []
    for s in all_secrets:
        if normalize(s.get('name', '')) == target:
            return [s]
    return []

def enable_line(ip_val):
    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        secrets = find_secret(ppp_secret.get(), ip_val)
        if not secrets:
            pool.disconnect()
            return False, f"❌ MikroTik e `{ip_val}` name e kichu nei"
        for s in secrets:
            ppp_secret.set(id=s['id'], disabled='no')
        pool.disconnect()
        return True, f"🟢 On hoyeche: `{ip_val}`"
    except Exception as e:
        return False, f"❌ Connection Error: {e}"

# ---------- ডেট লজিক ----------
def parse_date_from_string(text):
    if pd.isna(text) or str(text).strip() == "": return None
    m = re.search(r'(\d{1,2})[.\-=/ ](\d{1,2})[.\-=/ ](\d{2,4})', str(text))
    if m:
        d, mo, y = m.groups()
        if len(y) == 2: y = "20" + y
        try: return datetime(int(y), int(mo), int(d))
        except ValueError: return None
    return None

def is_free_line(row):
    cols = ['jan','feb','mar','app','may','jun','jul','aug','sap','oct','nov','dec']
    for c in cols:
        if c in row.index and str(row[c]).strip().lower() == 'free': return True
    return False

def check_and_disable():
    df, _ = load_excel()
    if df is None: return [], 0, 0, []

    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        ppp_active = api.get_resource('/ppp/active')
        all_secrets = ppp_secret.get()
    except Exception as e:
        print("MikroTik connect failed:", e, flush=True)
        return [], 0, 0, []

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    disabled, not_matched, total, free_skip = [], [], 0, 0

    for _, row in df.iterrows():
        ip_val = str(row.get('ip', '')).strip()
        name = str(row.get('name', '')).strip()
        mob = str(row.get('mob', '')).strip()
        date_str = str(row.get('date', '')).strip()

        if not ip_val: continue
        if is_free_line(row): 
            free_skip += 1
            continue
            
        ed = parse_date_from_string(date_str)
        if ed is None: continue

        total += 1

        if today > ed:
            secrets = find_secret(all_secrets, ip_val)
            if not secrets:
                not_matched.append({'ip': ip_val, 'name': name, 'mob': mob, 'date': ed.strftime('%Y-%m-%d')})
                continue
            
            for s in secrets:
                ppp_secret.set(id=s['id'], disabled='yes')
                for act in ppp_active.get(name=s['name']):
                    ppp_active.remove(id=act['id'])
                disabled.append({
                    'ip': ip_val, 'name': name, 'mob': mob,
                    'date': ed.strftime('%Y-%m-%d'), 'ppp_name': s.get('name', '')
                })

    pool.disconnect()
    return disabled, total, free_skip, not_matched

# ---------- পরিবর্তন ডিটেকশন (Notification) ----------
def read_excel_lines():
    df, _ = load_excel()
    if df is None: return None
    return {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}

def read_mikrotik_secrets():
    try:
        pool, api = get_mikrotik()
        ppp = api.get_resource('/ppp/secret')
        result = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
        pool.disconnect()
        return result
    except: return None

def detect_changes(old_state, new_lines, new_secrets):
    old_lines, old_secrets = old_state.get("lines", {}), old_state.get("mikrotik_secrets", {})
    return {
        "added": [{"ip": k, **v} for k, v in new_lines.items() if k not in old_lines],
        "deleted": [{"ip": k, **v} for k, v in old_lines.items() if k not in new_lines],
        "mt_pass_changed": [
            {"name": n, "old": old_secrets[n]["password"], "new": s["password"]}
            for n, s in new_secrets.items()
            if n in old_secrets and old_secrets[n]["password"] != s["password"]
        ],
        "mt_added_detail": {n: new_secrets[n] for n in new_secrets if n not in old_secrets},
        "mt_deleted": [n for n in old_secrets if n not in new_secrets]
    }

async def send_change_notifications(changes):
    bot = Bot(token=TELEGRAM_TOKEN)
    if changes["added"]:
        t = "🆕 **Notun Entry (Excel)**\n" + "\n".join(f"• `{a['ip']}` | {a['name']}" for a in changes["added"])
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
    if changes["mt_pass_changed"]:
        t = "🔑 **Password Change (MikroTik)**\n" + "\n".join(f"• `{p['name']}`: `{p['old']}` ➡️ `{p['new']}`" for p in changes["mt_pass_changed"])
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
    if changes["mt_added_detail"]:
        t = "➕ **Notun PPP Secret**\n" + "\n".join(f"• `{n}` ➡️ Pass: `{d['password']}`" for n, d in changes["mt_added_detail"].items())
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
    if changes["mt_deleted"]:
        t = "➖ **Secret Delete**\n" + "\n".join(f"• `{n}`" for n in changes["mt_deleted"])
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

# ---------- ডেট ফিক্সিং ----------
def fix_all_dates_in_sheet(state):
    df, sheet = load_excel()
    if df is None or 'date' not in df.columns: return 0, [], []

    all_values = sheet.get_all_values()
    if len(all_values) < 4: return 0, [], []
    
    headers = [str(h).strip().lower() for h in all_values[2]]
    try:
        addr_col_idx = headers.index('date') + 1
    except ValueError:
        return 0, [], []

    fixed_records, warn_records = [], []
    old_warned = state.get("warned_dates", {})
    new_warned = {}

    for i, row in enumerate(all_values[3:], start=4):
        if len(row) < addr_col_idx: continue
        old_date = row[addr_col_idx - 1]
        if not old_date or str(old_date).strip() == "": continue

        parsed = parse_date_from_string(old_date)
        if parsed:
            new_date = parsed.strftime("%d.%m.%Y")
            if new_date != old_date:
                try:
                    sheet.update_cell(i, addr_col_idx, new_date)
                    fixed_records.append({"row": i, "old": old_date, "new": new_date})
                except: pass
        else:
            if str(old_date).lower() != 'free':
                row_key = str(i)
                if old_warned.get(row_key) != str(old_date):
                    warn_records.append({"row": i, "old": old_date})
                new_warned[row_key] = str(old_date)

    state["warned_dates"] = new_warned
    return len(fixed_records), fixed_records, warn_records

# ---------- বাটন ও রিপোর্ট হ্যান্ডলার ----------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    await query.answer("Processing...")

    if data.startswith("on|"):
        ip_val = data.split("|")[1]
        ok, msg = await asyncio.to_thread(enable_line, ip_val)
        await query.edit_message_text(msg, parse_mode="Markdown")

    elif data == "menu_check":
        disabled, total, free_skip, not_matched = await asyncio.to_thread(check_and_disable)
        await send_report(query.message, disabled, total, free_skip, not_matched)

    elif data == "show_all_pass":
        try:
            pool, api = get_mikrotik()
            all_secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
        except Exception as e:
            await query.message.reply_text(f"❌ MikroTik Connection Failed: {e}")
            return
        
        chunk = f"📋 **Sob PPP Secret** (Total: {len(all_secrets)})\n\n"
        for s in all_secrets:
            line = f"• `{s.get('name')}` ➡️ `{s.get('password')}`\n"
            if len(chunk) + len(line) > 3800:
                await query.message.reply_text(chunk, parse_mode="Markdown")
                chunk = line
            else: chunk += line
        if chunk.strip(): await query.message.reply_text(chunk, parse_mode="Markdown")

    elif data == "menu_fixdates":
        state = load_state()
        cnt, fixed, warn = await asyncio.to_thread(fix_all_dates_in_sheet, state)
        save_state(state)
        await query.message.reply_text(f"🔧 **Fix Dates Complete**\n✅ Fixed: {cnt}\n⚠️ Warning: {len(warn)}", parse_mode="Markdown")

    elif data == "menu_status":
        await query.message.reply_text(f"🤖 **Bot Status**\n🟢 Running\n⏰ Off Time: `{OFF_TIME}`\n🔄 Interval: `{WATCH_INTERVAL}s`\n🖥️ MikroTik Port: `{MIKROTIK_PORT}`", parse_mode="Markdown")

async def send_report(msg_obj, disabled_list, total_checked, free_skipped, not_matched):
    text = f"🌙 **Report** | 📅 {datetime.now().strftime('%d-%m-%Y')}\n\n"
    text += f"🔍 Check: {total_checked} | 🆓 Free: {free_skipped} | 🔴 Off: {len(disabled_list)}\n\n"
    if disabled_list:
        text += "**🔴 Bondho Kora Hoyeche:**\n"
        for item in disabled_list:
            text += f"• `{item['ip']}` | {item['name']} | 📅 {item['date']}\n"
    if not_matched:
        text += "\n**⚠️ Excel e ache, MikroTik e nei:**\n"
        for item in not_matched:
            text += f"• `{item['ip']}` | {item['name']}\n"
    if not disabled_list and not not_matched:
        text += "✅ Aj kichu off hoyni."
    
    kb = [[InlineKeyboardButton(f"🟢 On {item['ip']}", callback_data=f"on|{item['ip']}")] for item in disabled_list[:8]]
    kb.append([InlineKeyboardButton("🔙 Main Menu", callback_data="menu_status")])
    
    await msg_obj.reply_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print(f"Received /start from {update.effective_chat.id}", flush=True)
    await update.message.reply_text(
        "👋 স্বাগতম! নিচের বাটনগুলো ব্যবহার করুন:",
        reply_markup=get_main_menu()
    )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print(f"Received message: {update.message.text} from {update.effective_chat.id}", flush=True)
    await update.message.reply_text(
        "🤖 আপনি লিখেছেন: " + update.message.text + "\nমেইন মেনু ব্যবহার করুন:",
        reply_markup=get_main_menu()
    )

# ---------- জবস (Scheduled Tasks) ----------
async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    print(f"⏰ {datetime.now()} — Auto Check Start", flush=True)
    state = load_state()
    await asyncio.to_thread(fix_all_dates_in_sheet, state)
    disabled, total, free_skip, not_matched = await asyncio.to_thread(check_and_disable)
    
    class FakeMsg:
        async def reply_text(self, text, **kwargs):
            await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, **kwargs)
            
    await send_report(FakeMsg(), disabled, total, free_skip, not_matched)
    save_state(state)

async def watch_job(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    new_lines = read_excel_lines()
    new_secrets = read_mikrotik_secrets()
    
    if new_lines is not None and new_secrets is not None:
        changes = detect_changes(state, new_lines, new_secrets)
        if any(len(changes[k]) > 0 for k in changes): 
            await send_change_notifications(changes)
        state["lines"], state["mikrotik_secrets"] = new_lines, new_secrets
        save_state(state)

# ---------- মেইন ফাংশন ----------
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    app.job_queue.run_daily(daily_job, time=datetime.strptime(OFF_TIME, "%H:%M").time())
    app.job_queue.run_repeating(watch_job, interval=WATCH_INTERVAL, first=10)

    print("🤖 Bot Started! Waiting for buttons...", flush=True)
    
    Thread(target=run_web, daemon=True).start()
    
    app.run_polling()

if __name__ == "__main__":
    main()
