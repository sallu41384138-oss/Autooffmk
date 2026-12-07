import os
import json
import re
import asyncio
import gspread
import pandas as pd
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from dateutil import parser as date_parser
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

TZ = pytz.timezone('Asia/Dhaka')
# =============================================

# ---------- Flask ডামি পোর্ট ----------
web_app = Flask(__name__)

@web_app.route('/')
def health_check():
    return "Bot is running perfectly!", 200

def run_web():
    port = int(os.environ.get("PORT", 8080))
    serve(web_app, host='0.0.0.0', port=port)

# ---------- মেইন মেনু বাটন ----------
def get_main_menu():
    keyboard = [
        [InlineKeyboardButton("🔄 ম্যানুয়াল চেক করুন", callback_data="menu_check"),
         InlineKeyboardButton("🔄 ডেটা সিঙ্ক করুন", callback_data="menu_sync")],
        [InlineKeyboardButton("📋 সকল আইপি ও পাসওয়ার্ড", callback_data="show_all_pass"),
         InlineKeyboardButton("⚠️ মেয়াদ শেষের তালিকা", callback_data="menu_expiry")],
        [InlineKeyboardButton("🔴 বন্ধ থাকা আইপি", callback_data="menu_offline"),
         InlineKeyboardButton("🔧 তারিখ ঠিক করুন", callback_data="menu_fixdates")],
        [InlineKeyboardButton("📅 আজকের মেয়াদ শেষ", callback_data="menu_today_expiry"),
         InlineKeyboardButton("🧪 পারমিশন টেস্ট করুন", callback_data="menu_test_write")],
        [InlineKeyboardButton("📊 বটের অবস্থা", callback_data="menu_status")]
    ]
    return InlineKeyboardMarkup(keyboard)

# ---------- গুগল শিট ----------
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
        return sh.add_worksheet(title=STATE_SHEET_NAME, rows=1, cols=4)

# ✅ A, B, C, D কলামে সেভ
def save_state(state):
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        
        try:
            ws = sh.worksheet(STATE_SHEET_NAME)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=STATE_SHEET_NAME, rows=1, cols=4)
            
        ws.clear()
        ws.append_row(["Type", "IP", "Name", "Password/Data"])
        
        rows_data = []
        for k, v in state.get("lines", {}).items():
            rows_data.append(["L", k, v.get('name', ''), ""])
        for k, v in state.get("mikrotik_secrets", {}).items():
            rows_data.append(["S", k, "", v.get('password', '')])
        for k, v in state.get("expiry_warned", {}).items():
            rows_data.append(["E", k, "", str(v)])
            
        if rows_data:
            ws.update(values=rows_data, range_name="A2", value_input_option="USER_ENTERED")
            
        return None
    except Exception as e: 
        return str(e)

def load_state():
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        ws = sh.worksheet(STATE_SHEET_NAME)
        
        all_rows = ws.get_all_values()
        if len(all_rows) <= 1: 
            return {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}
        
        state = {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}
        
        for row in all_rows[1:]:
            if len(row) >= 3:
                row_type = row[0]
                ip_val = row[1]
                name = row[2]
                extra_data = row[3] if len(row) > 3 else ""
                
                if row_type == "L":
                    state["lines"][ip_val] = {"name": name}
                elif row_type == "S":
                    state["mikrotik_secrets"][ip_val] = {"password": extra_data}
                elif row_type == "E":
                    state["expiry_warned"][ip_val] = (extra_data == "True")
                    
        return state
    except Exception as e: 
        print("State read error:", e)
    return {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}

def load_excel():
    try:
        sheet = get_data_sheet()
        all_values = sheet.get_all_values()
        if len(all_values) < 5: 
            return None, None, 0, "শিটে পর্যাপ্ত ডেটা নেই"
        
        headers = [str(h).strip().lower() for h in all_values[2]]
        if 'ip' not in headers:
             return None, None, 0, "শিটের ৩ নম্বর রো-তে 'ip' কলাম পাওয়া যায়নি"
             
        data_rows = all_values[4:] 
        
        ip_idx = headers.index('ip')
        total_ips = sum(1 for row in data_rows if len(row) > ip_idx and str(row[ip_idx]).strip() != "")
        
        df = pd.DataFrame(data_rows, columns=headers)
        return df, sheet, total_ips, None
    except Exception as e:
        return None, None, 0, str(e)

# ---------- মাইক্রোটিক ----------
def get_mikrotik():
    pool = routeros_api.RouterOsApiPool(
        MIKROTIK_HOST, username=MIKROTIK_USER,
        password=MIKROTIK_PASS, port=MIKROTIK_PORT, plaintext_login=True
    )
    return pool, pool.get_api()

def normalize(s):
    if s is None: return ""
    return re.sub(r'[\s\-_.]+', '', str(s).strip().lower())

def enable_line(ip_val):
    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        secrets = [s for s in ppp_secret.get() if normalize(s.get('name', '')) == normalize(ip_val)]
        if not secrets:
            pool.disconnect()
            return False, f"❌ মাইক্রোটিকে `{ip_val}` পাওয়া যায়নি।"
        for s in secrets:
            ppp_secret.set(id=s['id'], disabled='no')
        pool.disconnect()
        return True, f"🟢 সফলভাবে চালু করা হয়েছে: `{ip_val}`"
    except Exception as e:
        return False, f"❌ সংযোগে সমস্যা: {e}"

# ---------- ডেট পার্সার ----------
def parse_date_from_string(text):
    if pd.isna(text) or str(text).strip() == "": return None
    s = str(text).strip()
    m = re.search(r'(\d{1,2})[.\-=/ ](\d{1,2})[.\-=/ ](\d{2,4})', s)
    if m:
        d, mo, y = m.groups()
        if len(y) == 2: 
            y = "20" + y
        try: 
            return datetime(int(y), int(mo), int(d))
        except ValueError: 
            return None
    try: 
        return date_parser.parse(s)
    except: 
        return None

def is_free_line(row):
    cols = ['jan','feb','mar','app','may','jun','jul','aug','sap','oct','nov','dec']
    for c in cols:
        if c in row.index and str(row[c]).strip().lower() == 'free': return True
    return False

