import os
import json
import re
import copy
import asyncio
import gspread
import pandas as pd
from datetime import datetime
from dateutil.relativedelta import relativedelta
from dateutil import parser as date_parser
import pytz
from dotenv import load_dotenv
import routeros_api
import os
import json
import re
import copy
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
from telegram.error import BadRequest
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
STATE_SHEET_NAME = os.getenv("STATE_SHEET_NAME", "old info")    # বটের ডেটা (AB-AE কলাম)
MIRROR_SHEET_NAME = os.getenv("MIRROR_SHEET_NAME", "old info")  # am internet এর কপি (A-Z কলাম)

MIKROTIK_HOST = os.getenv("MIKROTIK_HOST")
MIKROTIK_PORT = int(os.getenv("MIKROTIK_PORT", 8728))
MIKROTIK_USER = os.getenv("MIKROTIK_USER")
MIKROTIK_PASS = os.getenv("MIKROTIK_PASS")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

OFF_TIME = os.getenv("OFF_TIME", "00:00")
WATCH_INTERVAL = int(os.getenv("WATCH_INTERVAL", "120"))

TZ = pytz.timezone('Asia/Dhaka')

LAST_RAW = []          # সর্বশেষ পড়া শিটের কাঁচা ডেটা
LAST_MIRROR_HASH = ""  # বদলালে তবেই আবার লিখবে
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

# ---------- হেল্পার ----------
def clean_key(v):
    """আইপি/নাম থেকে কমা, স্পেস, শেষের .0 সরিয়ে একই ফরম্যাটে আনে"""
    s = str(v).replace(',', '').strip()
    if re.fullmatch(r'\d+\.0', s):
        s = s[:-2]
    return s

def fix_mobile(m):
    """মোবাইল নম্বরের শুরুতে 0 না থাকলে 0 যোগ করে"""
    m = str(m).strip()
    if not m or m.lower() == 'nan':
        return ""
    parts = re.split(r'[,/;]+', m)
    result = []
    for p in parts:
        digits = re.sub(r'\D', '', p)
        if not digits:
            continue
        if digits.startswith('880'):
            digits = digits[3:]
        if not digits.startswith('0'):
            digits = '0' + digits
        result.append(digits)
    return " / ".join(result)

def fmt_phone(m):
    """প্রথম নম্বরটিকে +8801XXXXXXXXX ফরম্যাটে দেয় (টেলিগ্রামে ট্যাপ করলে কল অপশন আসে)"""
    first = str(m).split('/')[0]
    digits = re.sub(r'\D', '', first)
    if not digits:
        return ""
    if digits.startswith('880'):
        digits = digits[3:]
    if not digits.startswith('0'):
        digits = '0' + digits
    return "+880" + digits[1:]

def contact_buttons(pairs):
    """pairs = [(নাম, মোবাইল), ...] -> কল বাটন (ট্যাপ করলে কন্টাক্ট কার্ড আসবে, সেখান থেকে সরাসরি ডায়াল)"""
    kb, seen = [], set()
    for name, mob in pairs:
        p = fmt_phone(mob)
        if not p or p in seen:
            continue
        seen.add(p)
        kb.append([InlineKeyboardButton(f"📞 {str(name)[:18]} {p}", callback_data=f"call|{p}")])
        if len(kb) >= 20:
            break
    return kb

def back_row():
    return [InlineKeyboardButton("🔙 মেইন মেনু", callback_data="menu_status")]

# ---------- টেলিগ্রাম মেসেজ (Markdown এরর প্রুফ) ----------
def esc(s):
    """নাম/টেক্সটে _ * ` [ থাকলে Markdown ভাঙে, তাই escape করা হয়"""
    return re.sub(r'([_*`\[])', r'\\\1', str(s))

def chunk_text(text, limit=3800):
    """লাইনের মাঝখানে না কেটে লাইন ধরে ভাগ করে"""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks or [text]