def check_and_disable():
    df, _, total_ips, err = load_excel()
    if df is None: 
        return [], total_ips, 0, [], f"শিট এরর: {err}"

    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        ppp_active = api.get_resource('/ppp/active')
        all_secrets = ppp_secret.get()
    except Exception as e:
        return [], total_ips, 0, [], f"মাইক্রোটিক এরর: {e}"

    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    disabled, not_matched, free_skip = [], [], 0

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

        expiry_date = ed + relativedelta(months=1)
        
        if today >= expiry_date:
            secrets = [s for s in all_secrets if normalize(s.get('name', '')) == normalize(ip_val)]
            if not secrets:
                not_matched.append({'ip': ip_val, 'name': name, 'mob': mob, 'date': expiry_date.strftime('%d-%m-%Y')})
                continue
            for s in secrets:
                ppp_secret.set(id=s['id'], disabled='yes')
                for act in ppp_active.get(name=s['name']):
                    ppp_active.remove(id=act['id'])
                disabled.append({'ip': ip_val, 'name': name, 'mob': mob, 'date': expiry_date.strftime('%d-%m-%Y')})

    pool.disconnect()
    return disabled, total_ips, free_skip, not_matched, None

# ---------- ডেট ফিক্সিং ----------
def fix_all_dates_in_sheet(state):
    df, sheet, total_ips, err = load_excel()
    if df is None: return 0, [], [], total_ips, f"শিট এরর: {err}"

    all_values = sheet.get_all_values()
    if len(all_values) < 5: return 0, [], [], total_ips, "শিটে পর্যাপ্ত ডেটা নেই"
    
    headers = [str(h).strip().lower() for h in all_values[2]]
    try:
        addr_col_idx = headers.index('date') + 1
        ip_col_idx = headers.index('ip') + 1
    except ValueError:
        return 0, [], [], total_ips, "শিটে 'ip' বা 'date' কলাম পাওয়া যায়নি"

    fixed_records, missing_date_records, warn_records = [], [], []
    write_errors = []
    old_warned = state.get("warned_dates", {})
    new_warned = {}

    for i, row in enumerate(all_values[4:], start=5):
        if len(row) < addr_col_idx or len(row) < ip_col_idx: continue
        ip_val = row[ip_col_idx - 1]
        old_date = row[addr_col_idx - 1]

        if not ip_val: continue 

        if not old_date or str(old_date).strip() == "":
            missing_date_records.append({"row": i, "ip": ip_val})
            continue

        parsed = parse_date_from_string(old_date)
        if parsed:
            new_date = parsed.strftime("%d.%m.%Y")
            if new_date != old_date:
                try:
                    sheet.update_cell(i, addr_col_idx, new_date)
                    fixed_records.append({"row": i, "ip": ip_val, "old": old_date, "new": new_date})
                except Exception as e: 
                    write_errors.append({"row": i, "ip": ip_val, "error": str(e)})
        else:
            if str(old_date).lower() != 'free':
                row_key = str(i)
                if old_warned.get(row_key) != str(old_date):
                    warn_records.append({"row": i, "ip": ip_val, "old": old_date})
                new_warned[row_key] = str(old_date)

    state["warned_dates"] = new_warned
    
    err_msg = None
    if write_errors:
        err_msg = f"{len(write_errors)} টি সারিতে তারিখ লেখা সম্ভব হয়নি। ১ম এরর: {write_errors[0]['error']}"

    return len(fixed_records), fixed_records, missing_date_records, warn_records, err_msg

# ---------- বাটন হ্যান্ডলার ----------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    await query.answer("প্রসেস হচ্ছে...")

    if data.startswith("on|"):
        ip_val = data.split("|")[1]
        ok, msg = await asyncio.to_thread(enable_line, ip_val)
        await query.edit_message_text(msg, parse_mode="Markdown")

    elif data == "menu_check":
        disabled, total, free_skip, not_matched, err = await asyncio.to_thread(check_and_disable)
        if err:
            await query.message.reply_text(f"❌ **চেক এরর:**\n{err}", parse_mode="Markdown")
            return
        await send_report(query.message, disabled, total, free_skip, not_matched)

    elif data == "menu_sync":
        await query.message.reply_text("⏳ ডেটা সিঙ্ক করা হচ্ছে, অপেক্ষা করুন...")
        try:
            state = load_state()
            df, _, _, err = await asyncio.to_thread(load_excel)
            
            if err:
                await query.message.reply_text(f"❌ **শিট এরর:**\n{err}", parse_mode="Markdown")
                return

            if df is not None:
                new_lines = {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}
                
                mik_err = None
                try:
                    pool, api = get_mikrotik()
                    ppp = api.get_resource('/ppp/secret')
                    new_secrets = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
                    pool.disconnect()
                except Exception as e:
                    new_secrets = state.get("mikrotik_secrets", {})
                    mik_err = str(e)
                
                state["lines"] = new_lines
                state["mikrotik_secrets"] = new_secrets
                
                state_err = save_state(state)
                
                msg = f"✅ ডেটা সিঙ্ক হয়েছে!\n📊 'am internet' থেকে {len(new_lines)} টি আইপি রিড করা হয়েছে।\n"
                
                if state_err:
                    msg = f"⚠️ **ডেটা রিড হয়েছে, কিন্তু 'old info' তে সেভ করা যায়নি!**\n\n❌ **এরর:** {state_err}"
                else:
                    msg += "💾 'old info' তে সফলভাবে সেভ করা হয়েছে।"
                    if mik_err:
                        msg += f"\n\n⚠️ **তবে মাইক্রোটিক কানেক্ট হয়নি:**\n{mik_err}"
                
                await query.message.reply_text(msg, parse_mode="Markdown")
            else:
                await query.message.reply_text("❌ শিট থেকে ডেটা রিড করা যায়নি।")
        except Exception as e:
            await query.message.reply_text(f"❌ **সিঙ্ক এরর:**\n{e}", parse_mode="Markdown")

    # ✅ মেয়াদ শেষের তালিকা (ইউজার ইনপুট)
    elif data == "menu_expiry":
        await query.message.reply_text("📅 **অনুগ্রহ করে দিন এবং মাস লিখুন (DD-MM ফরম্যাটে)**\n\nযেমন: `31-12` লিখে পাঠান।")
        context.user_data['waiting_for_expiry_date'] = True

    elif data == "menu_today_expiry":
        df, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await query.message.reply_text(f"❌ **শিট এরর:**\n{err}", parse_mode="Markdown")
            return
        if df is None: return
        
        today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        expired_today = []
        
        for _, row in df.iterrows():
            ip_val = str(row.get('ip', '')).strip()
            name = str(row.get('name', '')).strip()
            date_str = str(row.get('date', '')).strip()
            if not ip_val: continue
            
            ed = parse_date_from_string(date_str)
            if not ed: continue
                
            expiry_date = ed + relativedelta(months=1)
            if expiry_date.date() == today.date():
                expired_today.append(f"• `{ip_val}` | {name}")
        
        if expired_today:
            msg = "⚠️ **আজকের মেয়াদ শেষ (১ মাস পূর্ণ):**\n\n" + "\n".join(expired_today)
        else:
            msg = "✅ আজ কোনো আইপির মেয়াদ শেষ হয়নি।"
        await query.message.reply_text(msg, parse_mode="Markdown")

    elif data == "menu_test_write":
        await query.message.reply_text("⏳ রাইট পারমিশন টেস্ট করা হচ্ছে...")
        try:
            def test_write():
                ws = get_state_sheet()
                ws.update([["Test Write Success"]], "B1")
                return True
            
            await asyncio.to_thread(test_write)
            await query.message.reply_text("✅ **সফল!** বট সফলভাবে 'old info' ট্যাবে ডেটা লিখতে পেরেছে।")
        except Exception as e:
            await query.message.reply_text(f"❌ **রাইট পারমিশন ব্যর্থ:**\n{e}")

    elif data == "show_all_pass":
        try:
            pool, api = get_mikrotik()
            all_secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
        except Exception as e:
            await query.message.reply_text(f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}", parse_mode="Markdown")
            return
        
        chunk = f"📋 **সকল পিপিপি সিক্রেট** (মোট: {len(all_secrets)} টি)\n\n"
        for s in all_secrets:
            line = f"• `{s.get('name')}` ➡️ `{s.get('password')}`\n"
            if len(chunk) + len(line) > 3800:
                await query.message.reply_text(chunk, parse_mode="Markdown")
                chunk = line
            else: chunk += line
        if chunk.strip(): await query.message.reply_text(chunk, parse_mode="Markdown")

    elif data == "menu_offline":
        try:
            pool, api = get_mikrotik()
            secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
            offline = [s.get('name') for s in secrets if str(s.get('disabled', 'false')).lower() in ('true', 'yes')]
            if offline:
                chunk = f"🔴 **বর্তমানে বন্ধ থাকা আইপি** (মোট: {len(offline)} টি):\n\n"
                for ip in offline:
                    line = f"• `{ip}`\n"
                    if len(chunk) + len(line) > 3800:
                        await query.message.reply_text(chunk, parse_mode="Markdown")
                        chunk = line
                    else: chunk += line
                if chunk.strip(): await query.message.reply_text(chunk, parse_mode="Markdown")
            else:
                await query.message.reply_text("✅ বর্তমানে সব আইপি চালু আছে।")
        except Exception as e:
            await query.message.reply_text(f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}", parse_mode="Markdown")

    elif data == "menu_fixdates":
        state = load_state()
        cnt, fixed, missing, warn, err = await asyncio.to_thread(fix_all_dates_in_sheet, state)
        save_state(state)
        
        msg = f"🔧 **তারিখ সংশোধন রিপোর্ট**\n"
        if err:
            msg += f"\n❌ **সতর্কতা:** {err}\n"
            
        msg += f"📊 **শিটে মোট আইপি:** {cnt + len(missing) + len(warn)} টি\n\n" 
        
        if cnt > 0:
            msg += f"✅ **সংশোধিত ({cnt}):**\n"
            for r in fixed:
                msg += f"• `{r['ip']}`: {r['old']} ➡️ {r['new']}\n"
            msg += "\n"

        if missing:
            msg += f"⚠️ **তারিখ নেই ({len(missing)}):**\n"
            for r in missing:
                msg += f"• `{r['ip']}` (সারি {r['row']})\n"
            msg += "\n"

        if warn:
            msg += f"❌ **ভুল তারিখ ({len(warn)}):**\n"
            for r in warn:
                msg += f"• `{r['ip']}`: {r['old']}\n"

        if cnt == 0 and not missing and not warn and not err:
            msg += "✅ সব তারিখ সঠিক আছে!"
            
        for i in range(0, len(msg), 4000):
            await query.message.reply_text(msg[i:i+4000], parse_mode="Markdown")

    elif data == "menu_status":
        _, _, total_ips, err = await asyncio.to_thread(load_excel)
        now_tz = datetime.now(TZ)
        msg = f"🤖 **বটের অবস্থা**\n🟢 চলমান\n"
        if err:
            msg += f"❌ **শিট এরর:** {err}\n"
        else:
            msg += f"📊 শিটে মোট আইপি: `{total_ips}` টি\n"
        msg += f"⏰ বর্তমান সময় (ঢাকা): `{now_tz.strftime('%I:%M %p, %d-%m-%Y')}`\n"
        msg += f"⏰ বন্ধ হওয়ার সময়: `{OFF_TIME}`"
        await query.message.reply_text(msg, parse_mode="Markdown")