async def safe_reply(msg_obj, text, **kwargs):
    """Markdown এরর হলে সাধারণ টেক্সটে আবার পাঠায়, তাই মেসেজ কখনো হারায় না"""
    try:
        return await msg_obj.reply_text(text, parse_mode="Markdown", **kwargs)
    except BadRequest as e:
        if "parse entities" in str(e).lower():
            plain = re.sub(r'\\([_*`\[])', r'\1', text).replace("`", "").replace("*", "")
            return await msg_obj.reply_text(plain, **kwargs)
        raise

async def send_long(msg_obj, text, kb=None):
    chunks = chunk_text(text)
    for idx, c in enumerate(chunks):
        markup = InlineKeyboardMarkup(kb) if (kb and idx == len(chunks) - 1) else None
        await safe_reply(msg_obj, c, reply_markup=markup)

async def safe_send(bot, text, reply_markup=None):
    try:
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, parse_mode="Markdown", reply_markup=reply_markup)
    except BadRequest as e:
        if "parse entities" in str(e).lower():
            plain = re.sub(r'\\([_*`\[])', r'\1', text).replace("`", "").replace("*", "")
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=plain, reply_markup=reply_markup)
        else:
            raise

# ---------- গুগল শিট ----------
def ensure_size(ws, rows, cols):
    """শিট ছোট হলে বড় করে, কখনো ছোট করে না"""
    if ws.row_count < rows or ws.col_count < cols:
        ws.resize(rows=max(ws.row_count, rows), cols=max(ws.col_count, cols))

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
        return sh.add_worksheet(title=STATE_SHEET_NAME, rows=2, cols=31)

# ✅ বটের ডেটা শুধু AB-AE কলামে (RAW মোডে)
def save_state(state):
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        try:
            ws = sh.worksheet(STATE_SHEET_NAME)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=STATE_SHEET_NAME, rows=2, cols=31)

        rows_data = [["Type", "IP", "Name", "Password/Data"]]
        for k, v in state.get("lines", {}).items():
            rows_data.append(["L", str(k), str(v.get('name', '')), ""])
        for k, v in state.get("mikrotik_secrets", {}).items():
            rows_data.append(["S", str(k), "", str(v.get('password', ''))])
        for k, v in state.get("expiry_warned", {}).items():
            rows_data.append(["E", str(k), "", str(v)])
        for k, v in state.get("warned_dates", {}).items():
            rows_data.append(["W", str(k), "", str(v)])

        ensure_size(ws, len(rows_data), 31)
        ws.batch_clear(["AB:AE"])          # শুধু AB-AE মুছবে
        ws.update(values=rows_data, range_name="AB1", value_input_option="RAW")
        return None
    except Exception as e:
        return str(e)

def load_state():
    empty = {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}, "warned_dates": {}}
    try:
        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        try:
            ws = sh.worksheet(STATE_SHEET_NAME)
        except gspread.WorksheetNotFound:
            return empty
        ensure_size(ws, 2, 31)

        all_rows = ws.get_values("AB:AE")
        if len(all_rows) <= 1:
            return empty

        state = {"lines": {}, "mikrotik_secrets": {}, "expiry_warned": {}, "warned_dates": {}}

        for row in all_rows[1:]:
            if len(row) >= 2:
                row_type = row[0]
                key = str(row[1]).strip()
                name = row[2] if len(row) > 2 else ""
                extra_data = row[3] if len(row) > 3 else ""

                if row_type == "L":
                    state["lines"][clean_key(key)] = {"name": name}
                elif row_type == "S":
                    state["mikrotik_secrets"][key] = {"password": extra_data}
                elif row_type == "E":
                    state["expiry_warned"][key] = (extra_data.strip().lower() == "true")
                elif row_type == "W":
                    state["warned_dates"][key] = extra_data

        return state
    except Exception as e:
        print("State read error:", e)
    return empty