async def send_report(msg_obj, disabled_list, total_checked, free_skipped, not_matched):
    now_tz = datetime.now(TZ)
    text = f"🌙 **দৈনিক রিপোর্ট** | 📅 {now_tz.strftime('%d-%m-%Y')}\n\n"
    text += f"🔍 **শিটে মোট আইপি:** {total_checked} টি\n"
    text += f"🆓 ফ্রি লাইন: {free_skipped} | 🔴 বন্ধ করা হয়েছে: {len(disabled_list)}\n\n"
    
    if disabled_list:
        text += "**🔴 বন্ধ করা হয়েছে (১ মাস পূর্ণ):**\n"
        for item in disabled_list:
            text += f"• `{item['ip']}` | {item['name']} | মেয়াদ: {item['date']}\n"
            
    if not_matched:
        text += "\n**⚠️ এক্সেলে আছে, কিন্তু মাইক্রোটিকে নেই:**\n"
        for item in not_matched:
            text += f"• `{item['ip']}` | {item['name']}\n"
            
    if not disabled_list and not not_matched:
        text += "✅ আজ কোনো নতুন আইপি বন্ধ হয়নি।"
    
    kb = [[InlineKeyboardButton(f"🟢 চালু করুন {item['ip']}", callback_data=f"on|{item['ip']}")] for item in disabled_list[:8]]
    kb.append([InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")])
    
    await msg_obj.reply_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 স্বাগতম! নিচের বাটনগুলো ব্যবহার করুন:", reply_markup=get_main_menu())

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    
    # ✅ ইউজার ইনপুট চেক (মেয়াদ শেষের তারিখ)
    if context.user_data.get('waiting_for_expiry_date'):
        context.user_data['waiting_for_expiry_date'] = False
        
        try:
            # DD-MM ফরম্যাট পার্স করা
            target_date_obj = datetime.strptime(text, "%d-%m")
            
            df, _, _, err = await asyncio.to_thread(load_excel)
            if err or df is None:
                await update.message.reply_text("❌ ডেটা রিড করা সম্ভব হয়নি।")
                return
                
            expiring = []
            for _, row in df.iterrows():
                ip_val = str(row.get('ip', '')).strip()
                name = str(row.get('name', '')).strip()
                date_str = str(row.get('date', '')).strip()
                if not ip_val: continue
                
                ed = parse_date_from_string(date_str)
                if not ed: continue
                    
                expiry_date = ed + relativedelta(months=1)
                
                # শুধু দিন এবং মাস মিলিয়ে দেখা (বছর উপেক্ষা করে)
                if expiry_date.day == target_date_obj.day and expiry_date.month == target_date_obj.month:
                    expiring.append(f"• `{ip_val}` | {name} | মূল তারিখ: {ed.strftime('%d-%m-%Y')}")
            
            if expiring:
                msg = f"📅 **{target_date_obj.strftime('%d-%m')} তারিখে (যেকোনো বছর) মেয়াদ শেষ হবে:**\n\n" + "\n".join(expiring)
            else:
                msg = f"✅ {target_date_obj.strftime('%d-%m')} তারিখে কোনো আইপির মেয়াদ শেষ হবে না।"
            await update.message.reply_text(msg, parse_mode="Markdown")
            
        except ValueError:
            await update.message.reply_text("❌ **ভুল ফরম্যাট!** অনুগ্রহ করে দিন এবং মাস DD-MM ফরম্যাটে দিন (যেমন: `31-12`)।")
        return

    # যদি সাধারণ মেসেজ হয়, তবে মেইন মেনু দেখাবে
    await update.message.reply_text("🤖 অনুগ্রহ করে মেইন মেনু ব্যবহার করুন:", reply_markup=get_main_menu())

# ---------- জবস ----------
async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    _, _, _, _, err_fix = await asyncio.to_thread(fix_all_dates_in_sheet, state)
    if err_fix:
        bot = Bot(token=TELEGRAM_TOKEN)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **অটো তারিখ ফিক্স এরর:**\n{err_fix}", parse_mode="Markdown")

    disabled, total, free_skip, not_matched, err_chk = await asyncio.to_thread(check_and_disable)
    bot = Bot(token=TELEGRAM_TOKEN)
    
    if err_chk:
         await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **অটো চেক এরর:**\n{err_chk}", parse_mode="Markdown")
         return

    class FakeMsg:
        async def reply_text(self, text, **kwargs):
            await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, **kwargs)
            
    await send_report(FakeMsg(), disabled, total, free_skip, not_matched)
    state_err = save_state(state)
    if state_err:
         await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **old info সেভ এরর:**\n{state_err}", parse_mode="Markdown")

async def watch_job(context: ContextTypes.DEFAULT_TYPE):
    print("⏳ [Watch Job] Checking for updates...", flush=True)
    state = load_state()
    
    df, _, _, err = await asyncio.to_thread(load_excel)
    if err: 
        print(f"❌ [Watch Job] Excel Error: {err}", flush=True)
        return
        
    new_lines = {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}
    if not new_lines: return

    try:
        pool, api = get_mikrotik()
        ppp = api.get_resource('/ppp/secret')
        new_secrets = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
        pool.disconnect()
    except:
        new_secrets = state.get("mikrotik_secrets", {})

    old_lines = state.get("lines", {})
    added = [{"ip": k, **v} for k, v in new_lines.items() if k not in old_lines]
    deleted = [{"ip": k, **v} for k, v in old_lines.items() if k not in new_lines]

    if not old_lines:
        print("🔄 First time sync. Saving all entries to 'old info'...", flush=True)
    elif added:
        print(f"✅ Found {len(added)} new entries!", flush=True)
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🆕 **নতুন এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{a['ip']}` | নাম: {a['name']}" for a in added[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    if deleted:
        print(f"🗑️ Found {len(deleted)} deleted entries!", flush=True)
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🗑️ **ডিলিট হওয়া এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{d['ip']}` | নাম: {d['name']}" for d in deleted[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    old_secrets = state.get("mikrotik_secrets", {})
    pass_changed = [{"name": n, "old": old_secrets[n]["password"], "new": s["password"]} for n, s in new_secrets.items() if n in old_secrets and old_secrets[n].get("password") != s.get("password")]
    if pass_changed:
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🔑 **পাসওয়ার্ড পরিবর্তন (মাইক্রোটিক)**\n\n" + "\n".join(f"• `{p['name']}`\n  পুরোনো: `{p['old']}`\n  নতুন: `{p['new']}`" for p in pass_changed)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    mt_added = [n for n in new_secrets if n not in old_secrets]
    if mt_added:
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "➕ **নতুন পিপিপি সিক্রেট**\n\n" + "\n".join(f"• `{n}` ➡️ পাসওয়ার্ড: `{new_secrets[n]['password']}`" for n in mt_added)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    # ✅ বারবার ওয়ার্নিং বন্ধ করার লজিক
    expiry_warned = state.get("expiry_warned", {})
    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    
    for _, row in df.iterrows():
        ip_val = str(row.get('ip', '')).strip()
        name = str(row.get('name', '')).strip()
        date_str = str(row.get('date', '')).strip()
        if not ip_val: continue
        
        ed = parse_date_from_string(date_str)
        if not ed: continue
        
        expiry_date = ed + relativedelta(months=1)
        days_left = (expiry_date - today).days
        
        if 0 <= days_left <= 3:
            warn_key = f"{ip_val}_{expiry_date.strftime('%Y-%m')}"
            if warn_key not in expiry_warned:
                bot = Bot(token=TELEGRAM_TOKEN)
                t = f"⚠️ **মেয়াদ শেষের সতর্কবার্তা**\n\n• আইপি: `{ip_val}`\n• নাম: {name}\n• মেয়াদ শেষ হবে: {expiry_date.strftime('%d-%m-%Y')}\n\n⏳ আর মাত্র **{days_left} দিন** বাকি আছে!"
                await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
                
                # ✅ ডিকশনারিতে সেভ করা (যাতে পরেরবার আর না আসে)
                expiry_warned[warn_key] = True

    state["lines"] = new_lines
    state["mikrotik_secrets"] = new_secrets
    state["expiry_warned"] = expiry_warned
    
    state_err = await asyncio.to_thread(save_state, state)
    if state_err:
        bot = Bot(token=TELEGRAM_TOKEN)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **old info আপডেট এরর:**\n{state_err}", parse_mode="Markdown")

# ---------- মেইন ----------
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
    main()import os
import json
import re
import asyncio
import gspread
import pandas as pd
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from dateutil import parser as date_parser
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

TZ = pytz.timezone('Asia/Dhaka')
# =============================================

# ---------- Flask ডামি পোর্ট ----------
web_app = Flask(__name__)

@web_app.route('/')
def health_check():
    return "Bot is running perfectly!", 200

def run_web():
    port = int(os.environ.get("PORT", 8080))
    serve(web_app, host='0.0.0.0', port=port)

# ---------- মেইন মেনু বাটন ----------
def get_main_menu():
    keyboard = [
        [InlineKeyboardButton("🔄 ম্যানুয়াল চেক করুন", callback_data="menu_check"),
         InlineKeyboardButton("🔄 ডেটা সিঙ্ক করুন", callback_data="menu_sync")],
        [InlineKeyboardButton("📋 সকল আইপি ও পাসওয়ার্ড", callback_data="show_all_pass"),
         InlineKeyboardButton("⚠️ মেয়াদ শেষের তালিকা", callback_data="menu_expiry")],
        [InlineKeyboardButton("🔴 বন্ধ থাকা আইপি", callback_data="menu_offline"),
         InlineKeyboardButton("🔧 তারিখ ঠিক করুন", callback_data="menu_fixdates")],
        [InlineKeyboardButton("📅 আজকের মেয়াদ শেষ", callback_data="menu_today_expiry"),
         InlineKeyboardButton("🧪 পারমিশন টেস্ট করুন", callback_data="menu_test_write")],
        [InlineKeyboardButton("📊 বটের অবস্থা", callback_data="menu_status")]
    ]
    return InlineKeyboardMarkup(keyboard)

# ---------- গুগল শিট ----------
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
        return sh.add_worksheet(title=STATE_SHEET_NAME, rows=1, cols=4)

# ✅ A, B, C, D কলামে সেভ
def save_state(state):
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        
        try:
            ws = sh.worksheet(STATE_SHEET_NAME)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=STATE_SHEET_NAME, rows=1, cols=4)
            
        ws.clear()
        ws.append_row(["Type", "IP", "Name", "Password/Data"])
        
        rows_data = []
        for k, v in state.get("lines", {}).items():
            rows_data.append(["L", k, v.get('name', ''), ""])
        for k, v in state.get("mikrotik_secrets", {}).items():
            rows_data.append(["S", k, "", v.get('password', '')])
        for k, v in state.get("expiry_warned", {}).items():
            rows_data.append(["E", k, "", str(v)])
            
        if rows_data:
            ws.update(values=rows_data, range_name="A2", value_input_option="USER_ENTERED")
            
        return None
    except Exception as e: 
        return str(e)