def sync_mirror_if_changed(force=False):
    """'am internet' এর A-Z কপি করে 'old info' এর A-Z তে। বট ডেটা (AB-AE) ছোঁয় না।"""
    global LAST_MIRROR_HASH
    try:
        values = LAST_RAW
        if not values:
            return "শিটের ডেটা পাওয়া যায়নি"

        padded = [(list(r) + [""] * 26)[:26] for r in values]

        h = str(hash(json.dumps(padded, ensure_ascii=False)))
        if not force and h == LAST_MIRROR_HASH:
            return None

        gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
        sh = gc.open_by_key(SPREADSHEET_ID)
        try:
            ws = sh.worksheet(MIRROR_SHEET_NAME)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=MIRROR_SHEET_NAME, rows=2, cols=31)

        ensure_size(ws, len(padded), 31)
        ws.batch_clear(["A:Z"])            # শুধু A-Z মুছবে
        ws.update(values=padded, range_name="A1", value_input_option="RAW")

        LAST_MIRROR_HASH = h
        return None
    except Exception as e:
        return str(e)

def load_excel():
    global LAST_RAW
    try:
        sheet = get_data_sheet()
        all_values = sheet.get_all_values()
        LAST_RAW = copy.deepcopy(all_values)   # কাঁচা কপি (আইপি/মোবাইল বদলানোর আগে)

        if len(all_values) < 5:
            return None, None, 0, "শিটে পর্যাপ্ত ডেটা নেই"

        headers = [str(h).strip().lower() for h in all_values[2]]
        if 'ip' not in headers:
            return None, None, 0, "শিটের ৩ নম্বর রো-তে 'ip' কলাম পাওয়া যায়নি"

        data_rows = all_values[4:]

        ip_idx = headers.index('ip')
        mob_idx = headers.index('mob') if 'mob' in headers else -1

        for row in data_rows:
            if len(row) > ip_idx:
                row[ip_idx] = clean_key(row[ip_idx])
            # মোবাইল নম্বরের শুরুতে 0 না থাকলে বট 0 যোগ করবে
            if mob_idx != -1 and len(row) > mob_idx:
                row[mob_idx] = fix_mobile(row[mob_idx])

        total_ips = sum(1 for row in data_rows if len(row) > ip_idx and str(row[ip_idx]).strip() != "")

        width = len(headers)
        norm_rows = []
        for row in data_rows:
            r = list(row[:width])
            if len(r) < width:
                r += [""] * (width - len(r))
            norm_rows.append(r)

        df = pd.DataFrame(norm_rows, columns=headers)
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
def _batch_write(sheet, updates):
    """সব তারিখ একসাথে RAW মোডে লেখে (শিট তারিখকে অন্য ফরম্যাটে বদলাবে না, কোটা এরর হবে না)"""
    for k in range(0, len(updates), 200):
        part = updates[k:k + 200]
        try:
            sheet.batch_update(part, value_input_option="RAW")
        except TypeError:
            sheet.batch_update(part, raw=True)

def fix_all_dates_in_sheet(state):
    df, sheet, total_ips, err = load_excel()
    if df is None: return 0, [], [], [], f"শিট এরর: {err}"

    all_values = sheet.get_all_values()
    if len(all_values) < 5: return 0, [], [], [], "শিটে পর্যাপ্ত ডেটা নেই"

    headers = [str(h).strip().lower() for h in all_values[2]]
    try:
        addr_col_idx = headers.index('date') + 1
        ip_col_idx = headers.index('ip') + 1
    except ValueError:
        return 0, [], [], [], "শিটে 'ip' বা 'date' কলাম পাওয়া যায়নি"

    fixed_records, missing_date_records, warn_records = [], [], []
    updates = []
    old_warned = state.get("warned_dates", {})
    new_warned = {}

    for i, row in enumerate(all_values[4:], start=5):
        if len(row) < ip_col_idx: continue
        ip_val = row[ip_col_idx - 1]
        old_date = row[addr_col_idx - 1] if len(row) >= addr_col_idx else ""

        if not str(ip_val).strip(): continue

        if not old_date or str(old_date).strip() == "":
            missing_date_records.append({"row": i, "ip": ip_val})
            continue

        parsed = parse_date_from_string(old_date)
        if parsed:
            new_date = parsed.strftime("%d.%m.%Y")
            if new_date != old_date:
                updates.append({
                    "range": gspread.utils.rowcol_to_a1(i, addr_col_idx),
                    "values": [[new_date]]
                })
                fixed_records.append({"row": i, "ip": ip_val, "old": old_date, "new": new_date})
        else:
            if str(old_date).lower() != 'free':
                row_key = str(i)
                if old_warned.get(row_key) != str(old_date):
                    warn_records.append({"row": i, "ip": ip_val, "old": old_date})
                new_warned[row_key] = str(old_date)

    state["warned_dates"] = new_warned

    err_msg = None
    if updates:
        try:
            _batch_write(sheet, updates)
        except Exception as e:
            err_msg = f"তারিখ লেখা সম্ভব হয়নি: {e}"
            fixed_records = []

    return len(fixed_records), fixed_records, missing_date_records, warn_records, err_msg