def load_state():
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        ws = sh.worksheet(STATE_SHEET_NAME)
        
        all_rows = ws.get_all_values()
        if len(all_rows) <= 1: 
            return {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}
        
        state = {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}
        
        for row in all_rows[1:]:
            if len(row) >= 3:
                row_type = row[0]
                ip_val = row[1]
                name = row[2]
                extra_data = row[3] if len(row) > 3 else ""
                
                if row_type == "L":
                    state["lines"][ip_val] = {"name": name}
                elif row_type == "S":
                    state["mikrotik_secrets"][ip_val] = {"password": extra_data}
                elif row_type == "E":
                    state["expiry_warned"][ip_val] = (extra_data == "True")
                    
        return state
    except Exception as e: 
        print("State read error:", e)
    return {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}}

def load_excel():
    try:
        sheet = get_data_sheet()
        all_values = sheet.get_all_values()
        if len(all_values) < 5: 
            return None, None, 0, "শিটে পর্যাপ্ত ডেটা নেই"
        
        headers = [str(h).strip().lower() for h in all_values[2]]
        if 'ip' not in headers:
             return None, None, 0, "শিটের ৩ নম্বর রো-তে 'ip' কলাম পাওয়া যায়নি"
             
        data_rows = all_values[4:] 
        
        ip_idx = headers.index('ip')
        total_ips = sum(1 for row in data_rows if len(row) > ip_idx and str(row[ip_idx]).strip() != "")
        
        df = pd.DataFrame(data_rows, columns=headers)
        return df, sheet, total_ips, None
    except Exception as e:
        return None, None, 0, str(e)

# ---------- মাইক্রোটিক ----------
def get_mikrotik():
    pool = routeros_api.RouterOsApiPool(
        MIKROTIK_HOST, username=MIKROTIK_USER,
        password=MIKROTIK_PASS, port=MIKROTIK_PORT, plaintext_login=True
    )
    return pool, pool.get_api()

def normalize(s):
    if s is None: return ""
    return re.sub(r'[\s\-_.]+', '', str(s).strip().lower())

def enable_line(ip_val):
    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        secrets = [s for s in ppp_secret.get() if normalize(s.get('name', '')) == normalize(ip_val)]
        if not secrets:
            pool.disconnect()
            return False, f"❌ মাইক্রোটিকে `{ip_val}` পাওয়া যায়নি।"
        for s in secrets:
            ppp_secret.set(id=s['id'], disabled='no')
        pool.disconnect()
        return True, f"🟢 সফলভাবে চালু করা হয়েছে: `{ip_val}`"
    except Exception as e:
        return False, f"❌ সংযোগে সমস্যা: {e}"

# ---------- ডেট পার্সার ----------
def parse_date_from_string(text):
    if pd.isna(text) or str(text).strip() == "": return None
    s = str(text).strip()
    m = re.search(r'(\d{1,2})[.\-=/ ](\d{1,2})[.\-=/ ](\d{2,4})', s)
    if m:
        d, mo, y = m.groups()
        if len(y) == 2: 
            y = "20" + y
        try: 
            return datetime(int(y), int(mo), int(d))
        except ValueError: 
            return None
    try: 
        return date_parser.parse(s)
    except: 
        return None

def is_free_line(row):
    cols = ['jan','feb','mar','app','may','jun','jul','aug','sap','oct','nov','dec']
    for c in cols:
        if c in row.index and str(row[c]).strip().lower() == 'free': return True
    return False