# ---------- মেয়াদ তারিখ হেল্পার ----------
def resolve_target_date(day, month, year, today):
    """দিন+মাস (+ঐচ্ছিক বছর) থেকে পূর্ণ তারিখ বানায়। বছর না দিলে এই বছর (বা ৬ মাসের বেশি পুরোনো হলে পরের বছর)"""
    if year is None:
        year = today.year
        try:
            if datetime(year, month, day) < today - timedelta(days=180):
                year += 1
        except ValueError:
            pass
    return datetime(year, month, day)   # ভুল তারিখ হলে ValueError

# ---------- বাটন হ্যান্ডলার ----------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    await query.answer("প্রসেস হচ্ছে...")

    try:
        await _handle_button(query, data, context)
    except Exception as e:
        try:
            await query.message.reply_text(f"❌ এরর: {e}")
        except Exception:
            print("Button error:", e, flush=True)

async def _handle_button(query, data, context):
    if data.startswith("on|"):
        ip_val = data.split("|")[1]
        ok, msg = await asyncio.to_thread(enable_line, ip_val)
        try:
            await query.edit_message_text(msg, parse_mode="Markdown")
        except BadRequest:
            await query.message.reply_text(msg.replace("`", ""))

    # ✅ কল বাটন: কন্টাক্ট কার্ড পাঠায়, সেখান থেকে সরাসরি ডায়াল প্যাডে যায়
    elif data.startswith("call|"):
        phone = data.split("|", 1)[1]
        await query.message.reply_contact(phone_number=phone, first_name=phone)

    elif data == "menu_check":
        disabled, total, free_skip, not_matched, err = await asyncio.to_thread(check_and_disable)
        if err:
            await safe_reply(query.message, f"❌ **চেক এরর:**\n{err}")
            return
        await send_report(query.message, disabled, total, free_skip, not_matched)

    elif data == "menu_sync":
        await query.message.reply_text("⏳ ডেটা সিঙ্ক করা হচ্ছে, অপেক্ষা করুন...")
        try:
            state = await asyncio.to_thread(load_state)
            df, _, _, err = await asyncio.to_thread(load_excel)

            if err:
                await safe_reply(query.message, f"❌ **শিট এরর:**\n{err}")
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

                state_err = await asyncio.to_thread(save_state, state)
                mirror_err = await asyncio.to_thread(sync_mirror_if_changed, True)

                msg = f"✅ ডেটা সিঙ্ক হয়েছে!\n📊 'am internet' থেকে {len(new_lines)} টি আইপি রিড করা হয়েছে।\n"

                if state_err:
                    msg = f"⚠️ **বটের ডেটা সেভ হয়নি!**\n\n❌ **এরর:** {state_err}"
                elif mirror_err:
                    msg = f"⚠️ **'old info' তে কপি করা যায়নি!**\n\n❌ **এরর:** {mirror_err}"
                else:
                    msg += f"💾 'am internet' এর সব ডেটা '{MIRROR_SHEET_NAME}' এ কপি হয়েছে।"
                    if mik_err:
                        msg += f"\n\n⚠️ **তবে মাইক্রোটিক কানেক্ট হয়নি:**\n{mik_err}"

                await safe_reply(query.message, msg)
            else:
                await query.message.reply_text("❌ শিট থেকে ডেটা রিড করা যায়নি।")
        except Exception as e:
            await safe_reply(query.message, f"❌ **সিঙ্ক এরর:**\n{e}")

    elif data == "menu_expiry":
        await safe_reply(query.message, "📅 **অনুগ্রহ করে দিন এবং মাস লিখুন (যেমন: 11.08, 08/12, 8-12)**")
        context.user_data['waiting_for_expiry_date'] = True

    # ✅ আজকের মেয়াদ শেষ (শুধু ১ মাসের হিসাব: মূল তারিখ + ১ মাস == আজ)
    elif data == "menu_today_expiry":
        df, _, _, err = await asyncio.to_thread(load_excel)
        if err:
            await safe_reply(query.message, f"❌ শিট এরর:\n{err}")
            return
        if df is None:
            await query.message.reply_text("❌ ডেটা রিড করা যায়নি।")
            return

        today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        expired_today = []
        pairs = []

        for _, row in df.iterrows():
            ip_val = str(row.get('ip', '')).strip()
            name = str(row.get('name', '')).strip()
            mob = str(row.get('mob', '')).strip()
            date_str = str(row.get('date', '')).strip()
            if not ip_val:
                continue

            ed = parse_date_from_string(date_str)
            if not ed:
                continue

            expiry_date = ed + relativedelta(months=1)
            if expiry_date.day == today.day and expiry_date.month == today.month:
                expired_today.append(
                    f"• `{ip_val}` | {esc(name)} | 📞 {fmt_phone(mob)} | মূল তারিখ: {ed.strftime('%d-%m-%Y')}"
                )
                pairs.append((name, mob))

        if expired_today:
            msg = "⚠️ **আজকের মেয়াদ শেষ (১ মাস পূর্ণ):**\n\n" + "\n".join(expired_today)
        else:
            msg = f"✅ আজ ({today.strftime('%d-%m-%Y')}) কোনো আইপির মেয়াদ শেষ হয়নি।"

        kb = contact_buttons(pairs) + [back_row()]
        await send_long(query.message, msg, kb)

    elif data == "menu_test_write":
        await query.message.reply_text("⏳ রাইট পারমিশন টেস্ট করা হচ্ছে...")
        try:
            def test_write():
                ws = get_state_sheet()
                ensure_size(ws, 2, 33)
                ws.update(values=[["Test Write Success"]], range_name="AG1")
                ws.update(values=[[""]], range_name="AG1")
                return True

            await asyncio.to_thread(test_write)
            await safe_reply(query.message, "✅ **সফল!** বট সফলভাবে 'old info' ট্যাবে ডেটা লিখতে পেরেছে।")
        except Exception as e:
            await query.message.reply_text(f"❌ রাইট পারমিশন ব্যর্থ:\n{e}")

    elif data == "show_all_pass":
        try:
            pool, api = get_mikrotik()
            all_secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
        except Exception as e:
            await safe_reply(query.message, f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}")
            return

        text = f"📋 **সকল পিপিপি সিক্রেট** (মোট: {len(all_secrets)} টি)\n\n"
        text += "\n".join(f"• `{s.get('name')}` ➡️ `{s.get('password')}`" for s in all_secrets)
        await send_long(query.message, text)

    elif data == "menu_offline":
        try:
            pool, api = get_mikrotik()
            secrets = api.get_resource('/ppp/secret').get()
            pool.disconnect()
            offline = [s.get('name') for s in secrets if str(s.get('disabled', 'false')).lower() in ('true', 'yes')]
            if offline:
                text = f"🔴 **বর্তমানে বন্ধ থাকা আইপি** (মোট: {len(offline)} টি):\n\n"
                text += "\n".join(f"• `{ip}`" for ip in offline)
                await send_long(query.message, text)
            else:
                await query.message.reply_text("✅ বর্তমানে সব আইপি চালু আছে।")
        except Exception as e:
            await safe_reply(query.message, f"❌ **মাইক্রোটিক সংযোগ ব্যর্থ:**\n{e}")

    elif data == "menu_fixdates":
        await query.message.reply_text("⏳ তারিখ ঠিক করা হচ্ছে...")
        state = await asyncio.to_thread(load_state)
        cnt, fixed, missing, warn, err = await asyncio.to_thread(fix_all_dates_in_sheet, state)
        await asyncio.to_thread(save_state, state)

        msg = "🔧 **তারিখ সংশোধন রিপোর্ট**\n"
        if err:
            msg += f"\n❌ **সতর্কতা:** {esc(err)}\n"

        msg += "\n"

        if cnt > 0:
            msg += f"✅ **সংশোধিত ({cnt}):**\n"
            for r in fixed:
                msg += f"• `{r['ip']}`: {esc(r['old'])} ➡️ {r['new']}\n"
            msg += "\n"

        if missing:
            msg += f"⚠️ **তারিখ নেই ({len(missing)}):**\n"
            for r in missing:
                msg += f"• `{r['ip']}` (সারি {r['row']})\n"
            msg += "\n"

        if warn:
            msg += f"❌ **ভুল তারিখ ({len(warn)}):**\n"
            for r in warn:
                msg += f"• `{r['ip']}`: {esc(r['old'])}\n"

        if cnt == 0 and not missing and not warn and not err:
            msg += "✅ সব তারিখ সঠিক আছে!"

        await send_long(query.message, msg)

    elif data == "menu_status":
        _, _, total_ips, err = await asyncio.to_thread(load_excel)
        now_tz = datetime.now(TZ)
        msg = f"🤖 **বটের অবস্থা**\n🟢 চলমান\n"
        if err:
            msg += f"❌ **শিট এরর:** {esc(err)}\n"
        else:
            msg += f"📊 শিটে মোট আইপি: `{total_ips}` টি\n"
        msg += f"⏰ বর্তমান সময় (ঢাকা): `{now_tz.strftime('%I:%M %p, %d-%m-%Y')}`\n"
        msg += f"⏰ বন্ধ হওয়ার সময়: `{OFF_TIME}`"
        await safe_reply(query.message, msg)

async def send_report(msg_obj, disabled_list, total_checked, free_skipped, not_matched):
    now_tz = datetime.now(TZ)
    text = f"🌙 **দৈনিক রিপোর্ট** | 📅 {now_tz.strftime('%d-%m-%Y')}\n\n"
    text += f"🔍 **শিটে মোট আইপি:** {total_checked} টি\n"
    text += f"🆓 ফ্রি লাইন: {free_skipped} | 🔴 বন্ধ করা হয়েছে: {len(disabled_list)}\n\n"

    kb = contact_buttons([(i['name'], i['mob']) for i in disabled_list + not_matched])

    if disabled_list:
        text += "**🔴 বন্ধ করা হয়েছে (১ মাস পূর্ণ):**\n"
        for item in disabled_list:
            text += f"• `{item['ip']}` | {esc(item['name'])} | 📞 {fmt_phone(item['mob'])} | মেয়াদ: {item['date']}\n"
            kb.append([InlineKeyboardButton(f"🟢 চালু করুন {item['ip']}", callback_data=f"on|{item['ip']}")])

    if not_matched:
        text += "\n**⚠️ এক্সেলে আছে, কিন্তু মাইক্রোটিকে নেই:**\n"
        for item in not_matched:
            text += f"• `{item['ip']}` | {esc(item['name'])} | 📞 {fmt_phone(item['mob'])}\n"

    if not disabled_list and not not_matched:
        text += "✅ আজ কোনো নতুন আইপি বন্ধ হয়নি।"

    kb.append(back_row())
    await send_long(msg_obj, text, kb)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 স্বাগতম! নিচের বাটনগুলো ব্যবহার করুন:", reply_markup=get_main_menu())

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if context.user_data.get('waiting_for_expiry_date'):
        context.user_data['waiting_for_expiry_date'] = False

        try:
            clean_text = re.sub(r'[.\-=/ ]+', '-', text)
            parts = [p for p in clean_text.split('-') if p != ""]

            if len(parts) < 2:
                raise ValueError("Not enough parts")

            day = int(parts[0])
            month = int(parts[1])
            if not (1 <= day <= 31 and 1 <= month <= 12):
                raise ValueError("Invalid date")

            df, _, _, err = await asyncio.to_thread(load_excel)
            if err or df is None:
                await update.message.reply_text("❌ ডেটা রিড করা সম্ভব হয়নি।")
                return

            expiring = []
            pairs = []

            for _, row in df.iterrows():
                ip_val = str(row.get('ip', '')).strip()
                name = str(row.get('name', '')).strip()
                mob = str(row.get('mob', '')).strip()
                date_str = str(row.get('date', '')).strip()
                if not ip_val: continue

                ed = parse_date_from_string(date_str)
                if not ed: continue

                expiry_date = ed + relativedelta(months=1)

                # ✅ দিন ও মাস মিললেই দেখাবে (বছর যা-ই হোক)
                if expiry_date.day == day and expiry_date.month == month:
                    expiring.append(f"• `{ip_val}` | {esc(name)} | 📞 {fmt_phone(mob)} | মূল তারিখ: {ed.strftime('%d-%m-%Y')}")
                    pairs.append((name, mob))

            tdate = f"{day:02d}-{month:02d}"
            if expiring:
                msg = f"📅 **{tdate} তারিখে (যেকোনো বছর) মেয়াদ শেষ হবে ({len(expiring)} টি):**\n\n" + "\n".join(expiring)
            else:
                msg = f"✅ {tdate} তারিখে কোনো আইপির মেয়াদ শেষ হবে না।"

            kb = contact_buttons(pairs) + [back_row()]
            await send_long(update.message, msg, kb)

        except (ValueError, IndexError):
            await safe_reply(update.message, "❌ **ভুল ফরম্যাট!** অনুগ্রহ করে দিন এবং মাস লিখুন (যেমন: `11.08`, `08/12` বা `8-12`)।")
        return

    await update.message.reply_text("🤖 অনুগ্রহ করে মেইন মেনু ব্যবহার করুন:", reply_markup=get_main_menu())