def check_and_disable():
    df, _, total_ips, err = load_excel()
    if df is None: 
        return [], total_ips, 0, [], f"শিট এরর: {err}"

    try:
        pool, api = get_mikrotik()
        ppp_secret = api.get_resource('/ppp/secret')
        ppp_active = api.get_resource('/ppp/active')
        all_secrets = ppp_secret.get()
    except Exception as e:
        return [], total_ips, 0, [], f"মাইক্রোটিক এরর: {e}"

    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    disabled, not_matched, free_skip = [], [], 0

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

        expiry_date = ed + relativedelta(months=1)
        
        if today >= expiry_date:
            secrets = [s for s in all_secrets if normalize(s.get('name', '')) == normalize(ip_val)]
            if not secrets:
                not_matched.append({'ip': ip_val, 'name': name, 'mob': mob, 'date': expiry_date.strftime('%d-%m-%Y')})
                continue
            for s in secrets:
                ppp_secret.set(id=s['id'], disabled='yes')
                for act in ppp_active.get(name=s['name']):
                    ppp_active.remove(id=act['id'])
                disabled.append({'ip': ip_val, 'name': name, 'mob': mob, 'date': expiry_date.strftime('%d-%m-%Y')})

    pool.disconnect()
    return disabled, total_ips, free_skip, not_matched, None

# ---------- ডেট ফিক্সিং ----------
def fix_all_dates_in_sheet(state):
    df, sheet, total_ips, err = load_excel()
    if df is None: return 0, [], [], total_ips, f"শিট এরর: {err}"

    all_values = sheet.get_all_values()
    if len(all_values) < 5: return 0, [], [], total_ips, "শিটে পর্যাপ্ত ডেটা নেই"
    
    headers = [str(h).strip().lower() for h in all_values[2]]
    try:
        addr_col_idx = headers.index('date') + 1
        ip_col_idx = headers.index('ip') + 1
    except ValueError:
        return 0, [], [], total_ips, "শিটে 'ip' বা 'date' কলাম পাওয়া যায়নি"

    fixed_records, missing_date_records, warn_records = [], [], []
    write_errors = []
    old_warned = state.get("warned_dates", {})
    new_warned = {}

    for i, row in enumerate(all_values[4:], start=5):
        if len(row) < addr_col_idx or len(row) < ip_col_idx: continue
        ip_val = row[ip_col_idx - 1]
        old_date = row[addr_col_idx - 1]

        if not ip_val: continue 

        if not old_date or str(old_date).strip() == "":
            missing_date_records.append({"row": i, "ip": ip_val})
            continue

        parsed = parse_date_from_string(old_date)
        if parsed:
            new_date = parsed.strftime("%d.%m.%Y")
            if new_date != old_date:
                try:
                    sheet.update_cell(i, addr_col_idx, new_date)
                    fixed_records.append({"row": i, "ip": ip_val, "old": old_date, "new": new_date})
                except Exception as e: 
                    write_errors.append({"row": i, "ip": ip_val, "error": str(e)})
        else:
            if str(old_date).lower() != 'free':
                row_key = str(i)
                if old_warned.get(row_key) != str(old_date):
                    warn_records.append({"row": i, "ip": ip_val, "old": old_date})
                new_warned[row_key] = str(old_date)

    state["warned_dates"] = new_warned
    
    err_msg = None
    if write_errors:
        err_msg = f"{len(write_errors)} টি সারিতে তারিখ লেখা সম্ভব হয়নি। ১ম এরর: {write_errors[0]['error']}"

    return len(fixed_records), fixed_records, missing_date_records, warn_records, err_msg

# ---------- বাটন হ্যান্ডলার ----------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    await query.answer("প্রসেস হচ্ছে...")

    if data.startswith("on|"):
        ip_val = data.split("|")[1]
        ok, msg = await asyncio.to_thread(enable_line, ip_val)
        await query.edit_message_text(msg, parse_mode="Markdown")

    elif data == "menu_check":
        disabled, total, free_skip, not_matched, err = await asyncio.to_thread(check_and_disable)
        if err:
            await query.message.reply_text(f"❌ **চেক এরর:**\n{err}", parse_mode="Markdown")
            return
        await send_report(query.message, disabled, total, free_skip, not_matched)

    elif data == "menu_sync":
        await query.message.reply_text("⏳ ডেটা সিঙ্ক করা হচ্ছে, অপেক্ষা করুন...")
        try:
            state = load_state()
            df, _, _, err = await asyncio.to_thread(load_excel)
            
            if err:
                await query.message.reply_text(f"❌ **শিট এরর:**\n{err}", parse_mode="Markdown")
                return

            if df is not None:
                new_lines = {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}
                
                mik_err = None
                try:
                    pool, api = get_mikrotik()
                    ppp = api.get_resource('/ppp/secret')
                    new_secrets = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
                    pool.disconnect()
                except Exception as e:
                    new_secrets = state.get("mikrotik_secrets", {})
                    mik_err = str(e)
                
                state["lines"] = new_lines
                state["mikrotik_secrets"] = new_secrets
                
                state_err = save_state(state)
                
                msg = f"✅ ডেটা সিঙ্ক হয়েছে!\n📊 'am internet' থেকে {len(new_lines)} টি আইপি রিড করা হয়েছে।\n"
                
                if state_err:
                    msg = f"⚠️ **ডেটা রিড হয়েছে, কিন্তু 'old info' তে সেভ করা যায়নি!**\n\n❌ **এরর:** {state_err}"
                else:
                    msg += "💾 'old info' তে সফলভাবে সেভ করা হয়েছে।"
                    if mik_err:
                        msg += f"\n\n⚠️ **তবে মাইক্রোটিক কানেক্ট হয়নি:**\n{mik_err}"
                
                await query.message.reply_text(msg, parse_mode="Markdown")
            else:
                await query.message.reply_text("❌ শিট থেকে ডেটা রিড করা যায়নি।")
        except Exception as e:
            await query.message.reply_text(f"❌ **সিঙ্ক এরর:**\n{e}", parse_mode="Markdown")

    # ✅ মেয়াদ শেষের তালিকা (ইউজার ইনপুট)
    elif data == "menu_expiry":
        await query.message.reply_text("📅 **অনুগ্রহ করে দিন এবং মাস লিখুন (DD-MM ফরম্যাটে)**\n\nযেমন: `31-12` লিখে পাঠান।")
        context.user_data['waiting_for_expiry_date'] = True

    elif data == "menu_today_expiry":
        df, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await query.message.reply_text(f"❌ **শিট এরর:**\n{err}", parse_mode="Markdown")
            return
        if df is None: return
        
        today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        expired_today = []
        
        for _, row in df.iterrows():
            ip_val = str(row.get('ip', '')).strip()
            name = str(row.get('name', '')).strip()
            date_str = str(row.get('date', '')).strip()
            if not ip_val: continue
            
            ed = parse_date_from_string(date_str)
            if not ed: continue
                
            expiry_date = ed + relativedelta(months=1)
            if expiry_date.date() == today.date():
                expired_today.append(f"• `{ip_val}` | {name}")
        
        if expired_today:
            msg = "⚠️ **আজকের মেয়াদ শেষ (১ মাস পূর্ণ):**\n\n" + "\n".join(expired_today)
        else:
            msg = "✅ আজ কোনো আইপির মেয়াদ শেষ হয়নি।"
        await query.message.reply_text(msg, parse_mode="Markdown")

    elif data == "menu_test_write":
        await query.message.reply_text("⏳ রাইট পারমিশন টেস্ট করা হচ্ছে...")
        try:
            def test_write():
                ws = get_state_sheet()
                ws.update([["Test Write Success"]], "B1")
                return True
            
            await asyncio.to_thread(test_write)
            await query.message.reply_text("✅ **সফল!** বট সফলভাবে 'old info' ট্যাবে ডেটা লিখতে পেরেছে।")
        except Exception as e:
            await query.message.reply_text(f"❌ **রাইট পারমিশন ব্যর্থ:**\n{e}")

    elif data == "show_all_pass":
        try:
            pool, api = get_mikrotik()
            all_secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
        except Exception as e:
            await query.message.reply_text(f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}", parse_mode="Markdown")
            return
        
        chunk = f"📋 **সকল পিপিপি সিক্রেট** (মোট: {len(all_secrets)} টি)\n\n"
        for s in all_secrets:
            line = f"• `{s.get('name')}` ➡️ `{s.get('password')}`\n"
            if len(chunk) + len(line) > 3800:
                await query.message.reply_text(chunk, parse_mode="Markdown")
                chunk = line
            else: chunk += line
        if chunk.strip(): await query.message.reply_text(chunk, parse_mode="Markdown")

    elif data == "menu_offline":
        try:
            pool, api = get_mikrotik()
            secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
            offline = [s.get('name') for s in secrets if str(s.get('disabled', 'false')).lower() in ('true', 'yes')]
            if offline:
                chunk = f"🔴 **বর্তমানে বন্ধ থাকা আইপি** (মোট: {len(offline)} টি):\n\n"
                for ip in offline:
                    line = f"• `{ip}`\n"
                    if len(chunk) + len(line) > 3800:
                        await query.message.reply_text(chunk, parse_mode="Markdown")
                        chunk = line
                    else: chunk += line
                if chunk.strip(): await query.message.reply_text(chunk, parse_mode="Markdown")
            else:
                await query.message.reply_text("✅ বর্তমানে সব আইপি চালু আছে।")
        except Exception as e:
            await query.message.reply_text(f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}", parse_mode="Markdown")

    elif data == "menu_fixdates":
        state = load_state()
        cnt, fixed, missing, warn, err = await asyncio.to_thread(fix_all_dates_in_sheet, state)
        save_state(state)
        
        msg = f"🔧 **তারিখ সংশোধন রিপোর্ট**\n"
        if err:
            msg += f"\n❌ **সতর্কতা:** {err}\n"
            
        msg += f"📊 **শিটে মোট আইপি:** {cnt + len(missing) + len(warn)} টি\n\n" 
        
        if cnt > 0:
            msg += f"✅ **সংশোধিত ({cnt}):**\n"
            for r in fixed:
                msg += f"• `{r['ip']}`: {r['old']} ➡️ {r['new']}\n"
            msg += "\n"

        if missing:
            msg += f"⚠️ **তারিখ নেই ({len(missing)}):**\n"
            for r in missing:
                msg += f"• `{r['ip']}` (সারি {r['row']})\n"
            msg += "\n"

        if warn:
            msg += f"❌ **ভুল তারিখ ({len(warn)}):**\n"
            for r in warn:
                msg += f"• `{r['ip']}`: {r['old']}\n"

        if cnt == 0 and not missing and not warn and not err:
            msg += "✅ সব তারিখ সঠিক আছে!"
            
        for i in range(0, len(msg), 4000):
            await query.message.reply_text(msg[i:i+4000], parse_mode="Markdown")

    elif data == "menu_status":
        _, _, total_ips, err = await asyncio.to_thread(load_excel)
        now_tz = datetime.now(TZ)
        msg = f"🤖 **বটের অবস্থা**\n🟢 চলমান\n"
        if err:
            msg += f"❌ **শিট এরর:** {err}\n"
        else:
            msg += f"📊 শিটে মোট আইপি: `{total_ips}` টি\n"
        msg += f"⏰ বর্তমান সময় (ঢাকা): `{now_tz.strftime('%I:%M %p, %d-%m-%Y')}`\n"
        msg += f"⏰ বন্ধ হওয়ার সময়: `{OFF_TIME}`"
        await query.message.reply_text(msg, parse_mode="Markdown")