# ---------- জবস ----------
async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    bot = Bot(token=TELEGRAM_TOKEN)
    state = await asyncio.to_thread(load_state)
    _, _, _, _, err_fix = await asyncio.to_thread(fix_all_dates_in_sheet, state)
    if err_fix:
        await safe_send(bot, f"❌ **অটো তারিখ ফিক্স এরর:**\n{esc(err_fix)}")

    disabled, total, free_skip, not_matched, err_chk = await asyncio.to_thread(check_and_disable)

    if err_chk:
        await safe_send(bot, f"❌ **অটো চেক এরর:**\n{esc(err_chk)}")
        return

    class FakeMsg:
        async def reply_text(self, text, **kwargs):
            await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, **kwargs)

    await send_report(FakeMsg(), disabled, total, free_skip, not_matched)
    state_err = await asyncio.to_thread(save_state, state)
    if state_err:
        await safe_send(bot, f"❌ **old info সেভ এরর:**\n{esc(state_err)}")

async def watch_job(context: ContextTypes.DEFAULT_TYPE):
    print("⏳ [Watch Job] Checking for updates...", flush=True)
    state = await asyncio.to_thread(load_state)

    df, _, _, err = await asyncio.to_thread(load_excel)
    if err:
        print(f"❌ [Watch Job] Excel Error: {err}", flush=True)
        return

    new_lines = {str(row.get('ip', '')).strip(): {"name": str(row.get('name', '')).strip()} for _, row in df.iterrows() if str(row.get('ip', '')).strip()}
    if not new_lines:
        return

    try:
        pool, api = get_mikrotik()
        ppp = api.get_resource('/ppp/secret')
        new_secrets = {str(s.get('name', '')).strip(): {"password": str(s.get('password', '')).strip()} for s in ppp.get()}
        pool.disconnect()
    except:
        new_secrets = state.get("mikrotik_secrets", {})

    old_lines = state.get("lines", {})
    old_secrets = state.get("mikrotik_secrets", {})
    expiry_warned = state.get("expiry_warned", {})

    messages = []  # (text, reply_markup)

    added = [{"ip": k, **v} for k, v in new_lines.items() if k not in old_lines]
    deleted = [{"ip": k, **v} for k, v in old_lines.items() if k not in new_lines]

    # প্রথমবার (old_lines খালি) হলে নোটিফিকেশন নয়, শুধু সেভ
    if old_lines:
        if added:
            t = "🆕 **নতুন এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{a['ip']}` | নাম: {esc(a['name'])}" for a in added[:20])
            messages.append((t, None))
        if deleted:
            t = "🗑️ **ডিলিট হওয়া এন্ট্রি (এক্সেল)**\n\n" + "\n".join(f"• আইপি: `{d['ip']}` | নাম: {esc(d['name'])}" for d in deleted[:20])
            messages.append((t, None))

    if old_secrets:
        pass_changed = [{"name": n, "old": old_secrets[n]["password"], "new": s["password"]} for n, s in new_secrets.items() if n in old_secrets and old_secrets[n].get("password") != s.get("password")]
        if pass_changed:
            t = "🔑 **পাসওয়ার্ড পরিবর্তন (মাইক্রোটিক)**\n\n" + "\n".join(f"• `{p['name']}`\n  পুরোনো: `{p['old']}`\n  নতুন: `{p['new']}`" for p in pass_changed)
            messages.append((t, None))

        mt_added = [n for n in new_secrets if n not in old_secrets]
        if mt_added:
            t = "➕ **নতুন পিপিপি সিক্রেট**\n\n" + "\n".join(f"• `{n}` ➡️ পাসওয়ার্ড: `{new_secrets[n]['password']}`" for n in mt_added)
            messages.append((t, None))

    today = datetime.now(TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)

    for _, row in df.iterrows():
        ip_val = str(row.get('ip', '')).strip()
        name = str(row.get('name', '')).strip()
        mob = str(row.get('mob', '')).strip()
        date_str = str(row.get('date', '')).strip()
        if not ip_val:
            continue

        ed = parse_date_from_string(date_str)
        if not ed:
            continue

        expiry_date = ed + relativedelta(months=1)
        days_left = (expiry_date - today).days

        if 0 <= days_left <= 3:
            warn_key = f"{ip_val}_{expiry_date.strftime('%Y-%m-%d')}"
            if warn_key not in expiry_warned:
                t = f"⚠️ **মেয়াদ শেষের সতর্কবার্তা**\n\n• আইপি: `{ip_val}`\n• নাম: {esc(name)}\n• 📞 মোবাইল: {fmt_phone(mob)}\n• মেয়াদ শেষ হবে: {expiry_date.strftime('%d-%m-%Y')}\n\n⏳ আর মাত্র **{days_left} দিন** বাকি আছে!"
                kb = contact_buttons([(name, mob)])
                messages.append((t, InlineKeyboardMarkup(kb) if kb else None))
                expiry_warned[warn_key] = True

    # ✅ আগে state সেভ, তারপর নোটিফিকেশন (সেভ ফেইল করলে নোটিফিকেশন যাবে না, তাই রিপিট হবে না)
    state["lines"] = new_lines
    state["mikrotik_secrets"] = new_secrets
    state["expiry_warned"] = expiry_warned

    state_err = await asyncio.to_thread(save_state, state)
    if state_err:
        print("State save error:", state_err, flush=True)
        return

    # ✅ 'am internet' এর A-Z, 'old info' তে কপি (শুধু বদলালে)
    mirror_err = await asyncio.to_thread(sync_mirror_if_changed)
    if mirror_err:
        print("Mirror error:", mirror_err, flush=True)

    bot = Bot(token=TELEGRAM_TOKEN)
    for text, markup in messages:
        try:
            await safe_send(bot, text[:4000], markup)
        except Exception as e:
            print("Notify error:", e, flush=True)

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