async def send_report(msg_obj, disabled_list, total_checked, free_skipped, not_matched):
    now_tz = datetime.now(TZ)
    text = f"🌙 **দৈনিক রিপোর্ট** | 📅 {now_tz.strftime('%d-%m-%Y')}\n\n"
    text += f"🔍 **শিটে মোট আইপি:** {total_checked} টি\n"
    text += f"🆓 ফ্রি লাইন: {free_skipped} | 🔴 বন্ধ করা হয়েছে: {len(disabled_list)}\n\n"
    
    if disabled_list:
        text += "**🔴 বন্ধ করা হয়েছে (১ মাস পূর্ণ):**\n"
        for item in disabled_list:
            text += f"• `{item['ip']}` | {item['name']} | মেয়াদ: {item['date']}\n"
            
    if not_matched:
        text += "\n**⚠️ এক্সেলে আছে, কিন্তু মাইক্রোটিকে নেই:**\n"
        for item in not_matched:
            text += f"• `{item['ip']}` | {item['name']}\n"
            
    if not disabled_list and not not_matched:
        text += "✅ আজ কোনো নতুন আইপি বন্ধ হয়নি।"
    
    kb = [[InlineKeyboardButton(f"🟢 চালু করুন {item['ip']}", callback_data=f"on|{item['ip']}")] for item in disabled_list[:8]]
    kb.append([InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")])
    
    await msg_obj.reply_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 স্বাগতম! নিচের বাটনগুলো ব্যবহার করুন:", reply_markup=get_main_menu())

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    
    # ✅ ইউজার ইনপুট চেক (মেয়াদ শেষের তারিখ)
    if context.user_data.get('waiting_for_expiry_date'):
        context.user_data['waiting_for_expiry_date'] = False
        
        try:
            # DD-MM ফরম্যাট পার্স করা
            target_date_obj = datetime.strptime(text, "%d-%m")
            
            df, _, _, err = await asyncio.to_thread(load_excel)
            if err or df is None:
                await update.message.reply_text("❌ ডেটা রিড করা সম্ভব হয়নি।")
                return
                
            expiring = []
            for _, row in df.iterrows():
                ip_val = str(row.get('ip', '')).strip()
                name = str(row.get('name', '')).strip()
                date_str = str(row.get('date', '')).strip()
                if not ip_val: continue
                
                ed = parse_date_from_string(date_str)
                if not ed: continue
                    
                expiry_date = ed + relativedelta(months=1)
                
                # শুধু দিন এবং মাস মিলিয়ে দেখা (বছর উপেক্ষা করে)
                if expiry_date.day == target_date_obj.day and expiry_date.month == target_date_obj.month:
                    expiring.append(f"• `{ip_val}` | {name} | মূল তারিখ: {ed.strftime('%d-%m-%Y')}")
            
            if expiring:
                msg = f"📅 **{target_date_obj.strftime('%d-%m')} তারিখে (যেকোনো বছর) মেয়াদ শেষ হবে:**\n\n" + "\n".join(expiring)
            else:
                msg = f"✅ {target_date_obj.strftime('%d-%m')} তারিখে কোনো আইপির মেয়াদ শেষ হবে না।"
            await update.message.reply_text(msg, parse_mode="Markdown")
            
        except ValueError:
            await update.message.reply_text("❌ **ভুল ফরম্যাট!** অনুগ্রহ করে দিন এবং মাস DD-MM ফরম্যাটে দিন (যেমন: `31-12`)।")
        return

    # যদি সাধারণ মেসেজ হয়, তবে মেইন মেনু দেখাবে
    await update.message.reply_text("🤖 অনুগ্রহ করে মেইন মেনু ব্যবহার করুন:", reply_markup=get_main_menu())

# ---------- জবস ----------
async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    _, _, _, _, err_fix = await asyncio.to_thread(fix_all_dates_in_sheet, state)
    if err_fix:
        bot = Bot(token=TELEGRAM_TOKEN)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **অটো তারিখ ফিক্স এরর:**\n{err_fix}", parse_mode="Markdown")

    disabled, total, free_skip, not_matched, err_chk = await asyncio.to_thread(check_and_disable)
    bot = Bot(token=TELEGRAM_TOKEN)
    
    if err_chk:
         await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **অটো চেক এরর:**\n{err_chk}", parse_mode="Markdown")
         return

    class FakeMsg:
        async def reply_text(self, text, **kwargs):
            await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, **kwargs)
            
    await send_report(FakeMsg(), disabled, total, free_skip, not_matched)
    state_err = save_state(state)
    if state_err:
         await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **old info সেভ এরর:**\n{state_err}", parse_mode="Markdown")

async def watch_job(context: ContextTypes.DEFAULT_TYPE):
    print("⏳ [Watch Job] Checking for updates...", flush=True)
    state = load_state()
    
    df, _, _, err = await asyncio.to_thread(load_excel)
    if err: 
        print(f"❌ [Watch Job] Excel Error: {err}", flush=True)
        return
        
    new_lines = {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}
    if not new_lines: return

    try:
        pool, api = get_mikrotik()
        ppp = api.get_resource('/ppp/secret')
        new_secrets = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
        pool.disconnect()
    except:
        new_secrets = state.get("mikrotik_secrets", {})

    old_lines = state.get("lines", {})
    added = [{"ip": k, **v} for k, v in new_lines.items() if k not in old_lines]
    deleted = [{"ip": k, **v} for k, v in old_lines.items() if k not in new_lines]

    if not old_lines:
        print("🔄 First time sync. Saving all entries to 'old info'...", flush=True)
    elif added:
        print(f"✅ Found {len(added)} new entries!", flush=True)
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🆕 **নতুন এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{a['ip']}` | নাম: {a['name']}" for a in added[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    if deleted:
        print(f"🗑️ Found {len(deleted)} deleted entries!", flush=True)
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🗑️ **ডিলিট হওয়া এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{d['ip']}` | নাম: {d['name']}" for d in deleted[:20]) 
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    old_secrets = state.get("mikrotik_secrets", {})
    pass_changed = [{"name": n, "old": old_secrets[n]["password"], "new": s["password"]} for n, s in new_secrets.items() if n in old_secrets and old_secrets[n].get("password") != s.get("password")]
    if pass_changed:
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "🔑 **পাসওয়ার্ড পরিবর্তন (মাইক্রোটিক)**\n\n" + "\n".join(f"• `{p['name']}`\n  পুরোনো: `{p['old']}`\n  নতুন: `{p['new']}`" for p in pass_changed)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    mt_added = [n for n in new_secrets if n not in old_secrets]
    if mt_added:
        bot = Bot(token=TELEGRAM_TOKEN)
        t = "➕ **নতুন পিপিপি সিক্রেট**\n\n" + "\n".join(f"• `{n}` ➡️ পাসওয়ার্ড: `{new_secrets[n]['password']}`" for n in mt_added)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")

    # ✅ বারবার ওয়ার্নিং বন্ধ করার লজিক
    expiry_warned = state.get("expiry_warned", {})
    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    
    for _, row in df.iterrows():
        ip_val = str(row.get('ip', '')).strip()
        name = str(row.get('name', '')).strip()
        date_str = str(row.get('date', '')).strip()
        if not ip_val: continue
        
        ed = parse_date_from_string(date_str)
        if not ed: continue
        
        expiry_date = ed + relativedelta(months=1)
        days_left = (expiry_date - today).days
        
        if 0 <= days_left <= 3:
            warn_key = f"{ip_val}_{expiry_date.strftime('%Y-%m')}"
            if warn_key not in expiry_warned:
                bot = Bot(token=TELEGRAM_TOKEN)
                t = f"⚠️ **মেয়াদ শেষের সতর্কবার্তা**\n\n• আইপি: `{ip_val}`\n• নাম: {name}\n• মেয়াদ শেষ হবে: {expiry_date.strftime('%d-%m-%Y')}\n\n⏳ আর মাত্র **{days_left} দিন** বাকি আছে!"
                await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=t, parse_mode="Markdown")
                
                # ✅ ডিকশনারিতে সেভ করা (যাতে পরেরবার আর না আসে)
                expiry_warned[warn_key] = True

    state["lines"] = new_lines
    state["mikrotik_secrets"] = new_secrets
    state["expiry_warned"] = expiry_warned
    
    state_err = await asyncio.to_thread(save_state, state)
    if state_err:
        bot = Bot(token=TELEGRAM_TOKEN)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"❌ **old info আপডেট এরর:**\n{state_err}", parse_mode="Markdown")

# ---------- মেইন ----------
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
