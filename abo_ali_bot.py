
import os
import html
import sqlite3
import datetime
import time
import secrets
import random
import csv
import io
import queue
import shutil
import re
import threading
import telebot
from telebot.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand, MenuButtonCommands, ReplyKeyboardRemove
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_token():
    token = os.getenv("PROMO_BOT_TOKEN", "").strip()
    if token:
        return token
    # بديل مناسب لـ Termux: ضع التوكن في ملف token.txt بجانب هذا الملف.
    token_file = os.path.join(BASE_DIR, "token.txt")
    if os.path.exists(token_file):
        with open(token_file, encoding="utf-8") as f:
            return f.read().strip()
    return EMBEDDED_TOKEN


EMBEDDED_TOKEN = "9292516192:AAG-bk4epFzxOh_4x3XB2dcr1mp28fVjA9c"
TOKEN = load_token()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8640191639"))


def _pick_data_dir():
    """مجلد البيانات الدائم، منفصل عن مجلد الكود: تحديث الكود لا يمسّ البيانات أبداً.
    الأولوية: DATA_DIR ثم /data ثم ~/sayad_data."""
    candidates = []
    env_dir = os.getenv("DATA_DIR", "").strip()
    if env_dir:
        candidates.append(env_dir)
    if os.path.isdir("/data"):
        candidates.append("/data")
    candidates.append(os.path.join(os.path.expanduser("~"), "sayad_data"))
    for cand in candidates:
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".write_test")
            with open(probe, "w") as f:
                f.write("1")
            os.remove(probe)
            return cand
        except OSError:
            continue
    return BASE_DIR


DATA_DIR = _pick_data_dir()
DB = os.getenv("DB_FILE", "").strip() or os.path.join(DATA_DIR, "sayad_referral.db")
BACKUP_DIR = os.path.join(os.path.dirname(DB), "backups")
os.makedirs(BACKUP_DIR, exist_ok=True)
if not (os.getenv("DB_FILE", "").strip() or os.getenv("DATA_DIR", "").strip() or os.path.isdir("/data")):
    print(f"⚠️ تحذير: قاعدة البيانات في {DB} — تأكد أن هذا المسار دائم وإلا سيُطلب التوثيق من جديد بعد إعادة التشغيل.")


def _migrate_legacy_db():
    """ينقل قاعدة قديمة موجودة بجانب الكود إلى مجلد البيانات الدائم (مرة واحدة، دون حذف الأصل)."""
    legacy = os.path.join(BASE_DIR, "sayad_referral.db")
    if os.path.exists(DB) or not os.path.exists(legacy):
        return
    if os.path.abspath(legacy) == os.path.abspath(DB):
        return
    src_con = sqlite3.connect(legacy)
    dst_con = sqlite3.connect(DB)
    try:
        src_con.backup(dst_con)
        print(f"تم نقل قاعدة البيانات القديمة إلى: {DB}")
    finally:
        dst_con.close()
        src_con.close()


_migrate_legacy_db()
BACKUP_EVERY_SEC = 6 * 3600
BACKUP_KEEP = 20
SEND_BACKUP_EVERY_SEC = 24 * 3600

# كروب التحقق وكلمة التحقق (خطوة الكروب)
VERIFY_GROUP = "@GroopAboAli"
VERIFY_GROUP_TITLE = "كروب التحقق"
VERIFY_GROUP_URL = "https://t.me/GroopAboAli"
VERIFY_WORD = "تم"

ban_waiting = set()     # المدير ينتظر إدخال ID لحظره
trace_waiting = set()   # المدير ينتظر إدخال ID لتتبعه

WITHDRAWAL_CHANNEL = "@sayad584"
PROGRAMMER_CHANNEL = "@SayadAlorod"
PROGRAMMER_CHANNEL_TITLE = "قناة المبرمج"
PROGRAMMER_CHANNEL_URL = "https://t.me/SayadAlorod"

# WITHDRAWAL_SYSTEM_V1
WITHDRAW_AMOUNT = 5000
REFERRAL_CASH_REWARD = 1000
DAILY_WITHDRAW_LIMIT = 3  # القيم أعلاه افتراضية، ويعدّلها المدير من اللوحة
admin_setting_waiting = {}
withdrawal_waiting = {}
phone_waiting = set()
support_channel_waiting = set()
support_reply_waiting = {}
support_user_waiting = set()
gift_admin_waiting = {}   # admin_id -> {"step": "amount"|"count", "amount": int}
gift_user_waiting = set()  # مستخدمون ينتظرون إدخال كود الهدية
reply_id_waiting = set()      # المدير ينتظر إدخال ID مستخدم للرد عليه
channel_post_waiting = set()  # المدير ينتظر رسالة ليُرسلها إلى القناة
channel_post_pending = {}     # admin_id -> message_id بانتظار التأكيد
front_photo_waiting = set()  # المدير ينتظر إرسال صورة الواجهة
gift_fail_log = {}         # user_id -> [عدد المحاولات الفاشلة, وقت أول فشل]
GIFT_MAX_FAILS = 5
GIFT_BLOCK_SECONDS = 600

# PHONE_VERIFICATION_V1

if not TOKEN:
    raise SystemExit(
        "لم يتم ضبط التوكن. استخدم: export PROMO_BOT_TOKEN=... "
        "أو ضعه في ملف token.txt بجانب البوت."
    )

bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=True, num_threads=32)


def _with_429_retry(fn, attempts=4, max_wait=10):
    """عند الضغط الشديد يرفض تيليجرام بعض الطلبات مؤقتًا (429)؛ ننتظر المدة المطلوبة ونعيد المحاولة."""
    def wrapper(*args, **kwargs):
        for attempt in range(attempts):
            try:
                return fn(*args, **kwargs)
            except telebot.apihelper.ApiTelegramException as exc:
                if getattr(exc, "error_code", None) != 429 or attempt == attempts - 1:
                    raise
                wait = 1
                try:
                    wait = int(exc.result_json["parameters"]["retry_after"])
                except Exception:
                    pass
                time.sleep(min(max(wait, 1), max_wait) + 0.2)
    return wrapper


for _name in ("send_message", "get_chat_member", "answer_callback_query",
              "edit_message_text", "delete_message", "send_photo"):
    setattr(bot, _name, _with_429_retry(getattr(bot, _name)))

# ---------- فحص العضوية المتوازي (بدل فحص كل قناة بعد الأخرى) ----------
import concurrent.futures

_CHECK_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=16)
_JOINED_CACHE = {}
_JOINED_TTL = 20  # ثانية: نخزّن النتيجة الإيجابية فقط لتفادي تكرار نفس الطلب


def _member_joined(chat_id, user_id):
    key = (str(chat_id), user_id)
    exp = _JOINED_CACHE.get(key)
    if exp and exp > time.time():
        return True
    member = bot.get_chat_member(chat_id, user_id)
    joined = (
        member.status in ("creator", "administrator", "member")
        or (member.status == "restricted" and member.is_member)
    )
    if joined:
        if len(_JOINED_CACHE) > 20000:
            _JOINED_CACHE.clear()
        _JOINED_CACHE[key] = time.time() + _JOINED_TTL
    return joined


def check_many_joined(chat_ids, user_id):
    """يفحص عضوية المستخدم في عدة قنوات بالتوازي. يعيد {chat_id: True/False/None (None = تعذّر الفحص)}."""
    futures = {cid: _CHECK_POOL.submit(_member_joined, cid, user_id) for cid in chat_ids}
    out = {}
    for cid, fut in futures.items():
        try:
            out[cid] = fut.result(timeout=40)
        except Exception as exc:
            print(f"Membership check failed for {cid}: {exc}")
            out[cid] = None
    return out


# ---------- حارس الإغراق: يمنع مستخدمًا واحدًا من احتلال خيوط المعالجة ----------
FLOOD_MAX_EVENTS = 10     # أقصى عدد ضغطات/رسائل
FLOOD_WINDOW = 2.0        # خلال هذه المدة بالثواني
_flood_hits = {}
_flood_lock = threading.Lock()


def _is_flood(user_id):
    if ADMIN_ID and user_id == ADMIN_ID:
        return False
    now = time.monotonic()
    with _flood_lock:
        hits = _flood_hits.get(user_id)
        if hits is None:
            if len(_flood_hits) > 20000:
                _flood_hits.clear()
            hits = _flood_hits[user_id] = []
        hits.append(now)
        while hits and now - hits[0] > FLOOD_WINDOW:
            hits.pop(0)
        return len(hits) > FLOOD_MAX_EVENTS


# يجب أن يبقى هذان المعالجان أول معالجين في الملف حتى يُفحصا قبل أي معالج آخر.
@bot.message_handler(
    func=lambda m: m.chat.type == "private" and m.from_user is not None and _is_flood(m.from_user.id),
    content_types=["text", "photo", "video", "document", "audio", "voice", "sticker",
                   "contact", "location", "animation", "video_note", "poll"]
)
def flood_drop_message(message):
    pass


@bot.callback_query_handler(func=lambda c: _is_flood(c.from_user.id))
def flood_drop_callback(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass



def connect():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        # وضع WAL ومزامنة أخف: قراءة/كتابة أسرع بكثير على التخزين البطيء للهاتف.
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    return con


def phone_is_verified(user_id):
    with connect() as con:
        row = con.execute(
            "SELECT phone_verified FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
    return bool(row and row["phone_verified"])


def require_phone(message):
    user_id = message.from_user.id
    if user_id == ADMIN_ID and ADMIN_ID:
        return True
    if onboarding_done(user_id):
        return True
    show_join_gate(message.chat.id, user_id)
    return False


def setup_db():
    with connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                points INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                reward INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS completions (
                user_id INTEGER NOT NULL,
                campaign_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, campaign_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                invited_id INTEGER PRIMARY KEY,
                inviter_id INTEGER NOT NULL
            )
        """)
        # إضافات آمنة: لا نحذف بيانات المستخدمين أو النقاط القديمة.
        user_columns = {
            row["name"] for row in con.execute("PRAGMA table_info(users)")
        }
        if "balance" not in user_columns:
            con.execute(
                "ALTER TABLE users ADD COLUMN balance INTEGER NOT NULL DEFAULT 0"
            )
        if "phone_number" not in user_columns:
            con.execute("ALTER TABLE users ADD COLUMN phone_number TEXT")
        if "phone_verified" not in user_columns:
            con.execute(
                "ALTER TABLE users ADD COLUMN phone_verified INTEGER NOT NULL DEFAULT 0"
            )
        if "phone_verified_at" not in user_columns:
            con.execute("ALTER TABLE users ADD COLUMN phone_verified_at REAL")
        con.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS referral_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                inviter_id INTEGER NOT NULL,
                invited_id INTEGER NOT NULL,
                kind TEXT NOT NULL
            )
        """)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_ref_events_ts ON referral_events(ts)"
        )
        # --- ترقيات آمنة (لا تحذف شيئاً): السجل التفصيلي، الحظر، خطوات التحقق ---
        ev_cols = {row["name"] for row in con.execute("PRAGMA table_info(referral_events)")}
        if "detail" not in ev_cols:
            con.execute("ALTER TABLE referral_events ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_ref_events_invited ON referral_events(invited_id)"
        )
        u_cols = {row["name"] for row in con.execute("PRAGMA table_info(users)")}
        legacy_users = "terms_ok" not in u_cols
        for _name, _ddl in (
            ("terms_ok", "INTEGER NOT NULL DEFAULT 0"),
            ("captcha_ok", "INTEGER NOT NULL DEFAULT 0"),
            ("group_ok", "INTEGER NOT NULL DEFAULT 0"),
            ("captcha_answer", "TEXT"),
            ("banned", "INTEGER NOT NULL DEFAULT 0"),
            ("banned_at", "REAL"),
            ("ban_reason", "TEXT NOT NULL DEFAULT ''"),
            ("first_name", "TEXT"),
            ("username", "TEXT"),
            ("created_at", "REAL"),
        ):
            if _name not in u_cols:
                con.execute(f"ALTER TABLE users ADD COLUMN {_name} {_ddl}")
        if legacy_users:
            # المستخدمون الموثّقون سابقاً لا يُعاد اختبارهم.
            con.execute(
                "UPDATE users SET terms_ok=1, captcha_ok=1, group_ok=1 WHERE phone_verified=1"
            )
        con.execute("""
            CREATE TABLE IF NOT EXISTS group_words (
                user_id INTEGER PRIMARY KEY,
                at REAL NOT NULL
            )
        """)
        # سجل دائم بالأرقام المستخدمة: لا يُحذف حتى لو حُذف المستخدم أو تغيّر أيديه.
        con.execute("""
            CREATE TABLE IF NOT EXISTS used_phones (
                phone TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        for _row in con.execute(
            "SELECT user_id, phone_number FROM users "
            "WHERE phone_verified=1 AND phone_number IS NOT NULL "
            "ORDER BY phone_verified_at"
        ).fetchall():
            _norm = "".join(c for c in str(_row["phone_number"]) if c.isdigit())
            if _norm.startswith("00"):
                _norm = _norm[2:]
            if _norm:
                con.execute(
                    "INSERT OR IGNORE INTO used_phones(phone, user_id, created_at) "
                    "VALUES(?,?,?)", (_norm, _row["user_id"], time.time())
                )
        con.execute("""
            CREATE TABLE IF NOT EXISTS withdrawal_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                cash_code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS gift_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                amount INTEGER NOT NULL,
                max_uses INTEGER NOT NULL,
                used_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                replied INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS gift_redemptions (
                code_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at REAL NOT NULL,
                PRIMARY KEY (code_id, user_id)
            )
        """)



def get_setting(key, default=""):
    with connect() as con:
        row = con.execute("SELECT value FROM bot_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def set_setting(key, value):
    with connect() as con:
        con.execute(
            "INSERT INTO bot_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value))
        )

def maintenance_is_on():
    return get_setting("maintenance", "0") == "1"


def _int_setting(key, default):
    try:
        return int(get_setting(key, str(default)))
    except (TypeError, ValueError):
        return default


def referral_reward():
    return _int_setting("referral_reward", REFERRAL_CASH_REWARD)


def withdraw_amount():
    return _int_setting("withdraw_amount", WITHDRAW_AMOUNT)


def daily_withdraw_limit():
    return max(1, _int_setting("daily_withdraw_limit", DAILY_WITHDRAW_LIMIT))


def daily_gift_amount():
    return max(0, _int_setting("daily_gift_amount", 0))


def weekly_gift_amount():
    return max(0, _int_setting("weekly_gift_amount", 0))


def start_of_today():
    now = datetime.datetime.now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class StyledButton(InlineKeyboardButton):
    """زر إنلاين يدعم لون الزر (primary=أزرق، success=أخضر، danger=أحمر)."""

    def __init__(self, *args, style=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.style = style

    def to_dict(self):
        data = super().to_dict()
        if self.style:
            data["style"] = self.style
        return data


_kb_cleared = set()


def _clear_old_reply_keyboard(user_id):
    """يزيل لوحة الأزرار السفلية القديمة (مرة واحدة) كي تظهر القائمة التفاعلية فقط."""
    if user_id != ADMIN_ID and user_id in _kb_cleared:
        return
    try:
        tmp = bot.send_message(user_id, "⏳", reply_markup=ReplyKeyboardRemove())
        bot.delete_message(user_id, tmp.message_id)
        _kb_cleared.add(user_id)
    except Exception:
        pass


def main_menu(user_id):
    """القائمة الرئيسية التفاعلية (أزرار داخل الرسالة)."""
    _clear_old_reply_keyboard(user_id)
    kb = InlineKeyboardMarkup(row_width=2)
    kb.row(
        StyledButton("💰 رصيدي", callback_data="menu:balance", style="primary"),
        StyledButton("💸 سحب الأرباح", callback_data="menu:withdraw", style="success"),
    )
    kb.row(
        InlineKeyboardButton("🎁 الهدية اليومية", callback_data="menu:daily"),
        InlineKeyboardButton("🎁 الهدية الأسبوعية", callback_data="menu:weekly"),
    )
    kb.row(
        InlineKeyboardButton("👤 حسابي", callback_data="menu:account"),
        InlineKeyboardButton("🔗 رابط الإحالة", callback_data="menu:referral"),
    )
    kb.row(
        InlineKeyboardButton("🎁 إدخال الكود", callback_data="menu:gift"),
        InlineKeyboardButton("🏆 المتصدرون", callback_data="menu:leaders"),
    )
    kb.row(InlineKeyboardButton("📩 مراسلة الدعم", callback_data="menu:support"))

    with connect() as con:
        row = con.execute(
            "SELECT phone_verified FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
    if not row or not row["phone_verified"]:
        kb.row(InlineKeyboardButton("📱 توثيق رقم الهاتف", callback_data="menu:phone"))

    if user_id == ADMIN_ID and ADMIN_ID:
        kb.row(InlineKeyboardButton("🔐 لوحة المسؤول", callback_data="menu:admin"))

    kb.row(StyledButton("👑 قناة المطور", url=PROGRAMMER_CHANNEL_URL, style="danger"))
    return kb


def welcome_text(user_id):
    with connect() as con:
        r = con.execute(
            "SELECT first_name FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    name = html.escape((r["first_name"] if r and r["first_name"] else "") or "صديقي")
    return (
        f"أهلاً ومرحباً بك <b>{name}</b> في بوت <b>Abo Ali RF</b> الرسمي! 👋✨\n\n"
        "اختر الخدمة المطلوبة من القائمة التفاعلية المطورة أدناه:"
    )


def send_front(chat_id, text, reply_markup=None):
    """يرسل رسالة الواجهة مع صورة الواجهة إن حدّدها المدير."""
    photo = get_setting("front_photo", "")
    if photo:
        try:
            return bot.send_photo(
                chat_id, photo, caption=text, reply_markup=reply_markup
            )
        except Exception as exc:
            print(f"Front photo send failed: {exc}")
    return bot.send_message(chat_id, text, reply_markup=reply_markup)


def show_phone_gate(chat_id, user_id):
    if ADMIN_ID and user_id == ADMIN_ID:
        send_front(
            chat_id,
            welcome_text(user_id),
            reply_markup=main_menu(user_id)
        )
        return

    phone_waiting.add(user_id)
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.row(KeyboardButton("📲 مشاركة رقم الهاتف السوري 📱", request_contact=True))
    bot.send_message(
        chat_id,
        progress_line("phone") + "\n\n⚠️ <b>خطوة أمان إجبارية:</b>\n\n"
        "يرجى الضغط على الزر أدناه لمشاركة رقم هاتفك السوري للاستمرار (+963):",
        reply_markup=kb
    )


def _try_referral_reward(user_id):
    """يصرف مكافأة الإحالة فور إكمال المدعو كل الخطوات (دون انتظار /start جديد)."""
    try:
        with connect() as con:
            r = con.execute(
                "SELECT first_name FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        complete_referral_reward(user_id, (r["first_name"] if r else None) or "مشارك")
    except Exception as exc:
        print(f"Referral reward (gate) error for {user_id}: {exc}")


def _show_subs_gate(chat_id, user_id, edit_message=None):
    with connect() as con:
        rows = con.execute(
            "SELECT chat_id, title, url FROM campaigns "
            "WHERE active=1 ORDER BY id"
        ).fetchall()

    if not rows:
        if edit_message:
            try:
                bot.delete_message(chat_id, edit_message.message_id)
            except Exception:
                pass

        if phone_is_verified(user_id) or (
            ADMIN_ID and user_id == ADMIN_ID
        ):
            _try_referral_reward(user_id)
            send_front(
                chat_id,
                welcome_text(user_id),
                reply_markup=main_menu(user_id)
            )
        else:
            show_phone_gate(chat_id, user_id)
        return

    # من اشترك في كل القنوات لا تُعرض له بوابة الانضمام مرة أخرى.
    if campaigns_are_joined(user_id):
        if edit_message:
            try:
                bot.delete_message(chat_id, edit_message.message_id)
            except Exception:
                pass
        if phone_is_verified(user_id) or (
            ADMIN_ID and user_id == ADMIN_ID
        ):
            _try_referral_reward(user_id)
            send_front(
                chat_id,
                welcome_text(user_id),
                reply_markup=main_menu(user_id)
            )
        else:
            show_phone_gate(chat_id, user_id)
        return

    kb = InlineKeyboardMarkup()
    for row in rows:
        kb.row(InlineKeyboardButton("📢 " + row["title"], url=row["url"]))
    kb.row(InlineKeyboardButton(
        "✅ تحقّق من الاشتراك", callback_data="verify_all"
    ))

    text = (
        progress_line("subs") + "\n\n"
        "🌟 <b>أهلًا بك في Abo Ali RF!</b>\n\n"
        "للمتابعة، انضم إلى جميع القنوات التالية، ثم اضغط زر التحقق."
    )

    if edit_message:
        try:
            bot.edit_message_text(
                text, chat_id, edit_message.message_id, reply_markup=kb
            )
            return
        except Exception:
            pass
        try:
            bot.edit_message_caption(
                text, chat_id, edit_message.message_id, reply_markup=kb
            )
            return
        except Exception:
            pass

    send_front(chat_id, text, reply_markup=kb)


# ================= التحقق متعدد الخطوات (نفس خطوات الفيديو) =================
# الترتيب: الشروط ← رقم الهاتف ← اختبار الفاكهة ← كلمة الكروب ← الاشتراك بالقنوات

FRUITS = [("تفاح", "🍎"), ("عنب", "🍇"), ("برتقال", "🍊"), ("موز", "🍌"),
          ("فراولة", "🍓"), ("بطيخ", "🍉"), ("ليمون", "🍋"), ("كرز", "🍒")]

TERMS_TEXT = (
    "📜 <b>تنبيه وشروط الاستخدام</b>\n\n"
    "• يجب إكمال جميع خطوات التحقق للحصول على رابط الإحالة.\n"
    "• تُحتسب الإحالة فقط بعد أن يُكمل المدعو كل الخطوات ويبقى مشتركاً في القنوات.\n"
    "• يُمنع استخدام أرقام وهمية أو حسابات متعددة، ويؤدي ذلك إلى الحظر وحذف الرصيد.\n"
    "• قد تتم مراجعة الأرصدة دورياً، وقرار الإدارة نهائي.\n\n"
    "بالضغط على زر <b>«موافق على الشروط»</b> أدناه فإنك توافق على الشروط وعلى حفظ رقم هاتفك للتحقق فقط."
)


def is_banned(user_id):
    try:
        with connect() as con:
            row = con.execute(
                "SELECT banned FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        return bool(row and row["banned"])
    except sqlite3.Error:
        return False


def next_step(user_id):
    """terms / phone / captcha / group / subs"""
    with connect() as con:
        r = con.execute(
            "SELECT terms_ok, phone_verified, captcha_ok, group_ok FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
    if not r or not r["terms_ok"]:
        return "terms"
    if not r["phone_verified"]:
        return "phone"
    if not r["captcha_ok"]:
        return "captcha"
    if not r["group_ok"]:
        return "group"
    return "subs"


def onboarding_done(user_id):
    """أكمل الشروط والهاتف والفاكهة والكروب (الاشتراك بالقنوات يُفحص بشكل منفصل)."""
    return next_step(user_id) == "subs"


def mask_phone(phone):
    d = normalize_phone(phone)
    if len(d) <= 8:
        return d
    return d[:5] + "*" * (len(d) - 8) + d[-3:]


def _norm_ar(text):
    t = re.sub(r"[ً-ْـ]", "", text or "")
    t = t.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))
    return t.strip().lower()


def _is_verify_word(text):
    """يقبل الرسالة فقط إذا كانت كلمة التحقق وحدها (يتجاهل المسافات وعلامات الترقيم)."""
    t = re.sub(r"[^\w]", "", _norm_ar(text))
    return t == re.sub(r"[^\w]", "", _norm_ar(VERIFY_WORD))


_bot_username_cache = {}


def bot_username():
    if "u" not in _bot_username_cache:
        _bot_username_cache["u"] = bot.get_me().username
    return _bot_username_cache["u"]


_verify_group_cache = {}


def verify_group_info():
    """(id, type) لكروب التحقق، أو None إن تعذّر الوصول إليه."""
    if "g" not in _verify_group_cache:
        try:
            chat = bot.get_chat(VERIFY_GROUP)
            _verify_group_cache["g"] = (chat.id, chat.type)
        except Exception as exc:
            print(f"Verify group lookup failed: {exc}")
            return None
    return _verify_group_cache["g"]


def chat_member_state(chat, user_id):
    """True عضو، False غير عضو، None تعذّر الفحص."""
    try:
        member = bot.get_chat_member(chat, user_id)
        return (
            member.status in ("creator", "administrator", "member")
            or (member.status == "restricted" and getattr(member, "is_member", False))
        )
    except Exception as exc:
        print(f"Membership check error {chat}/{user_id}: {exc}")
        return None


def has_group_word(user_id):
    with connect() as con:
        return con.execute(
            "SELECT 1 FROM group_words WHERE user_id=?", (user_id,)
        ).fetchone() is not None


_admin_alert_ts = {}


def alert_admin_once(key, text, every=3600):
    if not ADMIN_ID or time.time() - _admin_alert_ts.get(key, 0) < every:
        return
    _admin_alert_ts[key] = time.time()
    try:
        bot.send_message(ADMIN_ID, text)
    except Exception as exc:
        print(f"Admin alert failed: {exc}")


def ensure_verify_group_campaign():
    """يضمن وجود كروب التحقق ضمن قنوات الاشتراك الإجباري (مكافأته صفر)."""
    old_group = get_setting("verify_group_cur", "")
    with connect() as con:
        if old_group and old_group.lower() != VERIFY_GROUP.lower():
            # تغيّر كروب التحقق: احذف القديم من الحملات وصفّر كلمات التحقق المسجّلة فيه.
            con.execute(
                "DELETE FROM completions WHERE campaign_id IN "
                "(SELECT id FROM campaigns WHERE lower(chat_id)=lower(?))", (old_group,)
            )
            con.execute("DELETE FROM campaigns WHERE lower(chat_id)=lower(?)", (old_group,))
            con.execute("DELETE FROM group_words")
        con.execute(
            "DELETE FROM campaigns WHERE title=? AND lower(chat_id)<>lower(?)",
            (VERIFY_GROUP_TITLE, VERIFY_GROUP)
        )
        row = con.execute(
            "SELECT id FROM campaigns WHERE chat_id=?", (VERIFY_GROUP,)
        ).fetchone()
        if row:
            con.execute(
                "UPDATE campaigns SET active=1, title=?, url=? WHERE id=?",
                (VERIFY_GROUP_TITLE, VERIFY_GROUP_URL, row["id"])
            )
        else:
            con.execute(
                "INSERT INTO campaigns(chat_id,title,url,reward,active) VALUES(?,?,?,0,1)",
                (VERIFY_GROUP, VERIFY_GROUP_TITLE, VERIFY_GROUP_URL)
            )
    set_setting("verify_group_cur", VERIFY_GROUP)


_PROGRESS_STEPS = [
    ("terms", "الشروط"),
    ("phone", "توثيق الهاتف"),
    ("captcha", "اختبار الفاكهة"),
    ("group", "كروب التحقق"),
    ("subs", "الاشتراك بالقنوات"),
]


def progress_line(step):
    idx = next((i for i, (k, _) in enumerate(_PROGRESS_STEPS) if k == step), 0)
    total = len(_PROGRESS_STEPS)
    bar = "🟩" * idx + "🟨" + "⬜" * (total - idx - 1)
    return f"📍 <b>الخطوة {idx + 1} من {total}</b> — {_PROGRESS_STEPS[idx][1]}\n{bar}"


def show_terms(chat_id):
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("موافق على الشروط ✅", callback_data="terms_ok"))
    bot.send_message(chat_id, progress_line("terms") + "\n\n" + TERMS_TEXT, reply_markup=kb)


def show_captcha(chat_id, user_id):
    target = random.choice(FRUITS)
    options = random.sample(FRUITS, 4)
    if target not in options:
        options[random.randrange(4)] = target
    random.shuffle(options)
    with connect() as con:
        con.execute(
            "UPDATE users SET captcha_answer=? WHERE user_id=?", (target[0], user_id)
        )
    kb = InlineKeyboardMarkup()
    kb.row(*[InlineKeyboardButton(f"{n} {e}", callback_data=f"fruit:{n}") for n, e in options[:2]])
    kb.row(*[InlineKeyboardButton(f"{n} {e}", callback_data=f"fruit:{n}") for n, e in options[2:]])
    bot.send_message(
        chat_id,
        progress_line("captcha") + "\n\n🔐 <b>اختبار التحقق من الفاكهة</b>\n\n"
        "🛡 <b>خطوة حماية سريعة للتأكد أنك إنسان وليس بوتاً:</b>\n\n"
        f"🎯 <b>الفاكهة المطلوبة:</b> {target[0]} {target[1]}\n\n"
        "👇 اختر الزر المطابق للفاكهة المطلوبة من الأسفل:",
        reply_markup=kb
    )


def show_group_gate(chat_id):
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("الدخول إلى الكروب 🔗", url=VERIFY_GROUP_URL))
    kb.row(InlineKeyboardButton("تحقق من الكروب ✅", callback_data="grp_check"))
    bot.send_message(
        chat_id,
        progress_line("group") + "\n\n⚠️ <b>اختبار الكروب الإجباري:</b>\n\n"
        "1️⃣ اضغط على زر <b>(الدخول إلى الكروب)</b> أدناه وانضم إلى الكروب.\n"
        f"2️⃣ أرسل كلمة <b>{html.escape(VERIFY_WORD)}</b> فقط داخل الكروب.\n"
        "3️⃣ سيتعرف عليك البوت فوراً ويتحقق منك، ثم عد واضغط على زر <b>(تحقق من الكروب)</b>.",
        reply_markup=kb
    )


def show_join_gate(chat_id, user_id, edit_message=None):
    """يعرض الخطوة التالية المطلوبة: الشروط ← الهاتف ← الفاكهة ← الكروب ← القنوات."""
    if ADMIN_ID and user_id == ADMIN_ID:
        return _show_subs_gate(chat_id, user_id, edit_message)
    step = next_step(user_id)
    if step != "subs" and edit_message is not None:
        try:
            bot.delete_message(chat_id, edit_message.message_id)
        except Exception:
            pass
    if step == "terms":
        show_terms(chat_id)
    elif step == "phone":
        show_phone_gate(chat_id, user_id)
    elif step == "captcha":
        show_captcha(chat_id, user_id)
    elif step == "group":
        show_group_gate(chat_id)
    else:
        _show_subs_gate(chat_id, user_id, edit_message)


def ensure_referral_reward_column():
    with connect() as con:
        columns = [
            row[1] for row in con.execute(
                "PRAGMA table_info(referrals)"
            ).fetchall()
        ]
        if "rewarded" not in columns:
            # الإحالات القديمة تُعدّ مدفوعة مسبقاً حتى لا تتكرر مكافآتها.
            con.execute(
                "ALTER TABLE referrals "
                "ADD COLUMN rewarded INTEGER NOT NULL DEFAULT 1"
            )
        if "penalized" not in columns:
            # 1 = خُصمت مكافأتها بعد مغادرة المدعو لإحدى القنوات (لا تُحتسب ولا تُصرف مجددًا).
            con.execute(
                "ALTER TABLE referrals ADD COLUMN penalized INTEGER NOT NULL DEFAULT 0"
            )
        if "reward_paid" not in columns:
            con.execute(
                "ALTER TABLE referrals ADD COLUMN reward_paid INTEGER NOT NULL DEFAULT 0"
            )
        if "sayad_member_at_entry" not in columns:
            # -1 تعني أن فحص العضوية تعذّر وقت الدخول؛ 0 غير عضو، 1 عضو.
            con.execute(
                "ALTER TABLE referrals "
                "ADD COLUMN sayad_member_at_entry INTEGER NOT NULL DEFAULT -1"
            )


def ensure_programmer_campaign():
    """يضمن وجود قناة المبرمج كقناة اشتراك إجبارية ونشطة (بدون نقاط)."""
    with connect() as con:
        row = con.execute(
            "SELECT id FROM campaigns WHERE chat_id=?",
            (PROGRAMMER_CHANNEL,)
        ).fetchone()
        if row:
            con.execute(
                "UPDATE campaigns SET active=1, title=?, url=? WHERE id=?",
                (PROGRAMMER_CHANNEL_TITLE, PROGRAMMER_CHANNEL_URL, row["id"])
            )
        else:
            con.execute(
                "INSERT INTO campaigns(chat_id,title,url,reward,active) "
                "VALUES(?,?,?,0,1)",
                (PROGRAMMER_CHANNEL, PROGRAMMER_CHANNEL_TITLE,
                 PROGRAMMER_CHANNEL_URL)
            )


def is_sayad_member(user_id):
    """True: عضو حالي، False: ليس عضوًا، None: تعذر التحقق."""
    try:
        member = bot.get_chat_member(PROGRAMMER_CHANNEL, user_id)
        return (
            member.status in ("creator", "administrator", "member")
            or (
                member.status == "restricted"
                and getattr(member, "is_member", False)
            )
        )
    except Exception as exc:
        print(
            f"Sayad membership check error for {user_id}: "
            f"{type(exc).__name__}: {exc}"
        )
        return None


# الأحداث التي تُرسل للمدير فوراً (البث المباشر)
LIVE_KINDS = {
    "joined", "rewarded", "penalized", "rej_member", "rej_foreign", "rej_dupphone",
    "rej_banned", "ref_self", "ref_unknown", "ref_ignored",
}
_live_q = queue.Queue()


def log_ref_event(con, inviter_id, invited_id, kind, once=True, detail=""):
    """يسجّل حدثاً في سجل الإحالة التفصيلي (مع سبب/تفصيل نصي)."""
    if once and con.execute(
        "SELECT 1 FROM referral_events WHERE invited_id=? AND kind=?",
        (invited_id, kind)
    ).fetchone():
        return
    con.execute(
        "INSERT INTO referral_events(ts, inviter_id, invited_id, kind, detail) VALUES(?,?,?,?,?)",
        (time.time(), inviter_id, invited_id, kind, detail or "")
    )
    if kind in LIVE_KINDS:
        _live_q.put((inviter_id, invited_id, kind, detail or ""))


def log_step(user_id, kind, detail="", once=True):
    """يسجّل خطوة للمدعو إن كان محالاً (لا يفعل شيئاً لغير المحالين). لا تستدعِه داخل معاملة مفتوحة."""
    try:
        with connect() as con:
            row = con.execute(
                "SELECT inviter_id FROM referrals WHERE invited_id=?", (user_id,)
            ).fetchone()
            if not row:
                row = con.execute(
                    "SELECT inviter_id FROM referral_events WHERE invited_id=? ORDER BY id LIMIT 1",
                    (user_id,)
                ).fetchone()
            if row:
                log_ref_event(con, row["inviter_id"], user_id, kind, once=once, detail=detail)
    except Exception as exc:
        print(f"log_step error: {exc}")


def normalize_phone(phone):
    """يوحّد صيغة الرقم (أرقام فقط بدون + أو 00 أو مسافات)."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    return digits


def is_syrian_phone(phone):
    """True إذا كان الرقم سوريًا (يبدأ بمفتاح الدولة 963)."""
    digits = normalize_phone(phone)
    return digits.startswith("963") and len(digits) >= 11


def process_referral_reward(invited_id):
    # لا تُصرف المكافأة قبل توثيق هاتف المدعو.
    if not phone_is_verified(invited_id):
        return None

    # ولا قبل إكمال الشروط واختبار الفاكهة واختبار الكروب.
    if not onboarding_done(invited_id):
        return None

    ensure_referral_reward_column()

    with connect() as con:
        row = con.execute(
            "SELECT phone_number, banned FROM users WHERE user_id=?", (invited_id,)
        ).fetchone()
        referral = con.execute(
            "SELECT inviter_id, sayad_member_at_entry FROM referrals "
            "WHERE invited_id=? AND rewarded=0",
            (invited_id,)
        ).fetchone()

        if not referral:
            return None

        inviter_id = referral["inviter_id"]
        membership_at_entry = referral["sayad_member_at_entry"]
        inviter_row = con.execute(
            "SELECT banned FROM users WHERE user_id=?", (inviter_id,)
        ).fetchone()

        # الحسابات المحظورة لا تُحتسب لها ولا عنها إحالات.
        if row and row["banned"]:
            log_ref_event(con, inviter_id, invited_id, "rej_banned", detail="المدعو محظور")
            return None
        if inviter_row and inviter_row["banned"]:
            log_ref_event(con, inviter_id, invited_id, "rej_banned", detail="صاحب الرابط (المُحيل) محظور")
            return None

        # الإحالة تُحتسب فقط إذا كان رقم المدعو سوريًا.
        if not row or not is_syrian_phone(row["phone_number"]):
            print(f"Referral skipped for {invited_id}: non-Syrian phone")
            log_ref_event(
                con, inviter_id, invited_id, "rej_foreign",
                detail=f"الرقم {mask_phone(row['phone_number'] if row else '')} ليس سورياً"
            )
            return None

        # هذا التحديث المشروط يمنع صرف المكافأة أكثر من مرة.
        amount = referral_reward()
        cur = con.execute(
            "UPDATE referrals SET rewarded=1, reward_paid=? "
            "WHERE invited_id=? AND rewarded=0",
            (amount, invited_id)
        )
        if cur.rowcount != 1:
            return None

        cur = con.execute(
            "UPDATE users SET balance=balance+? "
            "WHERE user_id=?",
            (amount, inviter_id)
        )
        if cur.rowcount != 1:
            raise RuntimeError("صاحب الإحالة غير موجود في جدول users")

        inviter = con.execute(
            "SELECT balance FROM users WHERE user_id=?",
            (inviter_id,)
        ).fetchone()
        log_ref_event(
            con, inviter_id, invited_id, "rewarded",
            detail=f"+{amount:,} ل.س — رصيد المُحيل الآن {inviter['balance']:,} ل.س"
        )
        total = con.execute(
            "SELECT COUNT(*) FROM referrals "
            "WHERE inviter_id=? AND rewarded=1 AND penalized=0",
            (inviter_id,)
        ).fetchone()[0]

        return inviter_id, inviter["balance"], total


def campaigns_are_joined(user_id):
    with connect() as con:
        rows = con.execute(
            "SELECT chat_id FROM campaigns WHERE active=1"
        ).fetchall()
    if not rows:
        return True
    results = check_many_joined([r["chat_id"] for r in rows], user_id)
    return all(v is True for v in results.values())


def complete_referral_reward(invited_id, invited_name):
    reward_info = process_referral_reward(invited_id)
    if not reward_info:
        return

    inviter_id, new_balance, referral_count = reward_info
    invited_name = html.escape(invited_name or "مشارك")
    try:
        bot.send_message(
            inviter_id,
            "🎉 <b>هنيئاً لك! إحالة ناجحة</b>\n\n"
            f"👤 <b>{invited_name}</b> انضم عبر رابط دعوتك\n"
            "✅ أكمل الاشتراك في جميع القنوات المطلوبة ووثّق رقم هاتفه\n\n"
            f"💰 حصلت على: <b>{referral_reward():,} ل.س</b>\n"
            f"💵 رصيدك الجديد: <b>{new_balance:,} ل.س</b>\n"
            f"👥 عدد إحالاتك المكتملة: <b>{referral_count}</b>\n\n"
            "🔗 شارك رابطك للمزيد من الأرباح 💥",
            parse_mode="HTML"
        )
    except Exception as exc:
        print(f"Referral notification failed for inviter {inviter_id}: {exc}")


_MEMBERSHIP_TEXT = {1: "عضو", 0: "غير عضو", -1: "تعذّر الفحص"}


def _record_referral_attempt(con, user_id, referrer, snapshot, is_new, already_verified):
    """يقرّر مصير رابط الإحالة ويسجّل كل حالة (مقبولة أو مرفوضة) مع السبب."""
    if referrer == user_id:
        log_ref_event(con, user_id, user_id, "ref_self", detail="فتح رابط الإحالة الخاص به")
        return
    inviter = con.execute(
        "SELECT user_id FROM users WHERE user_id=?", (referrer,)
    ).fetchone()
    if not inviter:
        log_ref_event(con, referrer, user_id, "ref_unknown",
                      detail=f"صاحب الرابط {referrer} غير مسجّل في البوت")
        return
    prior = con.execute(
        "SELECT inviter_id FROM referrals WHERE invited_id=?", (user_id,)
    ).fetchone()
    if prior:
        if prior["inviter_id"] != referrer:
            log_ref_event(con, referrer, user_id, "ref_ignored",
                          detail=f"له مُحيل مسجّل سابقاً ({prior['inviter_id']}) فأُهمل هذا الرابط")
        return
    if not is_new and already_verified:
        log_ref_event(con, referrer, user_id, "ref_ignored",
                      detail="كان مسجّلاً وموثّق الهاتف قبل فتح الرابط")
        return
    con.execute(
        "INSERT OR IGNORE INTO referrals "
        "(invited_id, inviter_id, rewarded, sayad_member_at_entry) "
        "VALUES(?,?,0,?)",
        (user_id, referrer, snapshot)
    )
    log_ref_event(
        con, referrer, user_id, "joined",
        detail=f"دخل عبر رابط {referrer}"
               + ("" if is_new else " — كان مسجّلاً قبل فتح الرابط")
    )


def register_user(user_id, referrer=None, sayad_member_at_entry=-1, profile=None):
    ensure_referral_reward_column()
    first_name, username = (profile or (None, None))

    with connect() as con:
        exists = con.execute(
            "SELECT user_id, phone_verified FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
        is_new = exists is None

        if is_new:
            con.execute(
                "INSERT INTO users(user_id, first_name, username, created_at) VALUES(?,?,?,?)",
                (user_id, first_name, username, time.time())
            )
        elif profile:
            con.execute(
                "UPDATE users SET first_name=?, username=? WHERE user_id=?",
                (first_name, username, user_id)
            )

        if referrer:
            _record_referral_attempt(
                con, user_id, referrer, sayad_member_at_entry, is_new,
                bool(exists and exists["phone_verified"])
            )

        return is_new



# بوابة الحظر: أول المعالجات تسجيلاً، فلا يتفاعل المحظور مع أي ميزة.
_ALL_CONTENT = ["text", "contact", "document", "photo", "video", "voice", "audio",
                "sticker", "animation", "video_note", "location"]


@bot.message_handler(
    func=lambda m: m.chat.type == "private" and m.from_user.id != ADMIN_ID and is_banned(m.from_user.id),
    content_types=_ALL_CONTENT
)
def banned_message_gate(message):
    bot.send_message(
        message.chat.id,
        "🚫 <b>تم حظر حسابك من استخدام البوت.</b>",
        reply_markup=ReplyKeyboardRemove()
    )


@bot.callback_query_handler(func=lambda c: c.from_user.id != ADMIN_ID and is_banned(c.from_user.id))
def banned_callback_gate(call):
    bot.answer_callback_query(call.id, "🚫 تم حظر حسابك.", show_alert=True)


# بوابة الصيانة: تُسجّل قبل بقية المعالجات لمنع تفاعل المستخدمين أثناء الصيانة.
@bot.message_handler(func=lambda m: m.chat.type == "private" and maintenance_is_on() and m.from_user.id != ADMIN_ID)
def maintenance_message_gate(message):
    bot.send_message(
        message.chat.id,
        "🛠 <b>البوت في وضع الصيانة حاليًا.</b>\nنعتذر عن الإزعاج، حاول مجددًا لاحقًا."
    )

@bot.callback_query_handler(func=lambda c: maintenance_is_on() and c.from_user.id != ADMIN_ID)
def maintenance_callback_gate(call):
    bot.answer_callback_query(call.id, "🛠 البوت في وضع الصيانة حاليًا.", show_alert=True)


# ---------- معالجات خطوات التحقق ----------
@bot.callback_query_handler(func=lambda c: c.data == "terms_ok")
def cb_terms_ok(call):
    uid = call.from_user.id
    register_user(uid, profile=(call.from_user.first_name, call.from_user.username))
    with connect() as con:
        con.execute("UPDATE users SET terms_ok=1 WHERE user_id=?", (uid,))
    log_step(uid, "step_terms")
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except Exception:
        pass
    bot.send_message(call.message.chat.id, "✅ <b>تمت الموافقة على الشروط بنجاح.</b>")
    show_join_gate(call.message.chat.id, uid)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fruit:"))
def cb_fruit(call):
    uid = call.from_user.id
    if next_step(uid) != "captcha":
        bot.answer_callback_query(call.id)
        return
    choice = call.data.split(":", 1)[1]
    with connect() as con:
        row = con.execute(
            "SELECT captcha_answer FROM users WHERE user_id=?", (uid,)
        ).fetchone()
    wanted = row["captcha_answer"] if row else None
    if wanted and choice == wanted:
        with connect() as con:
            con.execute("UPDATE users SET captcha_ok=1, captcha_answer=NULL WHERE user_id=?", (uid,))
        log_step(uid, "step_captcha")
        bot.answer_callback_query(call.id, "✅ إجابة صحيحة")
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        bot.send_message(call.message.chat.id, "✅ <b>تم اجتياز اختبار الفاكهة بنجاح!</b>")
        show_join_gate(call.message.chat.id, uid)
    else:
        log_step(uid, "captcha_fail", f"اختار «{choice}» والمطلوب «{wanted}»", once=False)
        bot.answer_callback_query(call.id, "❌ إجابة خاطئة، حاول مرة أخرى", show_alert=True)
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        show_captcha(call.message.chat.id, uid)


def _is_verify_group_chat(chat):
    uname = getattr(chat, "username", None)
    if uname and ("@" + uname).lower() == VERIFY_GROUP.lower():
        return True
    info = _verify_group_cache.get("g")
    return bool(info and chat.id == info[0])


# ---------- حماية كروب التحقق (الروابط والكلمات الخاطئة) ----------
LINK_MAX_VIOLATIONS = 3   # المخالفة 1 و2 تنبيه، والثالثة حظر
WORD_MAX_WRONG = 4        # أكثر من 4 كلمات خاطئة = حظر

_LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.(?:me|dog)/|tg://|"
    r"\b[\w-]+\.(?:com|net|org|me|io|info|xyz|ru|co|app|link|ly|gg|tk|cc|to|live|site|online|shop|store|bot)\b)",
    re.I,
)


def _has_link(message):
    for ent in (message.entities or []) + (getattr(message, "caption_entities", None) or []):
        if ent.type in ("url", "text_link"):
            return True
    text = message.text or getattr(message, "caption", None) or ""
    return bool(_LINK_RE.search(text))


def _is_guarded_group_msg(m):
    return (
        m.chat.type in ("group", "supergroup")
        and m.from_user is not None
        and not m.from_user.is_bot
        and getattr(m, "sender_chat", None) is None
        and _is_verify_group_chat(m.chat)
    )


def _group_exempt(chat_id, uid):
    if ADMIN_ID and uid == ADMIN_ID:
        return True
    try:
        return bot.get_chat_member(chat_id, uid).status in ("creator", "administrator")
    except Exception:
        return False


def _group_strike(uid, kind):
    with connect() as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS group_strikes ("
            "user_id INTEGER NOT NULL, kind TEXT NOT NULL, "
            "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, kind))"
        )
        con.execute(
            "INSERT INTO group_strikes(user_id, kind, count) VALUES(?,?,1) "
            "ON CONFLICT(user_id, kind) DO UPDATE SET count=count+1",
            (uid, kind)
        )
        return con.execute(
            "SELECT count FROM group_strikes WHERE user_id=? AND kind=?", (uid, kind)
        ).fetchone()["count"]


def _mention(user):
    name = html.escape(user.first_name or "العضو")
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def _ban_group_offender(message, reason):
    user = message.from_user
    try:
        set_ban(user.id, True, reason)
    except Exception as exc:
        print(f"Bot-level ban failed for {user.id}: {exc}")
    try:
        bot.ban_chat_member(message.chat.id, user.id)
    except Exception as exc:
        print(f"Group ban failed for {user.id}: {exc}")
    try:
        bot.send_message(message.chat.id, f"🚫 تم حظر {_mention(user)} — {reason}")
    except Exception as exc:
        print(f"Group ban notice failed: {exc}")
    if ADMIN_ID:
        try:
            bot.send_message(
                ADMIN_ID,
                f"🚫 حظر تلقائي في كروب التحقق\n👤 <code>{user.id}</code> {html.escape(user.first_name or '')}\n📝 {reason}"
            )
        except Exception:
            pass


@bot.message_handler(
    func=lambda m: _is_guarded_group_msg(m) and _has_link(m),
    content_types=["text", "photo", "video", "document", "animation", "audio"]
)
def verify_group_links(message):
    user = message.from_user
    if _group_exempt(message.chat.id, user.id):
        return
    try:
        bot.delete_message(message.chat.id, message.message_id)
    except Exception as exc:
        print(f"Link delete failed: {exc}")
    count = _group_strike(user.id, "link")
    if count >= LINK_MAX_VIOLATIONS:
        _ban_group_offender(message, "تكرار إرسال الروابط في الكروب")
        return
    try:
        bot.send_message(
            message.chat.id,
            f"⚠️ {_mention(user)}، لا ترسل روابط يا محترم!\n"
            f"إذا تكررت المخالفة سيتم حظرك. (مخالفة {count}/{LINK_MAX_VIOLATIONS - 1})"
        )
    except Exception as exc:
        print(f"Link warning failed: {exc}")


@bot.message_handler(
    func=lambda m: (
        _is_guarded_group_msg(m)
        and bool(m.text)
        and not m.text.startswith("/")
        and not _is_verify_word(m.text)
    ),
    content_types=["text"]
)
def verify_group_wrong_word(message):
    user = message.from_user
    if has_group_word(user.id) or _group_exempt(message.chat.id, user.id):
        return
    count = _group_strike(user.id, "word")
    if count > WORD_MAX_WRONG:
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
        _ban_group_offender(message, "العبث بكلمة التحقق أكثر من 4 مرات")
        return
    left = WORD_MAX_WRONG - count
    warn = (
        "⚠️ هذه آخر محاولة، وإن أخطأت مرة أخرى ستُحظر."
        if left == 0 else f"المحاولات الخاطئة المتبقية قبل الحظر: {left}"
    )
    try:
        bot.reply_to(
            message,
            f"من فضلك اكتب كلمة <b>{html.escape(VERIFY_WORD)}</b> للتحقق.\n{warn}"
        )
    except Exception as exc:
        print(f"Wrong word reply failed: {exc}")


@bot.message_handler(
    func=lambda m: (
        m.chat.type in ("group", "supergroup")
        and bool(m.text)
        and m.from_user is not None
        and not m.from_user.is_bot
        and _is_verify_group_chat(m.chat)
        and _is_verify_word(m.text)
    ),
    content_types=["text"]
)
def verify_group_word(message):
    """كلمة التحقق داخل الكروب: يسجّلها البوت ويردّ على صاحبها (كما في الفيديو)."""
    uid = message.from_user.id
    with connect() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO group_words(user_id, at) VALUES(?,?)", (uid, time.time())
        )
        is_new = cur.rowcount == 1
    if not is_new:
        return
    log_step(uid, "step_group_word")
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("الذهاب إلى البوت 🤖", url=f"https://t.me/{bot_username()}"))
    try:
        bot.reply_to(
            message,
            "✅ <b>تم التحقق بنجاح!</b> اضغط على الزر أدناه للانتقال إلى البوت وإكمال الاشتراك في القنوات.",
            reply_markup=kb
        )
    except Exception as exc:
        print(f"Group word reply failed: {exc}")


@bot.callback_query_handler(func=lambda c: c.data == "grp_check")
def cb_group_check(call):
    uid = call.from_user.id
    if next_step(uid) != "group":
        bot.answer_callback_query(call.id)
        show_join_gate(call.message.chat.id, uid, edit_message=call.message)
        return
    info = verify_group_info()
    word_ok = has_group_word(uid) or bool(info and info[1] == "channel")
    if not word_ok:
        if info is None:
            alert_admin_once("grp_unreachable",
                             f"⚠️ تعذّر الوصول إلى {VERIFY_GROUP}. أضف البوت مشرفاً هناك حتى يرى كلمة التحقق.")
        bot.answer_callback_query(
            call.id,
            f"❌ لم أجد كلمة «{VERIFY_WORD}» منك في الكروب بعد. ادخل الكروب وأرسلها ثم اضغط تحقق.",
            show_alert=True
        )
        return
    state = chat_member_state(VERIFY_GROUP, uid)
    if state is False:
        bot.answer_callback_query(call.id, "❌ لست عضواً في الكروب. ادخل إليه أولاً.", show_alert=True)
        return
    if state is None:
        alert_admin_once("grp_member_check",
                         f"⚠️ لا أستطيع فحص عضوية {VERIFY_GROUP}. تأكد أن البوت مشرف فيه.")
    with connect() as con:
        con.execute("UPDATE users SET group_ok=1 WHERE user_id=?", (uid,))
    log_step(uid, "step_group")
    bot.answer_callback_query(call.id, "✅ تم التحقق")
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    bot.send_message(call.message.chat.id, "✅ <b>تم اجتياز اختبار الكروب بنجاح!</b>")
    show_join_gate(call.message.chat.id, uid)


@bot.message_handler(
    content_types=["document"],
    func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID
    and (m.caption or "").strip().lower().startswith("/restore")
)
def admin_restore_backup(message):
    doc = message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        bot.reply_to(message, "❌ الملف أكبر من 20MB (حد تيليجرام للبوتات).")
        return
    tmp = os.path.join(os.path.dirname(DB), "restore_tmp.db")
    try:
        info = bot.get_file(doc.file_id)
        data = bot.download_file(info.file_path)
        with open(tmp, "wb") as f:
            f.write(data)
        check = sqlite3.connect(tmp)
        try:
            good = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            has_users = check.execute(
                "SELECT 1 FROM sqlite_master WHERE name='users'"
            ).fetchone() is not None
        finally:
            check.close()
        if not (good and has_users):
            bot.reply_to(message, "❌ الملف ليس نسخة صالحة من قاعدة البيانات.")
            return
        make_backup("_pre_restore")
        shutil.copyfile(tmp, DB)
        for ext in ("-wal", "-shm"):
            try:
                os.remove(DB + ext)
            except OSError:
                pass
        setup_db()
        bot.reply_to(message, "✅ تم استرجاع النسخة بنجاح (حُفظت نسخة من الحالة السابقة قبل الاستبدال).")
    except Exception as exc:
        bot.reply_to(message, f"❌ فشل الاسترجاع: {html.escape(str(exc))}")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


@bot.message_handler(commands=["start"])
def start(message):
    user_id = message.from_user.id
    args = message.text.split(maxsplit=1)
    referrer = None

    if len(args) > 1 and args[1].startswith("ref"):
        try:
            referrer = int(args[1][3:])
        except ValueError:
            pass

    # لقطة لعضوية قناة الصياد وقت الدخول (العضو المؤكد مسبقاً لا تُحتسب إحالته).
    membership_snapshot = -1   # لم يعد لعضوية قناة المبرمج أي أثر على الإحالة

    register_user(
        user_id, referrer, membership_snapshot,
        profile=(message.from_user.first_name, message.from_user.username)
    )

    # يدعم استكمال الإحالة عند إعادة فتح رابطها بعد إصلاح الكود.
    if phone_is_verified(user_id) and campaigns_are_joined(user_id):
        try:
            complete_referral_reward(user_id, message.from_user.first_name or "مشارك")
        except Exception as exc:
            print(f"Referral reward on start error: {exc}")

    show_join_gate(message.chat.id, user_id)


@bot.message_handler(func=lambda m: m.text == "🚀 ابدأ")
def refresh_start(message):
    user_id = message.from_user.id

    with connect() as con:
        rows = con.execute(
            "SELECT chat_id FROM campaigns WHERE active=1"
        ).fetchall()

    all_joined = True
    for row in rows:
        try:
            member = bot.get_chat_member(row["chat_id"], user_id)
            joined = (
                member.status in ("creator", "administrator", "member")
                or (member.status == "restricted" and member.is_member)
            )
            if not joined:
                all_joined = False
                break
        except Exception:
            all_joined = False
            break

    if all_joined:
        if phone_is_verified(user_id):
            try:
                complete_referral_reward(
                    user_id, message.from_user.first_name or "مشارك"
                )
            except Exception as exc:
                print(f"Referral reward on refresh error: {exc}")
        if phone_is_verified(user_id) or (
            ADMIN_ID and user_id == ADMIN_ID
        ):
            bot.send_message(
                message.chat.id,
                "✅ <b>تم تحديث حالة الاشتراك!</b>\n\n"
                "أهلًا بك في Abo Ali RF.",
                reply_markup=main_menu(user_id)
            )
        else:
            show_phone_gate(message.chat.id, user_id)
    else:
        show_join_gate(message.chat.id, user_id)


@bot.message_handler(func=lambda m: m.text == "👤 حسابي")
def account(message):
    if not require_phone(message):
        return

    with connect() as con:
        user = con.execute(
            "SELECT balance FROM users WHERE user_id=?",
            (message.from_user.id,)
        ).fetchone()
        referrals = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND rewarded=1 AND penalized=0",
            (message.from_user.id,)
        ).fetchone()[0]
        pending = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND rewarded=0",
            (message.from_user.id,)
        ).fetchone()[0]

    balance = user["balance"] if user else 0
    full_name = html.escape(
        (message.from_user.first_name or "") +
        (" " + message.from_user.last_name if message.from_user.last_name else "")
    ).strip() or "—"
    text = (
        "👤 <b>حسابك</b>\n\n"
        f"📛 الاسم: {full_name}\n"
        f"🆔 رقم الحساب: <code>{message.from_user.id}</code>\n"
        f"👥 إحالاتك المكتملة: <b>{referrals}</b>\n"
        f"💵 رصيدك: <b>{balance:,} ل.س</b>"
    )
    if pending:
        text += f"\n⏳ إحالات قيد الإكمال: {pending}"
    bot.reply_to(message, text)


@bot.message_handler(func=lambda m: m.text == "🔗 رابط الإحالة")
def referral_link(message):
    if not require_phone(message):
        return
    me = bot.get_me()
    link = f"https://t.me/{me.username}?start=ref{message.from_user.id}"
    bot.reply_to(
        message,
        f"🔗 <b>رابط إحالتك الخاص</b>\n\n"
        f"<code>{link}</code>\n\n"
        f"شارك الرابط مع الآخرين للحصول على مكافأة {referral_reward():,} ل.س "
        "عن كل إحالة ناجحة جديدة."
    )


@bot.message_handler(func=lambda m: m.text == "💰 رصيدي")
def show_cash_balance(message):
    if not require_phone(message):
        return
    user_id = message.from_user.id
    with connect() as con:
        user = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        referrals = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND rewarded=1 AND penalized=0",
            (user_id,)
        ).fetchone()[0]
    balance = user["balance"] if user else 0
    remaining = max(0, withdraw_amount() - balance)
    bot.reply_to(
        message,
        "💰 <b>رصيدك النقدي</b>\n\n"
        f"💵 الرصيد: <b>{balance:,} ل.س</b>\n"
        f"👥 الإحالات الناجحة: <b>{referrals}</b>\n"
        f"🎯 الحد المطلوب للسحب: <b>{withdraw_amount():,} ل.س</b>\n"
        f"📌 المتبقي للوصول للحد: <b>{remaining:,} ل.س</b>"
    )


@bot.message_handler(func=lambda m: m.text == "💸 سحب رصيدي")
def begin_withdrawal(message):
    if not require_phone(message):
        return
    user_id = message.from_user.id
    with connect() as con:
        user = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        today_count = con.execute(
            "SELECT COUNT(*) FROM withdrawal_requests "
            "WHERE user_id=? AND created_at>=?",
            (user_id, start_of_today())
        ).fetchone()[0]

    balance = user["balance"] if user else 0
    if balance < withdraw_amount():
        bot.reply_to(
            message,
            f"❌ رصيدك {balance:,} ل.س. يجب أن يتوفر "
            f"{withdraw_amount():,} ل.س للسحب."
        )
        return

    if today_count >= daily_withdraw_limit():
        bot.reply_to(
            message,
            f"⏳ وصلت للحد اليومي لطلبات السحب "
            f"({daily_withdraw_limit()} طلبات). حاول غدًا."
        )
        return

    withdrawal_waiting[user_id] = "amount"
    bot.reply_to(
        message,
        "💸 <b>طلب سحب الرصيد</b>\n\n"
        f"أدخل مبلغ السحب بالأرقام. المبلغ المسموح هو "
        f"<b>{withdraw_amount()}</b> ل.س فقط.\n"
        "أرسل /cancel للإلغاء."
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id in withdrawal_waiting and bool(m.text) and not m.text.startswith("/"))
def process_withdrawal_input(message):
    if not require_phone(message):
        return
    user_id = message.from_user.id
    state = withdrawal_waiting.get(user_id)
    value = (message.text or "").strip()

    if value == "/cancel":
        withdrawal_waiting.pop(user_id, None)
        bot.reply_to(message, "تم إلغاء طلب السحب.")
        return

    if state == "amount":
        try:
            amount = int(value.replace(",", "").replace("٬", ""))
        except ValueError:
            bot.reply_to(message, "❌ أدخل المبلغ بالأرقام فقط، أو أرسل /cancel.")
            return

        if amount != withdraw_amount():
            bot.reply_to(
                message,
                f"❌ خطأ: حد السحب هو {withdraw_amount()} ل.س بالضبط. "
                "أعد إدخال المبلغ."
            )
            return

        with connect() as con:
            user = con.execute(
                "SELECT balance FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        if not user or user["balance"] < withdraw_amount():
            withdrawal_waiting.pop(user_id, None)
            bot.reply_to(message, "❌ رصيدك غير كافٍ للسحب.")
            return

        withdrawal_waiting[user_id] = "cash_code"
        bot.reply_to(
            message,
            "📱 أرسل معرّف الاستلام أو بيانات محفظة شام كاش اللازمة "
            "لاستلام الحوالة.\n\n"
            "⚠️ لا ترسل الرقم السري أو رمز SMS أو رمز الدخول للمحفظة."
        )
        return

    if state == "cash_code":
        if len(value) < 3 or len(value) > 100:
            bot.reply_to(message, "❌ البيانات غير صالحة. أعد إدخال معرّف الاستلام.")
            return

        wd_amount = withdraw_amount()
        now = time.time()
        try:
            with connect() as con:
                # قفل الكتابة قبل فحص المهلة والرصيد.
                con.execute("BEGIN IMMEDIATE")
                today_count = con.execute(
                    "SELECT COUNT(*) FROM withdrawal_requests "
                    "WHERE user_id=? AND created_at>=?",
                    (user_id, start_of_today())
                ).fetchone()[0]
                if today_count >= daily_withdraw_limit():
                    withdrawal_waiting.pop(user_id, None)
                    bot.reply_to(message, "⏳ وصلت للحد اليومي لطلبات السحب. حاول غدًا.")
                    return

                updated = con.execute(
                    "UPDATE users SET balance=balance-? "
                    "WHERE user_id=? AND balance>=?",
                    (wd_amount, user_id, wd_amount)
                )
                if updated.rowcount != 1:
                    withdrawal_waiting.pop(user_id, None)
                    bot.reply_to(message, "❌ الرصيد غير كافٍ لإكمال الطلب.")
                    return

                cur = con.execute(
                    "INSERT INTO withdrawal_requests "
                    "(user_id, amount, cash_code, status, created_at) "
                    "VALUES (?, ?, ?, 'pending', ?)",
                    (user_id, wd_amount, value, now)
                )
                request_id = cur.lastrowid
                new_balance = con.execute(
                    "SELECT balance FROM users WHERE user_id=?", (user_id,)
                ).fetchone()["balance"]
        except sqlite3.Error:
            bot.reply_to(
                message,
                "❌ تعذر حفظ الطلب بسبب خطأ في قاعدة البيانات. "
                "تحقق من حالة الرصيد قبل إعادة المحاولة."
            )
            return

        withdrawal_waiting.pop(user_id, None)
        masked = value[:2] + "****" if len(value) > 2 else "****"
        bot.reply_to(
            message,
            "╔══════════════════════╗\n\n"
            "✅ <b>تم إنشاء طلب السحب بنجاح</b>\n\n"
            f"• الأيدي: <code>{user_id}</code>\n"
            f"• معرّف الاستلام: <code>{masked}</code>\n"
            f"• المبلغ المطلوب: <b>{wd_amount:,} ل.س</b>\n"
            f"• رقم الطلب: <b>#{request_id}</b>\n"
            f"• رصيدك الجديد: <b>{new_balance:,} ل.س</b>\n\n"
            "⏳ طلبك قيد المعالجة.\n\n"
            "╚══════════════════════╝"
        )
        withdrawal_notice = (
            "🔔 <b>طلب سحب جديد — Abo Ali RF</b>\n"
            f"رقم الطلب: <b>#{request_id}</b>\n"
            f"المستخدم: <code>{user_id}</code>\n"
            f"المبلغ: <b>{wd_amount:,} ل.س</b>\n"
            "الحالة: قيد المعالجة\n\n"
            "يمكن للمسؤول فتح لوحة الإدارة داخل البوت لمعالجة الطلب."
        )
        if ADMIN_ID:
            try:
                bot.send_message(ADMIN_ID, withdrawal_notice)
            except Exception as exc:
                print(f"Admin withdrawal notification failed: {exc}")


@bot.message_handler(func=lambda m: m.text == "🏆 المتصدرون")
def leaderboard(message):
    with connect() as con:
        rows = con.execute(
            "SELECT inviter_id AS user_id, COUNT(*) AS total FROM referrals "
            "WHERE rewarded=1 AND penalized=0 GROUP BY inviter_id "
            "ORDER BY total DESC, inviter_id ASC LIMIT 10"
        ).fetchall()

    if not rows:
        bot.reply_to(message, "لا يوجد متصدرون حتى الآن.")
        return

    text = "🏆 <b>أفضل 10 مشاركين</b>\n\n"
    for i, row in enumerate(rows, 1):
        text += f"{i}. <code>{row['user_id']}</code> — {row['total']} إحالة\n"

    bot.reply_to(message, text)


@bot.message_handler(func=lambda m: m.text == "📢 الحملات")
def campaigns(message):
    with connect() as con:
        rows = con.execute(
            "SELECT * FROM campaigns WHERE active=1 ORDER BY id DESC"
        ).fetchall()

    if not rows:
        bot.reply_to(message, "📭 لا توجد حملات متاحة حاليًا.")
        return

    for row in rows:
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("🔗 فتح الحملة", url=row["url"]))
        kb.row(InlineKeyboardButton(
            "✅ تحقق من الاشتراك",
            callback_data=f"check:{row['id']}"
        ))
        bot.send_message(
            message.chat.id,
            f"📢 <b>{html.escape(row['title'])}</b>\n"
            "اشترك في القناة ثم اضغط تحقق.",
            reply_markup=kb
        )


@bot.callback_query_handler(func=lambda c: c.data == "verify_all")
def verify_all_subscriptions(call):
    if call.from_user.id != ADMIN_ID and next_step(call.from_user.id) != "subs":
        bot.answer_callback_query(call.id)
        show_join_gate(call.message.chat.id, call.from_user.id, edit_message=call.message)
        return
    with connect() as con:
        rows = con.execute(
            "SELECT chat_id, title FROM campaigns "
            "WHERE active=1 ORDER BY id"
        ).fetchall()

    results = check_many_joined([r["chat_id"] for r in rows], call.from_user.id)
    missing = [r["title"] for r in rows if results.get(r["chat_id"]) is not True]

    if missing:
        log_step(call.from_user.id, "subs_missing", "لم يشترك بعد في: " + "، ".join(missing))
        bot.answer_callback_query(
            call.id, ("لم يكتمل الاشتراك في: " + "، ".join(missing))[:190], show_alert=True
        )
        show_join_gate(
            call.message.chat.id, call.from_user.id,
            edit_message=call.message
        )
        return

    log_step(call.from_user.id, "step_subs")
    # لا تُصرف المكافأة إلا بعد اكتمال اشتراكات الحملات وتوثيق الهاتف.
    if phone_is_verified(call.from_user.id):
        try:
            complete_referral_reward(
                call.from_user.id, call.from_user.first_name or "مشارك"
            )
        except Exception as exc:
            print(f"Referral reward error: {exc}")

    bot.answer_callback_query(call.id, "تم التحقق بنجاح!")
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        try:
            bot.edit_message_reply_markup(
                call.message.chat.id, call.message.message_id,
                reply_markup=None
            )
        except Exception:
            pass

    if phone_is_verified(call.from_user.id) or (
        ADMIN_ID and call.from_user.id == ADMIN_ID
    ):
        bot.send_message(
            call.message.chat.id,
            "✅ <b>تم التحقق من اشتراكك بنجاح!</b>\n\n"
            "أهلًا بك في Abo Ali RF.",
            reply_markup=main_menu(call.from_user.id)
        )
    else:
        show_phone_gate(call.message.chat.id, call.from_user.id)
@bot.callback_query_handler(func=lambda c: c.data.startswith("check:"))
def check_subscription(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        if not phone_is_verified(call.from_user.id):
            bot.answer_callback_query(
                call.id, "يجب توثيق رقم الهاتف أولًا.", show_alert=True
            )
            return

    try:
        campaign_id = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        bot.answer_callback_query(call.id, "طلب غير صالح.")
        return

    with connect() as con:
        campaign = con.execute(
            "SELECT * FROM campaigns WHERE id=? AND active=1",
            (campaign_id,)
        ).fetchone()

        completed = con.execute(
            "SELECT 1 FROM completions WHERE user_id=? AND campaign_id=?",
            (call.from_user.id, campaign_id)
        ).fetchone()

    if not campaign:
        bot.answer_callback_query(call.id, "الحملة غير متاحة.")
        return

    if completed:
        bot.answer_callback_query(call.id, "سبق أن أكملت هذه الحملة.")
        return

    try:
        member = bot.get_chat_member(
            campaign["chat_id"], call.from_user.id
        )
        if member.status not in ("creator", "administrator", "member") \
                and not (member.status == "restricted" and member.is_member):
            bot.answer_callback_query(
                call.id, "اشترك في القناة أولًا ثم أعد التحقق.",
                show_alert=True
            )
            return
    except Exception:
        bot.answer_callback_query(
            call.id,
            "تعذر التحقق. تأكد أن البوت مشرف في القناة وأن معرفها صحيح.",
            show_alert=True
        )
        return

    with connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO completions VALUES(?,?)",
            (call.from_user.id, campaign_id)
        )

    bot.answer_callback_query(call.id, "تم التحقق بنجاح! 🎉")
    bot.send_message(call.message.chat.id, "✅ تم التحقق من اشتراكك في الحملة.")


@bot.message_handler(func=lambda m: m.text == "🔐 لوحة المسؤول")
def admin_panel(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.reply_to(message, "غير مصرح لك باستخدام هذه اللوحة.")
        return

    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("➕ إضافة حملة", "🗑 إزالة قناة")
    kb.row("📋 عرض الحملات")
    kb.row("💸 طلبات السحب", "↩️ الرد والنشر")
    kb.row("📊 سجل الإحالات", "📜 سجل المحالين")
    kb.row("🔎 تتبع محال", "📥 تصدير السجل")
    kb.row("🚫 حظر مستخدم", "📋 المحظورون")
    kb.row("🔔 البث المباشر", "💾 نسخة احتياطية")
    kb.row("📣 تحديث القائمة للجميع")
    kb.row("🎁 إنشاء كود هدية", "🎟 أكواد الهدايا")
    kb.row("🖼 صورة الواجهة", "🗑 حذف صورة الواجهة")
    kb.row("⚙️ قيمة الإحالة", "⚙️ حد السحب")
    kb.row("⚙️ الطلبات اليومية")
    kb.row("⚙️ الهدية اليومية", "⚙️ الهدية الأسبوعية")
    kb.row("🧹 تصفير الرصيد للجميع")
    kb.row("▶️ تشغيل البوت من الصيانة", "⏸ إيقاف البوت للصيانة")
    kb.row("📨 إعداد قناة الدعم")
    kb.row("🔙 القائمة الرئيسية")
    state = "🛠 الصيانة مفعّلة" if maintenance_is_on() else "✅ البوت يعمل"
    support_chat = get_setting("support_chat_id", "غير مضبوطة")
    bot.send_message(
        message.chat.id,
        "🔐 <b>لوحة إدارة Abo Ali RF</b>\n"
        f"الحالة: {state}\n"
        f"قناة الدعم: <code>{html.escape(str(support_chat))}</code>\n"
        f"قناة طلبات السحب: {WITHDRAWAL_CHANNEL}\n"
        f"💰 قيمة الإحالة: <b>{referral_reward():,} ل.س</b>\n"
        f"🎯 حد السحب: <b>{withdraw_amount():,} ل.س</b>\n"
        f"📅 طلبات السحب اليومية: <b>{daily_withdraw_limit()}</b>\n"
        f"🎁 الهدية اليومية: <b>{daily_gift_amount():,} ل.س</b>\n"
        f"🎁 الهدية الأسبوعية: <b>{weekly_gift_amount():,} ل.س</b>",
        reply_markup=kb
    )


admin_waiting = set()


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "▶️ تشغيل البوت من الصيانة")
def admin_maintenance_on(message):
    if message.from_user.id != ADMIN_ID:
        return
    set_setting("maintenance", "0")
    bot.send_message(message.chat.id, "✅ تم تشغيل Abo Ali RF وإلغاء وضع الصيانة.", reply_markup=main_menu(ADMIN_ID))

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "⏸ إيقاف البوت للصيانة")
def admin_maintenance_off(message):
    if message.from_user.id != ADMIN_ID:
        return
    set_setting("maintenance", "1")
    bot.send_message(message.chat.id, "🛠 تم إيقاف خدمات المستخدمين ووضع Abo Ali RF في الصيانة. تبقى لوحة الإدارة متاحة لك.", reply_markup=main_menu(ADMIN_ID))

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "📨 إعداد قناة الدعم")
def admin_support_channel_setup(message):
    if message.from_user.id != ADMIN_ID:
        return
    support_channel_waiting.add(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "📨 لإضافة قناة الدعم: أضف البوت إلى القناة واجعله مشرفًا مع صلاحية إرسال الرسائل، ثم أعد توجيه أي منشور من القناة إلى هنا.\n\n"
        "يمكنك بدلًا من ذلك إرسال @username أو معرّف القناة الرقمي الذي يبدأ غالبًا بـ -100.\n"
        "ملاحظة: رابط الدعوة الخاص وحده لا يكفي لتحديد معرّف القناة. أرسل /cancel للإلغاء."
    )

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id in support_channel_waiting and not (m.text or "").startswith("/") and (not m.text or bool(getattr(m, "forward_origin", None)) or bool(getattr(m, "forward_from_chat", None)) or m.text.strip().startswith("@") or m.text.strip().lstrip("-").isdigit()), content_types=["text", "audio", "document", "photo", "video", "voice", "video_note", "animation", "sticker"])
def admin_support_channel_save(message):
    if message.from_user.id != ADMIN_ID:
        return
    candidate = None
    forwarded_chat = getattr(message, "forward_from_chat", None)
    if forwarded_chat:
        candidate = forwarded_chat.id
    else:
        forward_origin = getattr(message, "forward_origin", None)
        origin_chat = getattr(forward_origin, "chat", None) if forward_origin else None
        if origin_chat:
            candidate = origin_chat.id
    if candidate is None and message.text:
        value = message.text.strip()
        if value.startswith("@") or value.lstrip("-").isdigit():
            candidate = value
    if candidate is None:
        bot.reply_to(message, "❌ أعد توجيه منشور من قناة الدعم أو أرسل @username / معرّف القناة.")
        return
    try:
        chat = bot.get_chat(candidate)
        me = bot.get_me().id
        member = bot.get_chat_member(chat.id, me)
        if member.status not in ("administrator", "creator"):
            bot.reply_to(message, "❌ يجب أن يكون البوت مشرفًا في قناة الدعم قبل حفظها.")
            return
        set_setting("support_chat_id", chat.id)
        support_channel_waiting.discard(message.from_user.id)
        bot.reply_to(message, f"✅ تم ربط قناة الدعم: <b>{html.escape(getattr(chat, 'title', None) or str(chat.id))}</b>\nالمعرّف: <code>{chat.id}</code>")
    except Exception as exc:
        bot.reply_to(message, "❌ تعذّر الوصول إلى القناة. تأكد من إضافة البوت مشرفًا وإرسال المعرّف الصحيح.\n" + html.escape(str(exc)))

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in support_reply_waiting and not (m.text or "").startswith("/"), content_types=["text", "audio", "document", "photo", "video", "voice", "video_note", "animation", "sticker"])
def admin_send_support_reply(message):
    target_id = support_reply_waiting.pop(message.from_user.id, None)
    if not target_id:
        return
    try:
        bot.copy_message(target_id, message.chat.id, message.message_id)
        with connect() as con:
            con.execute("UPDATE support_messages SET replied=1 WHERE user_id=?", (target_id,))
        bot.send_message(message.chat.id, f"✅ تم إرسال ردك إلى المستخدم <code>{target_id}</code>.")
    except Exception as exc:
        bot.send_message(message.chat.id, "❌ تعذّر إرسال الرد: " + html.escape(str(exc)))

@bot.callback_query_handler(func=lambda c: c.data.startswith("support_reply:"))
def support_reply_button(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح لك.", show_alert=True)
        return
    try:
        target_id = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        bot.answer_callback_query(call.id, "معرّف المستخدم غير صالح.", show_alert=True)
        return
    support_reply_waiting[call.from_user.id] = target_id
    bot.answer_callback_query(call.id, "أرسل ردك الآن.")
    bot.send_message(call.from_user.id, f"✍️ أرسل الآن رسالتك للرد على المستخدم <code>{target_id}</code>. يمكنك إرسال نص أو صورة أو ملف.")

SUPPORT_MENU_LABELS = {
    "🚀 ابدأ", "👤 حسابي", "🔗 رابط الإحالة", "🏆 المتصدرون", "💰 رصيدي",
    "💸 سحب رصيدي", "📢 الحملات", "📱 توثيق رقم الهاتف", "❌ إلغاء",
    "📩 الدعم الفني", "🎁 كود هدية",
}


def is_support_text_ok(m):
    """True إذا كانت الرسالة ليست أمرًا ولا زر قائمة."""
    if m.text and (m.text.startswith("/") or m.text.strip() in SUPPORT_MENU_LABELS):
        return False
    return True


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "📩 الدعم الفني")
def user_support_start(message):
    support_user_waiting.add(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "📩 اكتب رسالتك الآن أو أرسل صورة/ملف، وسيتم إيصالها إلى فريق الدعم.\n"
        "للإلغاء أرسل /cancel."
    )

# رسائل المستخدمين تصل إلى المدير في الخاص فقط، ولا تُرسل إلى القناة.
@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id != ADMIN_ID and m.from_user.id in support_user_waiting and is_support_text_ok(m), content_types=["text", "audio", "document", "photo", "video", "voice", "video_note", "animation", "sticker"])
def forward_user_support_message(message):
    user = message.from_user
    if user.id in phone_waiting or user.id in withdrawal_waiting:
        return
    if not ADMIN_ID:
        support_user_waiting.discard(user.id)
        bot.send_message(message.chat.id, "⚠️ خدمة الدعم لم تُجهّز بعد. يرجى المحاولة لاحقًا.")
        return
    full_name = (user.first_name or "مستخدم") + (" " + user.last_name if user.last_name else "")
    username = "@" + user.username if user.username else "غير متوفر"
    header = (
        "📩 <b>رسالة دعم جديدة — Abo Ali RF</b>\n"
        f"👤 الاسم: {html.escape(full_name)}\n"
        f"🆔 الأيدي: <code>{user.id}</code>\n"
        f"🔗 المستخدم: {html.escape(username)}"
    )
    try:
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("↩️ رد على المستخدم", callback_data=f"support_reply:{user.id}"))
        bot.send_message(ADMIN_ID, header)
        bot.copy_message(ADMIN_ID, message.chat.id, message.message_id, reply_markup=kb)
        with connect() as con:
            con.execute(
                "INSERT INTO support_messages(user_id, name, username, created_at) VALUES(?,?,?,?)",
                (user.id, full_name[:60], username, time.time())
            )
        support_user_waiting.discard(user.id)
        bot.send_message(message.chat.id, "✅ وصلت رسالتك إلى فريق الدعم. سنرد عليك عند المتابعة.")
    except Exception as exc:
        print(f"Support forwarding failed for {user.id}: {exc}")
        bot.send_message(message.chat.id, "❌ تعذّر إرسال رسالتك للدعم حاليًا. حاول لاحقًا.")

@bot.message_handler(func=lambda m: m.text == "➕ إضافة حملة")
def add_campaign_start(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return

    admin_waiting.add(message.from_user.id)
    bot.reply_to(
        message,
        "أرسل رابط القناة التي تريد إضافتها فقط، مثل:\n"
        "https://t.me/ExampleChannel\n\n"
        "⚠️ يجب أن يكون البوت مشرفاً في القناة قبل الإضافة.\n"
        "للإلغاء أرسل /cancel"
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "📱 توثيق رقم الهاتف")
def request_phone_verification(message):
    user_id = message.from_user.id
    with connect() as con:
        row = con.execute(
            "SELECT phone_verified FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    if not row:
        register_user(user_id)
    elif row["phone_verified"]:
        bot.send_message(
            message.chat.id,
            "✅ رقم هاتفك موثّق بالفعل.",
            reply_markup=main_menu(user_id)
        )
        return

    phone_waiting.add(user_id)
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.row(KeyboardButton("📲 مشاركة رقم هاتفي", request_contact=True))
    kb.row(KeyboardButton("❌ إلغاء"))
    bot.send_message(
        message.chat.id,
        "📱 لتوثيق حسابك، اضغط «مشاركة رقم هاتفي» من الزر أدناه.\n"
        "سيقبل البوت الرقم المرتبط بحساب Telegram الحالي فقط.\n\n"
        "أرسل /cancel أو اضغط «❌ إلغاء» للعودة.",
        reply_markup=kb
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id in phone_waiting and m.text == "❌ إلغاء")
def cancel_phone_verification(message):
    user_id = message.from_user.id
    phone_waiting.discard(user_id)
    bot.send_message(
        message.chat.id,
        "تم إلغاء توثيق رقم الهاتف."
    )
    show_join_gate(message.chat.id, user_id)


@bot.message_handler(content_types=["contact"], func=lambda m: m.chat.type == "private" and (m.from_user.id in phone_waiting or next_step(m.from_user.id) == "phone"))
def save_verified_phone(message):
    user_id = message.from_user.id
    contact = message.contact

    # التوثيق لمرة واحدة فقط: من وُثّق رقمه لا يُطلب منه ولا يُقبل منه رقم آخر أبداً.
    if phone_is_verified(user_id):
        phone_waiting.discard(user_id)
        bot.send_message(
            message.chat.id,
            "✅ رقم هاتفك موثّق ومحفوظ مسبقًا، لا حاجة لمشاركته مرة أخرى.",
            reply_markup=ReplyKeyboardRemove()
        )
        show_join_gate(message.chat.id, user_id)
        return
    if not contact or contact.user_id != user_id:
        bot.reply_to(
            message,
            "❌ يجب مشاركة رقم هاتفك من زر Telegram، وليس إرسال جهة اتصال لشخص آخر."
        )
        return

    phone = normalize_phone(contact.phone_number)
    if not phone:
        bot.reply_to(message, "تعذّر قراءة رقم الهاتف. حاول مرة أخرى.")
        return

    # الفحص والحجز في معاملة واحدة حتى لا يتجاوزه حسابان في اللحظة نفسها.
    blocked_owner = None
    register_user(user_id)  # يضمن وجود صف المستخدم قبل الحفظ
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        owner = con.execute(
            "SELECT user_id FROM used_phones WHERE phone=?", (phone,)
        ).fetchone()
        if owner and owner["user_id"] != user_id:
            blocked_owner = owner["user_id"]
        else:
            con.execute(
                "INSERT OR IGNORE INTO used_phones(phone, user_id, created_at) VALUES(?,?,?)",
                (phone, user_id, time.time())
            )
            con.execute(
                "UPDATE users SET phone_number=?, phone_verified=1, phone_verified_at=? "
                "WHERE user_id=? AND COALESCE(phone_verified,0)=0",
                (phone, time.time(), user_id)
            )

    if blocked_owner is not None:
        phone_waiting.discard(user_id)
        print(f"Phone reuse blocked: {phone} (owner {blocked_owner}, new {user_id})")
        with connect() as con:
            ref = con.execute(
                "SELECT inviter_id FROM referrals WHERE invited_id=?", (user_id,)
            ).fetchone()
            if ref:
                log_ref_event(con, ref["inviter_id"], user_id, "rej_dupphone",
                              detail=f"الرقم {mask_phone(phone)} مسجّل لدى الحساب {blocked_owner}")
        bot.send_message(
            message.chat.id,
            "❌ هذا الرقم مسجَّل مسبقًا في Abo Ali RF ولا يمكن استخدامه في حساب آخر.",
            reply_markup=main_menu(user_id)
        )
        return

    phone_waiting.discard(user_id)
    log_step(user_id, "step_phone", f"وثّق الرقم {mask_phone(phone)}")
    bot.send_message(
        message.chat.id,
        "✅ تم إثبات رقم الهاتف بنجاح! الانتقال للاختبار التالي...",
        reply_markup=ReplyKeyboardRemove()
    )

    # إذا اكتملت اشتراكات الحملات قبل توثيق الهاتف، تُصرف الإحالة الآن.
    if campaigns_are_joined(user_id):
        try:
            complete_referral_reward(user_id, message.from_user.first_name or "مشارك")
        except Exception as exc:
            print(f"Referral reward after phone verification error: {exc}")

    show_join_gate(message.chat.id, user_id)
@bot.message_handler(commands=["cancel"])
def cancel(message):
    user_id = message.from_user.id
    admin_waiting.discard(user_id)
    admin_setting_waiting.pop(user_id, None)
    withdrawal_waiting.pop(user_id, None)
    phone_waiting.discard(user_id)
    support_channel_waiting.discard(user_id)
    support_reply_waiting.pop(user_id, None)
    support_user_waiting.discard(user_id)
    gift_admin_waiting.pop(user_id, None)
    gift_user_waiting.discard(user_id)
    front_photo_waiting.discard(user_id)
    reply_id_waiting.discard(user_id)
    channel_post_waiting.discard(user_id)
    channel_post_pending.pop(user_id, None)
    ban_waiting.discard(user_id)
    trace_waiting.discard(user_id)

    bot.reply_to(message, "تم إلغاء العملية الحالية.")

    if ADMIN_ID and user_id == ADMIN_ID:
        bot.send_message(
            message.chat.id,
            "لوحة Abo Ali RF الرئيسية.",
            reply_markup=main_menu(user_id)
        )
    else:
        show_join_gate(message.chat.id, user_id)


def _parse_channel_link(text):
    """يستخرج اسم القناة العامة من رابط أو @معرف. يعيد None للروابط الخاصة أو غير الصالحة."""
    t = (text or "").strip()
    t = re.sub(r"^(https?://)?(www\.)?(t|telegram)\.me/", "", t, flags=re.I)
    t = t.lstrip("@").split("?")[0].split("/")[0].strip()
    if t.lower() == "joinchat" or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", t):
        return None
    return t


@bot.message_handler(func=lambda m: m.from_user.id in admin_waiting)
def add_campaign_save(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return

    raw = (message.text or "").strip()
    name = _parse_channel_link(raw)
    if not name:
        bot.reply_to(
            message,
            "❌ رابط غير صالح. أرسل رابط قناة عامة مثل https://t.me/ExampleChannel\n"
            "(روابط الدعوة الخاصة مثل t.me/+xxxx غير مدعومة). أرسل /cancel للإلغاء."
        )
        return

    chat_id = "@" + name
    url = f"https://t.me/{name}"

    try:
        chat = bot.get_chat(chat_id)
    except Exception:
        bot.reply_to(message, "❌ ما لقيت هذه القناة. تأكد من الرابط وأنها قناة عامة، ثم أعد الإرسال.")
        return

    try:
        me_member = bot.get_chat_member(chat.id, bot.get_me().id)
        bot_is_admin = me_member.status in ("administrator", "creator")
    except Exception:
        bot_is_admin = False
    if not bot_is_admin:
        bot.reply_to(
            message,
            "❌ البوت ليس مشرفاً في هذه القناة. أضفه مشرفاً ثم أعد إرسال الرابط."
        )
        return

    title = (chat.title or name).strip()[:100]

    with connect() as con:
        existing = con.execute(
            "SELECT id, active FROM campaigns WHERE LOWER(chat_id)=LOWER(?)", (chat_id,)
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE campaigns SET title=?, url=?, active=1 WHERE id=?",
                (title, url, existing["id"])
            )
            note = "✅ القناة موجودة مسبقاً، فعّلتها وحدّثت بياناتها."
        else:
            con.execute(
                "INSERT INTO campaigns(chat_id,title,url,reward) VALUES(?,?,?,?)",
                (chat_id, title, url, 0)
            )
            note = "✅ تمت إضافة الحملة."

    admin_waiting.discard(message.from_user.id)
    bot.reply_to(message, f"{note}\n📢 {html.escape(title)}\n🔗 {url}")


@bot.message_handler(func=lambda m: m.text == "📋 عرض الحملات")
def list_campaigns(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return

    with connect() as con:
        rows = con.execute(
            "SELECT id,title,active,reward FROM campaigns ORDER BY id DESC"
        ).fetchall()

    if not rows:
        bot.reply_to(message, "لا توجد حملات حتى الآن.")
        return

    text = "📋 <b>الحملات</b>\n\n"
    for row in rows:
        status = "نشطة" if row["active"] else "متوقفة"
        text += f"#{row['id']} — {html.escape(row['title'])} — {status}\n"
    bot.reply_to(message, text)


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🗑 إزالة قناة")
def remove_campaign_start(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return

    # قناة المبرمج إجبارية ولا يمكن إزالتها (تُعاد تلقائيًا عند التشغيل).
    with connect() as con:
        rows = con.execute(
            "SELECT id, title FROM campaigns WHERE chat_id<>? ORDER BY id DESC",
            (PROGRAMMER_CHANNEL,)
        ).fetchall()

    if not rows:
        bot.send_message(message.chat.id, "لا توجد قنوات يمكن إزالتها.")
        return

    kb = InlineKeyboardMarkup()
    for row in rows:
        kb.row(InlineKeyboardButton(
            f"🗑 {row['title']}"[:60],
            callback_data=f"campdel:ask:{row['id']}"
        ))
    bot.send_message(
        message.chat.id,
        "🗑 <b>إزالة قناة</b>\nاختر القناة التي تريد إزالتها من الاشتراك الإجباري:",
        reply_markup=kb
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("campdel:"))
def remove_campaign_callback(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح لك.", show_alert=True)
        return

    parts = call.data.split(":")
    if len(parts) != 3 or parts[1] not in ("ask", "yes", "no"):
        bot.answer_callback_query(call.id, "طلب غير صالح.", show_alert=True)
        return

    action = parts[1]
    try:
        campaign_id = int(parts[2])
    except ValueError:
        bot.answer_callback_query(call.id, "طلب غير صالح.", show_alert=True)
        return

    chat_id = call.message.chat.id
    message_id = call.message.message_id

    if action == "no":
        bot.answer_callback_query(call.id, "تم الإلغاء.")
        try:
            bot.edit_message_text("❌ أُلغيت عملية الإزالة.", chat_id, message_id)
        except Exception:
            pass
        return

    with connect() as con:
        row = con.execute(
            "SELECT id, chat_id, title FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()

    if not row:
        bot.answer_callback_query(call.id, "القناة غير موجودة (ربما أُزيلت).", show_alert=True)
        return

    if row["chat_id"] == PROGRAMMER_CHANNEL:
        bot.answer_callback_query(call.id, "لا يمكن إزالة قناة المبرمج.", show_alert=True)
        return

    title = html.escape(row["title"])

    if action == "ask":
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ نعم، أزِل", callback_data=f"campdel:yes:{campaign_id}"),
            InlineKeyboardButton("❌ إلغاء", callback_data=f"campdel:no:{campaign_id}")
        )
        bot.answer_callback_query(call.id)
        bot.send_message(
            chat_id,
            f"⚠️ هل تريد إزالة القناة <b>{title}</b> من الاشتراك الإجباري؟",
            reply_markup=kb
        )
        return

    # action == "yes"
    with connect() as con:
        con.execute("DELETE FROM completions WHERE campaign_id=?", (campaign_id,))
        con.execute("DELETE FROM campaigns WHERE id=?", (campaign_id,))

    bot.answer_callback_query(call.id, "تمت الإزالة ✅")
    try:
        bot.edit_message_text(
            f"✅ تمت إزالة القناة <b>{title}</b> من الاشتراك الإجباري.",
            chat_id, message_id
        )
    except Exception:
        bot.send_message(chat_id, f"✅ تمت إزالة القناة <b>{title}</b>.")


@bot.message_handler(func=lambda m: m.text == "🔙 القائمة الرئيسية")
def back_menu(message):
    bot.send_message(
        message.chat.id,
        "القائمة الرئيسية:",
        reply_markup=main_menu(message.from_user.id)
    )

ADMIN_SETTING_LABELS = {
    "⚙️ قيمة الإحالة": ("referral_reward", "قيمة الإحالة (ل.س)", 0, 1000000),
    "⚙️ حد السحب": ("withdraw_amount", "حد السحب (ل.س)", 1, 100000000),
    "⚙️ الطلبات اليومية": (
        "daily_withdraw_limit",
        "عدد طلبات السحب اليومية لكل مستخدم", 1, 100,
    ),
    "⚙️ الهدية اليومية": (
        "daily_gift_amount", "قيمة الهدية اليومية (ل.س) — اكتب 0 للتعطيل", 0, 10000000,
    ),
    "⚙️ الهدية الأسبوعية": (
        "weekly_gift_amount", "قيمة الهدية الأسبوعية (ل.س) — اكتب 0 للتعطيل", 0, 10000000,
    ),
}


def _current_setting_value(key):
    return {
        "referral_reward": referral_reward,
        "withdraw_amount": withdraw_amount,
        "daily_withdraw_limit": daily_withdraw_limit,
        "daily_gift_amount": daily_gift_amount,
        "weekly_gift_amount": weekly_gift_amount,
    }[key]()


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text in ADMIN_SETTING_LABELS)
def admin_setting_start(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    key, title, low, high = ADMIN_SETTING_LABELS[message.text]
    admin_setting_waiting[message.from_user.id] = key
    bot.send_message(
        message.chat.id,
        f"⚙️ <b>{title}</b>\n"
        f"القيمة الحالية: <b>{_current_setting_value(key):,}</b>\n\n"
        f"أرسل القيمة الجديدة بالأرقام (من {low:,} إلى {high:,}).\n"
        "أرسل /cancel للإلغاء."
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in admin_setting_waiting and bool(m.text) and not m.text.startswith("/"))
def admin_setting_save(message):
    key = admin_setting_waiting.get(message.from_user.id)
    spec = next((v for v in ADMIN_SETTING_LABELS.values() if v[0] == key), None)
    if not spec:
        admin_setting_waiting.pop(message.from_user.id, None)
        return
    _, title, low, high = spec
    digits = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    raw = message.text.strip().translate(digits).replace(",", "").replace("٬", "")
    try:
        value = int(raw)
        if value < low or value > high:
            raise ValueError
    except ValueError:
        bot.reply_to(
            message,
            f"❌ أدخل رقمًا صحيحًا بين {low:,} و{high:,}، أو أرسل /cancel."
        )
        return

    set_setting(key, value)
    admin_setting_waiting.pop(message.from_user.id, None)
    bot.reply_to(
        message,
        f"✅ تم تحديث {title} إلى <b>{value:,}</b>.\n"
        "ينطبق التغيير فورًا على الطلبات والإحالات الجديدة."
    )




# ================= إدارة طلبات السحب للمسؤول =================

@bot.message_handler(func=lambda m: m.text == "💸 طلبات السحب")
def admin_withdrawals(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID or message.chat.type != "private":
        bot.reply_to(message, "غير مصرح لك بعرض طلبات السحب.")
        return

    with connect() as con:
        rows = con.execute(
            """SELECT id, user_id, amount, created_at
               FROM withdrawal_requests
               WHERE status = 'pending'
               ORDER BY id ASC LIMIT 30"""
        ).fetchall()

    if not rows:
        bot.send_message(message.chat.id, "✅ لا توجد طلبات سحب معلّقة.")
        return

    bot.send_message(
        message.chat.id,
        f"💸 <b>طلبات السحب المعلّقة: {len(rows)}</b>\n"
        "اختر الطلب لعرض بياناته أو لمعالجة الدفع."
    )

    for row in rows:
        request_id = row["id"]
        user_id = row["user_id"]
        amount = row["amount"]

        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton(
                "🔎 عرض البيانات",
                callback_data=f"wd:view:{request_id}"
            )
        )
        kb.row(
            InlineKeyboardButton(
                "✅ تم الدفع",
                callback_data=f"wd:done:{request_id}"
            ),
            InlineKeyboardButton(
                "❌ رفض وإرجاع الرصيد",
                callback_data=f"wd:reject:{request_id}"
            )
        )

        bot.send_message(
            message.chat.id,
            f"📄 طلب رقم: <b>#{request_id}</b>\n"
            f"👤 معرّف المستخدم: <code>{user_id}</code>\n"
            f"💰 المبلغ: <b>{amount:,} ل.س</b>",
            reply_markup=kb
        )


@bot.callback_query_handler(func=lambda c: c.data.startswith("wd:"))
def admin_withdrawal_action(call):
    if (
        call.from_user.id != ADMIN_ID
        or not ADMIN_ID
        or not call.message
        or call.message.chat.type != "private"
    ):
        bot.answer_callback_query(
            call.id, "غير مصرح لك.", show_alert=True
        )
        return

    parts = call.data.split(":")
    if len(parts) != 3 or parts[1] not in ("view", "done", "reject"):
        bot.answer_callback_query(call.id, "طلب غير صالح.", show_alert=True)
        return

    action = parts[1]
    try:
        request_id = int(parts[2])
    except ValueError:
        bot.answer_callback_query(call.id, "رقم طلب غير صالح.", show_alert=True)
        return

    if action == "view":
        with connect() as con:
            row = con.execute(
                """SELECT id, user_id, amount, cash_code, status, created_at
                   FROM withdrawal_requests WHERE id = ?""",
                (request_id,)
            ).fetchone()

        if not row:
            bot.answer_callback_query(call.id, "الطلب غير موجود.", show_alert=True)
            return

        bot.answer_callback_query(call.id, "تم جلب بيانات الطلب.")
        code = html.escape(str(row["cash_code"]))
        bot.send_message(
            call.message.chat.id,
            f"🔎 <b>تفاصيل طلب السحب #{row['id']}</b>\n"
            f"👤 المستخدم: <code>{row['user_id']}</code>\n"
            f"💰 المبلغ: <b>{row['amount']:,} ل.س</b>\n"
            f"💳 بيانات شام كاش: <code>{code}</code>\n"
            f"📌 الحالة: <b>{html.escape(str(row['status']))}</b>\n\n"
            "تعامل مع هذه البيانات بسرية، ولا تشاركها في مجموعة."
        )
        return

    # المعالجة داخل معاملة واحدة؛ لا يُعاد الرصيد إلا إذا تغيّرت
    # حالة الطلب من pending للمرة الأولى.
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT user_id, amount, status
               FROM withdrawal_requests WHERE id = ?""",
            (request_id,)
        ).fetchone()

        if not row:
            bot.answer_callback_query(call.id, "الطلب غير موجود.", show_alert=True)
            return

        if row["status"] != "pending":
            bot.answer_callback_query(
                call.id, f"تمت معالجة الطلب مسبقًا: {row['status']}",
                show_alert=True
            )
            return

        changed = con.execute(
            """UPDATE withdrawal_requests
               SET status = ?
               WHERE id = ? AND status = 'pending'""",
            ("completed" if action == "done" else "rejected", request_id)
        ).rowcount

        if changed != 1:
            bot.answer_callback_query(
                call.id, "تمت معالجة الطلب من قبل.", show_alert=True
            )
            return

        if action == "reject":
            con.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (row["amount"], row["user_id"])
            )

    if action == "done":
        result_text = f"✅ تم تسجيل دفع الطلب #{request_id}."
        user_text = (
            f"✅ تم تأكيد دفع طلب السحب رقم #{request_id} "
            f"بقيمة {row['amount']:,} ل.س."
        )
    else:
        result_text = (
            f"❌ رُفض الطلب #{request_id} وأُعيد "
            f"{row['amount']:,} ل.س إلى رصيد المستخدم."
        )
        user_text = (
            f"❌ رُفض طلب السحب رقم #{request_id}، "
            f"وأُعيد مبلغ {row['amount']:,} ل.س إلى رصيدك."
        )

    bot.answer_callback_query(call.id, "تمت معالجة الطلب.")
    try:
        bot.send_message(call.message.chat.id, result_text)
    except Exception:
        pass

    try:
        bot.send_message(row["user_id"], user_text)
    except Exception:
        pass

    if action == "done":
        _post_payment_card(request_id, row["user_id"], row["amount"])

BOT_URL = "https://t.me/ABoAli_Rf_Bot"


def _post_payment_card(request_id, user_id, amount):
    """ينشر بطاقة دفع منسّقة في قناة السحب (بصورة الواجهة إن وُجدت)."""
    uid = str(user_id)
    masked_uid = uid[:3] + "•••" + uid[-2:] if len(uid) > 5 else "•••"
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))  # توقيت دمشق
    text = (
        "✅ <b>تم دفع طلب سحب</b>\n"
        "━━━━━━━━━━━━━━━\n"
        f"🧾 رقم الطلب: <b>#{request_id}</b>\n"
        f"👤 المستخدم: <code>{masked_uid}</code>\n"
        f"💰 المبلغ: <b>{amount:,} ل.س</b>\n"
        f"📅 {now.strftime('%Y-%m-%d')}\n"
        f"🕒 {now.strftime('%H:%M')} (توقيت دمشق)\n"
        "━━━━━━━━━━━━━━━\n"
        "🏆 ادعُ أصدقاءك واربح مثلهم!"
    )
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🚀 ابدأ الربح الآن", url=BOT_URL))
    photo = get_setting("front_photo", "")
    try:
        if photo:
            try:
                bot.send_photo(WITHDRAWAL_CHANNEL, photo, caption=text, reply_markup=kb)
                return
            except Exception as exc:
                print(f"Payment card photo failed, falling back to text: {exc}")
        bot.send_message(WITHDRAWAL_CHANNEL, text, reply_markup=kb)
    except Exception as exc:
        print(f"Withdrawal channel post failed: {exc}")


# ================= أكواد الهدايا =================

GIFT_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # بدون أحرف متشابهة (O/0, I/1)


def _parse_int(text):
    digits = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    raw = (text or "").strip().translate(digits).replace(",", "").replace("٬", "")
    return int(raw)


def create_gift_code(amount, max_uses):
    for _ in range(20):
        code = "SAYAD" + "".join(secrets.choice(GIFT_ALPHABET) for _ in range(6))
        try:
            with connect() as con:
                cur = con.execute(
                    "INSERT INTO gift_codes(code, amount, max_uses, created_at) "
                    "VALUES(?,?,?,?)",
                    (code, amount, max_uses, time.time())
                )
                return cur.lastrowid, code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("تعذر توليد كود فريد")


def broadcast_gift_code(code, amount, max_uses, admin_chat_id):
    """يرسل الكود لكل المنضمين للبوت (يعمل في خيط مستقل)."""
    with connect() as con:
        ids = [r["user_id"] for r in con.execute("SELECT user_id FROM users")]

    text = (
        "🎁 <b>كود هدية جديد من Abo Ali RF!</b>\n\n"
        f"🔑 الكود: <code>{code}</code>\n"
        f"💰 القيمة: <b>{amount:,} ل.س</b>\n"
        f"👥 متاح لأول <b>{max_uses:,}</b> مستخدم فقط\n\n"
        "لتفعيله اضغط زر «🎁 كود هدية» في القائمة وأدخل الكود.\n"
        "⚡ أسرع من يدخله يفوز!"
    )
    sent = failed = 0
    for uid in ids:
        try:
            bot.send_message(uid, text)
            sent += 1
        except Exception:
            failed += 1
        time.sleep(0.05)  # لتفادي حدود تيليغرام

    try:
        bot.send_message(
            admin_chat_id,
            f"📣 اكتمل نشر الكود <code>{code}</code>\n"
            f"✅ وصل إلى: <b>{sent}</b>\n"
            f"❌ تعذر الإرسال إلى: <b>{failed}</b>"
        )
    except Exception as exc:
        print(f"Gift broadcast report failed: {exc}")


def redeem_gift_code(user_id, code):
    """يعيد ('ok', amount, new_balance) أو ('invalid', 0, 0) أو ('used', 0, 0)."""
    code = (code or "").strip().upper()
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT id, amount, max_uses, used_count, active "
            "FROM gift_codes WHERE code=?",
            (code,)
        ).fetchone()
        if not row or not row["active"] or row["used_count"] >= row["max_uses"]:
            return "invalid", 0, 0

        already = con.execute(
            "SELECT 1 FROM gift_redemptions WHERE code_id=? AND user_id=?",
            (row["id"], user_id)
        ).fetchone()
        if already:
            return "used", 0, 0

        cur = con.execute(
            "UPDATE gift_codes SET used_count=used_count+1 "
            "WHERE id=? AND active=1 AND used_count<max_uses",
            (row["id"],)
        )
        if cur.rowcount != 1:
            return "invalid", 0, 0

        con.execute(
            "INSERT INTO gift_redemptions(code_id, user_id, redeemed_at) "
            "VALUES(?,?,?)",
            (row["id"], user_id, time.time())
        )
        con.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (row["amount"], user_id)
        )
        new_balance = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (user_id,)
        ).fetchone()["balance"]
    return "ok", row["amount"], new_balance


def gift_is_blocked(user_id):
    entry = gift_fail_log.get(user_id)
    if not entry:
        return 0
    count, first = entry
    if time.time() - first > GIFT_BLOCK_SECONDS:
        gift_fail_log.pop(user_id, None)
        return 0
    if count >= GIFT_MAX_FAILS:
        return int(GIFT_BLOCK_SECONDS - (time.time() - first)) // 60 + 1
    return 0


def gift_register_fail(user_id):
    entry = gift_fail_log.get(user_id)
    if not entry or time.time() - entry[1] > GIFT_BLOCK_SECONDS:
        gift_fail_log[user_id] = [1, time.time()]
    else:
        entry[0] += 1


# ---- جهة المستخدم ----

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🎁 كود هدية")
def gift_button(message):
    if not require_phone(message):
        return
    minutes = gift_is_blocked(message.from_user.id)
    if minutes:
        bot.reply_to(
            message,
            f"⏳ محاولات خاطئة كثيرة. حاول مجددًا بعد {minutes} دقيقة."
        )
        return
    gift_user_waiting.add(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "🎁 <b>كود هدية</b>\n\nأدخل الكود الآن:\nأرسل /cancel للإلغاء."
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id in gift_user_waiting and bool(m.text) and not m.text.startswith("/") and m.text.strip() not in SUPPORT_MENU_LABELS)
def gift_code_input(message):
    user_id = message.from_user.id
    gift_user_waiting.discard(user_id)

    if not onboarding_done(user_id) and user_id != ADMIN_ID:
        show_join_gate(message.chat.id, user_id)
        return

    minutes = gift_is_blocked(user_id)
    if minutes:
        bot.reply_to(
            message,
            f"⏳ محاولات خاطئة كثيرة. حاول مجددًا بعد {minutes} دقيقة."
        )
        return

    try:
        status, amount, new_balance = redeem_gift_code(user_id, message.text)
    except sqlite3.Error as exc:
        print(f"Gift redeem DB error for {user_id}: {exc}")
        bot.reply_to(message, "❌ حدث خطأ مؤقت. حاول مرة أخرى.")
        return

    if status == "ok":
        gift_fail_log.pop(user_id, None)
        bot.reply_to(
            message,
            "🎉 <b>تم تفعيل الكود بنجاح!</b>\n\n"
            f"💰 أُضيف إلى رصيدك: <b>{amount:,} ل.س</b>\n"
            f"💵 رصيدك الحالي: <b>{new_balance:,} ل.س</b>"
        )
    elif status == "used":
        bot.reply_to(message, "⚠️ لقد استخدمت هذا الكود من قبل.")
    else:
        gift_register_fail(user_id)
        bot.reply_to(message, "❌ الكود غير صحيح أو تم استنفاذه.")


# ---- جهة الإدارة ----

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🎁 إنشاء كود هدية")
def admin_gift_start(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    gift_admin_waiting[message.from_user.id] = {"step": "amount"}
    bot.send_message(
        message.chat.id,
        "🎁 <b>إنشاء كود هدية</b>\n\n"
        "1️⃣ أرسل <b>قيمة الهدية</b> بالليرة (رقم فقط).\n"
        "أرسل /cancel للإلغاء."
    )


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in gift_admin_waiting and bool(m.text) and not m.text.startswith("/"))
def admin_gift_steps(message):
    state = gift_admin_waiting.get(message.from_user.id)
    if not state:
        return

    if state["step"] == "amount":
        try:
            amount = _parse_int(message.text)
            if amount < 1 or amount > 100000000:
                raise ValueError
        except ValueError:
            bot.reply_to(message, "❌ أدخل رقمًا صحيحًا (من 1 إلى 100,000,000)، أو /cancel.")
            return
        state["amount"] = amount
        state["step"] = "count"
        bot.reply_to(
            message,
            f"✅ القيمة: <b>{amount:,} ل.س</b>\n\n"
            "2️⃣ أرسل <b>عدد المستفيدين</b> (كم مستخدم يستطيع استخدام الكود)."
        )
        return

    if state["step"] == "count":
        try:
            max_uses = _parse_int(message.text)
            if max_uses < 1 or max_uses > 1000000:
                raise ValueError
        except ValueError:
            bot.reply_to(message, "❌ أدخل رقمًا صحيحًا (من 1 إلى 1,000,000)، أو /cancel.")
            return

        amount = state["amount"]
        gift_admin_waiting.pop(message.from_user.id, None)
        try:
            _, code = create_gift_code(amount, max_uses)
        except Exception as exc:
            bot.reply_to(message, "❌ تعذر إنشاء الكود: " + html.escape(str(exc)))
            return

        bot.reply_to(
            message,
            "✅ <b>تم إنشاء كود الهدية</b>\n\n"
            f"🔑 الكود: <code>{code}</code>\n"
            f"💰 القيمة: <b>{amount:,} ل.س</b>\n"
            f"👥 عدد المستفيدين: <b>{max_uses:,}</b>\n\n"
            "📣 جارٍ نشره لجميع المستخدمين..."
        )
        threading.Thread(
            target=broadcast_gift_code,
            args=(code, amount, max_uses, message.chat.id),
            daemon=True
        ).start()


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🎟 أكواد الهدايا")
def admin_gift_list(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    with connect() as con:
        rows = con.execute(
            "SELECT id, code, amount, max_uses, used_count, active "
            "FROM gift_codes ORDER BY id DESC LIMIT 10"
        ).fetchall()
    if not rows:
        bot.send_message(message.chat.id, "لا توجد أكواد هدايا بعد.")
        return
    for r in rows:
        if not r["active"]:
            status = "⛔ متوقف"
        elif r["used_count"] >= r["max_uses"]:
            status = "🔚 مستنفد"
        else:
            status = "✅ فعّال"
        kb = None
        if r["active"] and r["used_count"] < r["max_uses"]:
            kb = InlineKeyboardMarkup()
            kb.row(InlineKeyboardButton(
                "⛔ إيقاف الكود", callback_data=f"gift:off:{r['id']}"
            ))
        bot.send_message(
            message.chat.id,
            f"🎁 <code>{r['code']}</code>\n"
            f"💰 {r['amount']:,} ل.س\n"
            f"👥 استُخدم {r['used_count']:,} من {r['max_uses']:,}\n"
            f"الحالة: {status}",
            reply_markup=kb
        )


@bot.callback_query_handler(func=lambda c: c.data.startswith("gift:off:"))
def admin_gift_disable(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح لك.", show_alert=True)
        return
    try:
        code_id = int(call.data.split(":")[2])
    except (ValueError, IndexError):
        bot.answer_callback_query(call.id, "طلب غير صالح.", show_alert=True)
        return
    with connect() as con:
        con.execute("UPDATE gift_codes SET active=0 WHERE id=?", (code_id,))
    bot.answer_callback_query(call.id, "تم إيقاف الكود.")
    try:
        bot.edit_message_reply_markup(
            call.message.chat.id, call.message.message_id, reply_markup=None
        )
    except Exception:
        pass


# ================= صورة الواجهة =================

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🖼 صورة الواجهة")
def admin_front_photo_start(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    front_photo_waiting.add(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "🖼 <b>صورة الواجهة</b>\n\n"
        "أرسل الآن الصورة التي تريد ظهورها في رسالة الترحيب لكل المستخدمين.\n"
        "أرسل /cancel للإلغاء."
    )


@bot.message_handler(
    func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in front_photo_waiting,
    content_types=["photo", "document", "text"]
)
def admin_front_photo_receive(message):
    if message.content_type == "text":
        if message.text.startswith("/"):
            return
        bot.reply_to(message, "❌ أرسل صورة (وليس نصًا)، أو /cancel للإلغاء.")
        return
    if message.content_type == "document":
        mime = (message.document.mime_type or "")
        if not mime.startswith("image/"):
            bot.reply_to(message, "❌ الملف ليس صورة. أرسل صورة، أو /cancel.")
            return
        file_id = message.document.file_id
    else:
        file_id = message.photo[-1].file_id

    front_photo_waiting.discard(message.from_user.id)
    try:
        bot.send_photo(message.chat.id, file_id, caption="معاينة صورة الواجهة ✅")
    except Exception as exc:
        bot.reply_to(message, "❌ تعذّر استخدام هذه الصورة: " + html.escape(str(exc)))
        return
    set_setting("front_photo", file_id)
    bot.send_message(message.chat.id, "✅ تم حفظ صورة الواجهة. ستظهر مع رسالة الترحيب.")


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🗑 حذف صورة الواجهة")
def admin_front_photo_delete(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    set_setting("front_photo", "")
    bot.send_message(message.chat.id, "🗑 تم حذف صورة الواجهة.")


# ================= الرد والنشر (المدير) =================

def _reply_menu_kb():
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("👤 رد على مستخدم", callback_data="rp:user"))
    kb.row(InlineKeyboardButton("📢 نشر في القناة", callback_data="rp:chan"))
    return kb


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "↩️ الرد والنشر")
def admin_reply_menu(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    bot.send_message(message.chat.id, "↩️ <b>الرد والنشر</b>\nاختر وجهة رسالتك:", reply_markup=_reply_menu_kb())


@bot.callback_query_handler(func=lambda c: c.data.startswith("rp:"))
def admin_reply_callbacks(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح لك.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id

    if action == "user":
        with connect() as con:
            rows = con.execute(
                "SELECT user_id, name, username, MAX(id) AS last_id FROM support_messages "
                "WHERE replied=0 GROUP BY user_id ORDER BY last_id DESC LIMIT 10"
            ).fetchall()
        kb = InlineKeyboardMarkup()
        for r in rows:
            label = f"{r['name'] or 'مستخدم'} • {r['user_id']}"
            kb.row(InlineKeyboardButton(label[:60], callback_data=f"support_reply:{r['user_id']}"))
        kb.row(InlineKeyboardButton("🔢 إدخال ID يدويًا", callback_data="rp:id"))
        text = ("📥 رسائل بانتظار الرد (اختر مستخدمًا):" if rows
                else "لا توجد رسائل دعم بانتظار الرد.\nيمكنك الرد على مستخدم بإدخال الـ ID.")
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, text, reply_markup=kb)

    elif action == "id":
        reply_id_waiting.add(call.from_user.id)
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, "🔢 أرسل ID المستخدم (رقم فقط). /cancel للإلغاء.")

    elif action == "chan":
        if not get_setting("support_chat_id", ""):
            bot.answer_callback_query(call.id, "اربط القناة أولًا من «📨 إعداد قناة الدعم».", show_alert=True)
            return
        channel_post_waiting.add(call.from_user.id)
        bot.answer_callback_query(call.id)
        bot.send_message(
            chat_id,
            "📢 أرسل الآن الرسالة التي تريد نشرها في القناة (نص أو صورة أو ملف).\n"
            "ستظهر للعامة بعد تأكيدك. /cancel للإلغاء."
        )

    elif action == "post_yes":
        msg_id = channel_post_pending.pop(call.from_user.id, None)
        target = get_setting("support_chat_id", "")
        if not msg_id or not target:
            bot.answer_callback_query(call.id, "لا توجد رسالة معلّقة.", show_alert=True)
            return
        try:
            bot.copy_message(target, chat_id, msg_id)
            bot.answer_callback_query(call.id, "تم النشر ✅")
            bot.edit_message_text("✅ تم نشر الرسالة في القناة.", chat_id, call.message.message_id)
        except Exception as exc:
            bot.answer_callback_query(call.id)
            bot.send_message(chat_id, "❌ تعذّر النشر: " + html.escape(str(exc)))

    elif action == "post_no":
        channel_post_pending.pop(call.from_user.id, None)
        bot.answer_callback_query(call.id, "أُلغي النشر.")
        try:
            bot.edit_message_text("❌ أُلغي النشر.", chat_id, call.message.message_id)
        except Exception:
            pass


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in reply_id_waiting and bool(m.text) and not m.text.startswith("/"))
def admin_reply_id_input(message):
    try:
        target = _parse_int(message.text)
        if target <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "❌ أرسل ID صحيحًا (أرقام فقط)، أو /cancel.")
        return
    reply_id_waiting.discard(message.from_user.id)
    support_reply_waiting[message.from_user.id] = target
    bot.send_message(message.chat.id, f"✍️ أرسل الآن ردك للمستخدم <code>{target}</code> (نص أو صورة أو ملف).")


@bot.message_handler(
    func=lambda m: m.chat.type == "private" and m.from_user.id == ADMIN_ID and m.from_user.id in channel_post_waiting and not (m.text or "").startswith("/"),
    content_types=["text", "audio", "document", "photo", "video", "voice", "video_note", "animation", "sticker"]
)
def admin_channel_post_input(message):
    channel_post_waiting.discard(message.from_user.id)
    channel_post_pending[message.from_user.id] = message.message_id
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("✅ نشر الآن", callback_data="rp:post_yes"),
        InlineKeyboardButton("❌ إلغاء", callback_data="rp:post_no"),
    )
    bot.reply_to(message, "هل تريد نشر هذه الرسالة في القناة للعامة؟", reply_markup=kb)


# ================= سجل الإحالات الساعي والتنبيه عن الشبهات =================

REPORT_INTERVAL = 3600           # كل ساعة
REPORT_SEND_EMPTY = False        # لا يُرسل تقرير إذا لم يحدث شيء
# لا يوجد حد لعدد الإحالات؛ الشبهة تعتمد على طبيعة الإحالة فقط.
DAMASCUS_TZ = datetime.timezone(datetime.timedelta(hours=3))

KIND_LABELS = {
    "joined": "👥 دعوات جديدة",
    "rewarded": "✅ مكتملة (صُرفت)",
    "rej_foreign": "🌍 رقم غير سوري",
    "rej_dupphone": "📵 رقم مكرر",
    "rej_member": "🚫 عضو سابق بالقناة",
    "penalized": "↩️ خُصمت (غادر قناة)",
}


def _fmt_time(ts):
    return datetime.datetime.fromtimestamp(ts, DAMASCUS_TZ).strftime("%H:%M")


def collect_referral_stats(since, until):
    with connect() as con:
        rows = con.execute(
            "SELECT inviter_id, invited_id, kind, ts FROM referral_events "
            "WHERE ts>=? AND ts<? ORDER BY ts",
            (since, until)
        ).fetchall()
    stats = {}
    for r in rows:
        st = stats.setdefault(r["inviter_id"], {
            "joined": 0, "rewarded": 0, "rej_foreign": 0,
            "rej_dupphone": 0, "rej_member": 0, "penalized": 0, "join_times": []
        })
        if r["kind"] in st:
            st[r["kind"]] += 1
        if r["kind"] == "joined":
            st["join_times"].append(r["ts"])
    return stats


def find_suspects(stats, hours=1):
    """الشبهة تعتمد على طبيعة الإحالات وليس على عددها."""
    suspects = {}
    for uid, st in stats.items():
        reasons = []
        if st["rej_dupphone"] >= 1:
            reasons.append(
                f"محاولة استخدام رقم مسجّل في حساب آخر ({st['rej_dupphone']})"
            )
        rejected = st["rej_foreign"] + st["rej_dupphone"]
        if rejected > 0 and rejected > st["rewarded"]:
            reasons.append(
                f"المرفوض أكثر من الصحيح: أجنبي {st['rej_foreign']} / مكرر {st['rej_dupphone']} / مكتملة {st['rewarded']}"
            )
        if reasons:
            suspects[uid] = reasons
    return suspects


def _user_link(uid):
    return f'<a href="tg://user?id={uid}">{uid}</a>'


def build_referral_report(since, until, title):
    stats = collect_referral_stats(since, until)
    if not stats:
        return None, {}
    suspects = find_suspects(stats, hours=max(1, round((until - since) / 3600)))
    total = {k: sum(s[k] for s in stats.values()) for k in KIND_LABELS}
    lines = [
        f"📊 <b>{title}</b>",
        f"🕒 {_fmt_time(since)} → {_fmt_time(until)}",
        "",
    ]
    for kind, label in KIND_LABELS.items():
        lines.append(f"{label}: <b>{total[kind]}</b>")
    lines.append(f"\n👤 عدد أصحاب الروابط النشطين: <b>{len(stats)}</b>")
    lines.append("\n<b>التفصيل لكل مستخدم:</b>")
    ordered = sorted(stats.items(), key=lambda kv: kv[1]["joined"], reverse=True)[:15]
    for uid, st in ordered:
        flag = "🚨 " if uid in suspects else ""
        parts = [f"دعوات {st['joined']}", f"مكتملة {st['rewarded']}"]
        if st["rej_foreign"]:
            parts.append(f"أجنبي {st['rej_foreign']}")
        if st["rej_dupphone"]:
            parts.append(f"مكرر {st['rej_dupphone']}")
        if st["rej_member"]:
            parts.append(f"عضو سابق {st['rej_member']}")
        if st["penalized"]:
            parts.append(f"خُصمت {st['penalized']}")
        lines.append(f"{flag}{_user_link(uid)} — " + "، ".join(parts))
    if len(stats) > 15:
        lines.append(f"… و{len(stats) - 15} آخرين")
    return "\n".join(lines), suspects


def build_alert_text(suspects):
    lines = ["🚨 <b>تنبيه: شبهة تلاعب بالإحالات</b>\n"]
    for uid, reasons in suspects.items():
        lines.append(f"👤 {_user_link(uid)}")
        lines.extend("   • " + r for r in reasons)
    lines.append("\nراجع هؤلاء المستخدمين قبل السماح لهم بالسحب.")
    return "\n".join(lines)


def send_hourly_report(now=None):
    now = now or time.time()
    text, suspects = build_referral_report(
        now - REPORT_INTERVAL, now, "سجل الإحالات — الساعة الأخيرة"
    )
    if not ADMIN_ID:
        return
    if text:
        bot.send_message(ADMIN_ID, text)
    elif REPORT_SEND_EMPTY:
        bot.send_message(ADMIN_ID, "📊 لا توجد إحالات في الساعة الأخيرة.")
    if suspects:
        bot.send_message(ADMIN_ID, build_alert_text(suspects), reply_markup=suspect_ban_markup(suspects))


def hourly_report_loop():
    while True:
        # ينام حتى بداية الساعة التالية
        time.sleep(REPORT_INTERVAL - (time.time() % REPORT_INTERVAL) + 1)
        try:
            send_hourly_report()
        except Exception as exc:
            print(f"Hourly referral report failed: {exc}")


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "📊 سجل الإحالات")
def admin_referral_log(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    now = time.time()
    sent_any = False
    for span, title in ((3600, "الساعة الأخيرة"), (86400, "آخر 24 ساعة")):
        text, suspects = build_referral_report(now - span, now, f"سجل الإحالات — {title}")
        if text:
            bot.send_message(message.chat.id, text)
            sent_any = True
            if suspects and span == 86400:
                bot.send_message(message.chat.id, build_alert_text(suspects), reply_markup=suspect_ban_markup(suspects))
    if not sent_any:
        bot.send_message(message.chat.id, "لا توجد إحالات مسجّلة في آخر 24 ساعة.")


# ================= الحظر + السجل التفصيلي للمحالين + النسخ الاحتياطي =================

# kind -> (الوصف, الفئة للعرض الفوري)
EVENT_INFO = {
    "joined": ("👥 دخل عبر رابط الإحالة", "pend"),
    "ref_self": ("🔁 فتح رابط الإحالة الخاص به", "rej"),
    "ref_unknown": ("❓ رابط من مُحيل غير مسجّل", "rej"),
    "ref_ignored": ("⏭ رابط إحالة أُهمل", "rej"),
    "rej_member": ("🚫 كان عضواً بقناة المبرمج", "rej"),
    "rej_foreign": ("🌍 رقم غير سوري", "rej"),
    "rej_dupphone": ("📵 رقم مستخدم في حساب آخر", "rej"),
    "rej_banned": ("⛔ حساب محظور", "rej"),
    "rewarded": ("✅ احتُسبت وصُرفت المكافأة", "ok"),
    "penalized": ("↩️ خُصمت المكافأة (غادر قناة)", "pen"),
    "step_terms": ("📜 وافق على الشروط", "step"),
    "step_phone": ("📱 وثّق رقم الهاتف", "step"),
    "step_captcha": ("🍎 اجتاز اختبار الفاكهة", "step"),
    "captcha_fail": ("❌ أخطأ في اختبار الفاكهة", "step"),
    "step_group_word": ("✍️ كتب كلمة التحقق في الكروب", "step"),
    "step_group": ("✅ اجتاز اختبار الكروب", "step"),
    "subs_missing": ("⚠️ ضغط تحقق ولم يكمل الاشتراك", "step"),
    "step_subs": ("📢 أكمل الاشتراك بالقنوات", "step"),
    "banned": ("🚫 حُظر", "note"),
    "unbanned": ("✅ فُكّ الحظر", "note"),
}
HARD_REJECT = {"rej_foreign", "rej_dupphone", "rej_member", "rej_banned"}
ATTEMPT_KINDS = {"ref_self", "ref_unknown", "ref_ignored"}
STEP_NAMES = {
    "terms": "الموافقة على الشروط", "phone": "توثيق رقم الهاتف", "captcha": "اختبار الفاكهة",
    "group": "اختبار الكروب", "subs": "الاشتراك بالقنوات",
}
STATUS_ICON = {"ok": "✅", "rej": "❌", "pend": "⏳", "pen": "↩️"}
STATUS_TEXT = {"ok": "محتسبة", "rej": "غير محتسبة", "pend": "معلّقة", "pen": "خُصمت"}
FILTER_NAMES = {"all": "الكل", "ok": "✅ المحتسبة", "rej": "❌ غير المحتسبة",
                "pend": "⏳ المعلّقة", "pen": "↩️ المخصومة"}
PAGE_SIZE = 8


def _esc(x):
    return html.escape(str(x if x is not None else ""))


def _fmt_dt(ts):
    return datetime.datetime.fromtimestamp(ts, DAMASCUS_TZ).strftime("%m-%d %H:%M:%S")


def _name_of(uid):
    with connect() as con:
        r = con.execute(
            "SELECT first_name, username FROM users WHERE user_id=?", (uid,)
        ).fetchone()
    if not r:
        return "—"
    parts = []
    if r["first_name"]:
        parts.append(r["first_name"])
    if r["username"]:
        parts.append("@" + r["username"])
    return " ".join(parts) or "—"


def _pending_reason(invited_id):
    return "ينتظر: " + STEP_NAMES.get(next_step(invited_id), "؟")


# ---------- فهرس الإحالات (يُحسب من سجل الأحداث) ----------
def _summarize(invited, items, refs, banned):
    kinds = {e["kind"] for e in items}
    inviter = refs.get(invited)
    if inviter is None:
        inviter = next((e["inviter_id"] for e in items if e["inviter_id"] != invited),
                       items[0]["inviter_id"])
    status, reason = "pend", ""

    def _fmt(e):
        label = EVENT_INFO.get(e["kind"], (e["kind"], ""))[0]
        return f"{label} — {e['detail']}" if e["detail"] else label

    if "penalized" in kinds:
        e = [x for x in items if x["kind"] == "penalized"][-1]
        status, reason = "pen", e["detail"]
    elif "rewarded" in kinds:
        e = [x for x in items if x["kind"] == "rewarded"][-1]
        status, reason = "ok", e["detail"]
    else:
        hard = [x for x in items if x["kind"] in HARD_REJECT]
        att = [x for x in items if x["kind"] in ATTEMPT_KINDS]
        if hard:
            status, reason = "rej", _fmt(hard[-1])
        elif att and "joined" not in kinds:
            status, reason = "rej", _fmt(att[-1])
        elif invited in banned:
            status, reason = "rej", "الحساب محظور"
    return {"invited": invited, "inviter": inviter, "status": status, "reason": reason,
            "first_ts": items[0]["ts"], "last_ts": items[-1]["ts"], "events": items}


def _fetch_events(where="", args=()):
    with connect() as con:
        evs = con.execute(
            "SELECT id, ts, inviter_id, invited_id, kind, detail FROM referral_events "
            + where + " ORDER BY id", args
        ).fetchall()
        refs = {r["invited_id"]: r["inviter_id"]
                for r in con.execute("SELECT invited_id, inviter_id FROM referrals")}
        banned = {r["user_id"] for r in con.execute("SELECT user_id FROM users WHERE banned=1")}
    return evs, refs, banned


def load_referral_index():
    evs, refs, banned = _fetch_events()
    grouped = {}
    for e in evs:
        grouped.setdefault(e["invited_id"], []).append(e)
    out = [_summarize(i, items, refs, banned) for i, items in grouped.items()]
    out.sort(key=lambda d: d["last_ts"], reverse=True)
    return out


def load_one(invited_id):
    evs, refs, banned = _fetch_events("WHERE invited_id=?", (invited_id,))
    if not evs:
        return None
    return _summarize(invited_id, list(evs), refs, banned)


# ---------- الحظر ----------
def set_ban(uid, flag, reason="", zero_balance=False):
    """يحظر/يفك حظر مستخدم (ولو لم يكن مسجّلاً). يعيد رصيده قبل التصفير."""
    old = 0
    with connect() as con:
        row = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
        if row is None:
            con.execute("INSERT INTO users(user_id, created_at) VALUES(?,?)", (uid, time.time()))
        else:
            old = row["balance"]
        if flag:
            con.execute(
                "UPDATE users SET banned=1, banned_at=?, ban_reason=? WHERE user_id=?",
                (time.time(), reason, uid)
            )
            if zero_balance and old:
                con.execute("UPDATE users SET balance=0 WHERE user_id=?", (uid,))
        else:
            con.execute(
                "UPDATE users SET banned=0, banned_at=NULL, ban_reason='' WHERE user_id=?", (uid,)
            )
    detail = reason or ("حظر من المدير" if flag else "فك حظر من المدير")
    if flag and zero_balance and old:
        detail += f" — صُفّر رصيده (كان {old:,} ل.س)"
    log_step(uid, "banned" if flag else "unbanned", detail, once=False)
    return old


def user_card_markup(uid, inviter=None):
    kb = InlineKeyboardMarkup()
    if is_banned(uid):
        kb.row(InlineKeyboardButton("✅ فك الحظر", callback_data=f"unban:{uid}"))
    else:
        kb.row(
            InlineKeyboardButton("🚫 حظر", callback_data=f"ban:{uid}"),
            InlineKeyboardButton("🚫🧹 حظر + تصفير الرصيد", callback_data=f"banz:{uid}"),
        )
    if inviter and inviter != uid and inviter != ADMIN_ID:
        if is_banned(inviter):
            kb.row(InlineKeyboardButton("✅ فك حظر المُحيل", callback_data=f"unban:{inviter}"))
        else:
            kb.row(InlineKeyboardButton("🚫 حظر المُحيل", callback_data=f"ban:{inviter}"))
    kb.row(
        InlineKeyboardButton("👤 البطاقة", callback_data=f"uc:{uid}"),
        InlineKeyboardButton("📨 محالوه", callback_data=f"ri:{uid}"),
        InlineKeyboardButton("🔎 تتبّعه", callback_data=f"rt:{uid}"),
    )
    return kb


def suspect_ban_markup(suspects):
    kb = InlineKeyboardMarkup()
    for uid in list(suspects)[:8]:
        kb.row(
            InlineKeyboardButton(f"🚫 حظر {uid}", callback_data=f"ban:{uid}"),
            InlineKeyboardButton("👤 بطاقة", callback_data=f"uc:{uid}"),
        )
    return kb


def build_user_card(uid):
    with connect() as con:
        u = con.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if not u:
            return f"👤 <code>{uid}</code>\nغير مسجّل في البوت (يمكنك حظره مسبقاً).", None
        counted = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND rewarded=1 AND penalized=0", (uid,)
        ).fetchone()[0]
        pending = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND rewarded=0", (uid,)
        ).fetchone()[0]
        penal = con.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id=? AND penalized=1", (uid,)
        ).fetchone()[0]
        inv = con.execute(
            "SELECT inviter_id FROM referrals WHERE invited_id=?", (uid,)
        ).fetchone()
    inviter = inv["inviter_id"] if inv else None
    step = next_step(uid)
    lines = [
        "👤 <b>بطاقة المستخدم</b>",
        f"🆔 {_user_link(uid)}  {_esc(_name_of(uid))}",
        f"📱 الهاتف: <code>{_esc(u['phone_number'] or '—')}</code>"
        + (" (موثّق)" if u["phone_verified"] else ""),
        f"💵 الرصيد: <b>{u['balance']:,} ل.س</b>",
        f"👥 محالوه: ✅ {counted} محتسبة | ⏳ {pending} معلّقة | ↩️ {penal} مخصومة",
        f"📨 دعاه: {_user_link(inviter) if inviter else '—'}",
        f"🪜 الخطوة الحالية: {STEP_NAMES.get(step, step)}" if not (u["phone_verified"] and step == "subs") else "🪜 أكمل التحقق",
        f"🚫 الحالة: <b>{'محظور' if u['banned'] else 'نشط'}</b>"
        + (f" — {_esc(u['ban_reason'])}" if u["banned"] and u["ban_reason"] else ""),
    ]
    return "\n".join(lines), inviter


# ---------- العرض ----------
def build_timeline(invited_id):
    d = load_one(invited_id)
    if not d:
        return None, None
    lines = [
        "🔎 <b>تتبّع المحال</b>",
        f"👤 المدعو: {_user_link(invited_id)}  {_esc(_name_of(invited_id))}",
        f"📨 المُحيل: {_user_link(d['inviter'])}  {_esc(_name_of(d['inviter']))}",
        f"{STATUS_ICON[d['status']]} <b>النتيجة: {STATUS_TEXT[d['status']]}</b>",
    ]
    if d["status"] == "pend":
        lines.append("⏳ " + _pending_reason(invited_id))
    elif d["reason"]:
        lines.append(f"📝 {_esc(d['reason'])}")
    lines += ["", "<b>السجل الزمني (توقيت دمشق):</b>"]
    out, size = [], sum(len(x) + 1 for x in lines)
    for e in d["events"]:
        label = EVENT_INFO.get(e["kind"], (e["kind"], ""))[0]
        row = f"<code>{_fmt_dt(e['ts'])}</code> — {label}"
        if e["detail"]:
            row += f"\n      ↳ {_esc(e['detail'])}"
        if size + len(row) > 3800:
            out.append("… (اختُصر السجل، استخدم «📥 تصدير السجل» للكامل)")
            break
        out.append(row)
        size += len(row) + 1
    return "\n".join(lines + out), user_card_markup(invited_id, d["inviter"])


def build_log_page(flt, page):
    data = load_referral_index()
    counts = {k: sum(1 for d in data if d["status"] == k) for k in ("ok", "rej", "pend", "pen")}
    sel = data if flt == "all" else [d for d in data if d["status"] == flt]
    pages = max(1, -(-len(sel) // PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = sel[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [
        "📜 <b>سجل المحالين التفصيلي</b>",
        f"الإجمالي: <b>{len(data)}</b> | ✅ {counts['ok']} | ❌ {counts['rej']} | "
        f"⏳ {counts['pend']} | ↩️ {counts['pen']}",
        f"الفلتر: {FILTER_NAMES[flt]} — صفحة {page + 1}/{pages}",
        "",
    ]
    if not chunk:
        lines.append("لا توجد سجلات.")
    kb = InlineKeyboardMarkup()
    btns = []
    for d in chunk:
        reason = d["reason"] or (_pending_reason(d["invited"]) if d["status"] == "pend" else "")
        lines.append(
            f"{STATUS_ICON[d['status']]} <code>{d['invited']}</code> {_esc(_name_of(d['invited']))}\n"
            f"   ← <code>{d['inviter']}</code> | {_fmt_dt(d['first_ts'])} | {STATUS_TEXT[d['status']]}"
            + (f"\n   ↳ {_esc(reason[:90])}" if reason else "")
        )
        btns.append(InlineKeyboardButton(f"🔎 {d['invited']}", callback_data=f"rt:{d['invited']}"))
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ السابق", callback_data=f"rl:{flt}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("التالي ▶️", callback_data=f"rl:{flt}:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(*[InlineKeyboardButton(lbl, callback_data=f"rl:{k}:0")
             for k, lbl in (("all", "الكل"), ("ok", "✅"), ("rej", "❌"), ("pend", "⏳"), ("pen", "↩️"))])
    return "\n".join(lines), kb


def build_inviter_report(uid):
    data = [d for d in load_referral_index() if d["inviter"] == uid and d["invited"] != uid]
    if not data:
        return f"📨 {_user_link(uid)} لم يدعُ أحداً بعد (لا سجل).", None
    counts = {k: sum(1 for d in data if d["status"] == k) for k in ("ok", "rej", "pend", "pen")}
    lines = [
        f"📨 <b>محالو</b> {_user_link(uid)}  {_esc(_name_of(uid))}",
        f"الإجمالي: <b>{len(data)}</b> | ✅ {counts['ok']} | ❌ {counts['rej']} | "
        f"⏳ {counts['pend']} | ↩️ {counts['pen']}",
        "",
    ]
    kb = InlineKeyboardMarkup()
    btns = []
    for d in data[:20]:
        reason = d["reason"] or (_pending_reason(d["invited"]) if d["status"] == "pend" else "")
        lines.append(
            f"{STATUS_ICON[d['status']]} <code>{d['invited']}</code> {_esc(_name_of(d['invited']))}"
            f" | {_fmt_dt(d['first_ts'])}" + (f"\n   ↳ {_esc(reason[:80])}" if reason else "")
        )
        btns.append(InlineKeyboardButton(f"🔎 {d['invited']}", callback_data=f"rt:{d['invited']}"))
    if len(data) > 20:
        lines.append(f"… و{len(data) - 20} آخرين (التصدير يعرض الكل)")
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    return "\n".join(lines), kb


def _send_safely(chat_id, text, kb=None):
    try:
        bot.send_message(chat_id, text, reply_markup=kb)
    except Exception as exc:
        print(f"send failed: {exc}")


def _notify_banned_user(uid, flag):
    try:
        bot.send_message(
            uid,
            "🚫 <b>تم حظر حسابك من استخدام البوت.</b>" if flag
            else "✅ <b>تم فك الحظر عن حسابك.</b> اكتب /start للمتابعة."
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.split(":")[0] in ("ban", "banz", "unban", "uc", "rt", "ri", "rl"))
def admin_log_callbacks(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح.", show_alert=True)
        return
    parts = call.data.split(":")
    act = parts[0]
    chat_id = call.message.chat.id
    try:
        if act in ("ban", "banz", "unban"):
            uid = int(parts[1])
            if uid == ADMIN_ID:
                bot.answer_callback_query(call.id, "لا يمكن حظر المدير.", show_alert=True)
                return
            if act == "unban":
                set_ban(uid, False)
                _notify_banned_user(uid, False)
                bot.answer_callback_query(call.id, "✅ تم فك الحظر")
                head = f"✅ <b>تم فك الحظر عن</b> <code>{uid}</code>"
            else:
                old = set_ban(uid, True, "حظر يدوي من المدير", zero_balance=(act == "banz"))
                _notify_banned_user(uid, True)
                bot.answer_callback_query(call.id, "🚫 تم الحظر")
                head = f"🚫 <b>تم حظر</b> <code>{uid}</code>"
                if act == "banz" and old:
                    head += f"\n🧹 صُفّر رصيده (كان {old:,} ل.س)"
            text, inviter = build_user_card(uid)
            _send_safely(chat_id, head + "\n\n" + text, user_card_markup(uid, inviter if inviter else None))
        elif act == "uc":
            uid = int(parts[1])
            bot.answer_callback_query(call.id)
            text, inviter = build_user_card(uid)
            _send_safely(chat_id, text, user_card_markup(uid, inviter if inviter else None))
        elif act == "rt":
            uid = int(parts[1])
            bot.answer_callback_query(call.id)
            text, kb = build_timeline(uid)
            _send_safely(chat_id, text or "لا سجل لهذا الآيدي.", kb)
        elif act == "ri":
            uid = int(parts[1])
            bot.answer_callback_query(call.id)
            text, kb = build_inviter_report(uid)
            _send_safely(chat_id, text, kb)
        elif act == "rl":
            text, kb = build_log_page(parts[1], int(parts[2]))
            bot.answer_callback_query(call.id)
            try:
                bot.edit_message_text(text, chat_id, call.message.message_id, reply_markup=kb)
            except Exception:
                pass   # لا تغيير في المحتوى
    except Exception as exc:
        print(f"admin_log_callbacks error: {exc}")
        try:
            bot.answer_callback_query(call.id, "حدث خطأ.", show_alert=True)
        except Exception:
            pass


def _is_admin_private(m):
    return m.chat.type == "private" and m.from_user.id == ADMIN_ID and bool(ADMIN_ID)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "📜 سجل المحالين")
def admin_referred_log(message):
    text, kb = build_log_page("all", 0)
    bot.send_message(message.chat.id, text, reply_markup=kb)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "🔎 تتبع محال")
def admin_trace_start(message):
    trace_waiting.add(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "🔎 أرسل <b>آيدي</b> المستخدم لأعرض لك سجله الكامل (كمدعو أو كصاحب رابط).\n\nللإلغاء: /cancel"
    )


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.from_user.id in trace_waiting
                     and bool(m.text) and not m.text.startswith("/"))
def admin_trace_input(message):
    trace_waiting.discard(message.from_user.id)
    raw = message.text.strip()
    if not raw.lstrip("-").isdigit():
        bot.reply_to(message, "الآيدي أرقام فقط.")
        return
    uid = int(raw)
    text, kb = build_timeline(uid)
    if text:
        bot.send_message(message.chat.id, text, reply_markup=kb)
        return
    text, kb = build_inviter_report(uid)
    bot.send_message(message.chat.id, text, reply_markup=kb)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "🚫 حظر مستخدم")
def admin_ban_start(message):
    ban_waiting.add(message.from_user.id)
    bot.send_message(message.chat.id, "🚫 أرسل <b>آيدي</b> المستخدم المراد حظره.\n\nللإلغاء: /cancel")


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.from_user.id in ban_waiting
                     and bool(m.text) and not m.text.startswith("/"))
def admin_ban_input(message):
    raw = message.text.strip()
    if not raw.lstrip("-").isdigit():
        bot.reply_to(message, "الآيدي أرقام فقط.")
        return
    ban_waiting.discard(message.from_user.id)
    uid = int(raw)
    if uid == ADMIN_ID:
        bot.reply_to(message, "لا يمكن حظر المدير.")
        return
    text, inviter = build_user_card(uid)
    with connect() as con:
        exists = con.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
    if exists:
        bot.send_message(message.chat.id, text, reply_markup=user_card_markup(uid, inviter if inviter else None))
    else:
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("🚫 حظر مسبق", callback_data=f"ban:{uid}"))
        bot.send_message(message.chat.id, text, reply_markup=kb)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "📋 المحظورون")
def admin_banned_list(message):
    with connect() as con:
        rows = con.execute(
            "SELECT user_id, banned_at, ban_reason, balance FROM users WHERE banned=1 "
            "ORDER BY banned_at DESC LIMIT 40"
        ).fetchall()
    if not rows:
        bot.send_message(message.chat.id, "لا يوجد مستخدمون محظورون.")
        return
    lines = [f"📋 <b>المحظورون ({len(rows)})</b>", ""]
    kb = InlineKeyboardMarkup()
    btns = []
    for r in rows:
        when = _fmt_dt(r["banned_at"]) if r["banned_at"] else "—"
        lines.append(f"🚫 <code>{r['user_id']}</code> {_esc(_name_of(r['user_id']))} | {when} | "
                     f"{r['balance']:,} ل.س" + (f"\n   ↳ {_esc(r['ban_reason'])}" if r["ban_reason"] else ""))
        btns.append(InlineKeyboardButton(f"✅ فك {r['user_id']}", callback_data=f"unban:{r['user_id']}"))
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    bot.send_message(message.chat.id, "\n".join(lines)[:4000], reply_markup=kb)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "🔔 البث المباشر")
def admin_toggle_live(message):
    new = "0" if get_setting("live_log", "1") == "1" else "1"
    set_setting("live_log", new)
    bot.send_message(
        message.chat.id,
        "🔔 البث المباشر لأحداث الإحالات: <b>" + ("مفعّل" if new == "1" else "متوقف") + "</b>\n"
        "(عند التفعيل تصلك رسالة فورية لكل إحالة: دخول / احتساب / رفض مع السبب / خصم)"
    )


def _csv_bytes(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return ("﻿" + buf.getvalue()).encode("utf-8")   # BOM ليفتحه Excel بالعربية


def _doc(data, name):
    f = io.BytesIO(data)
    f.name = name
    return f


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "📥 تصدير السجل")
def admin_export_log(message):
    index = load_referral_index()
    if not index:
        bot.send_message(message.chat.id, "السجل فارغ.")
        return
    with connect() as con:
        users = {r["user_id"]: r for r in con.execute("SELECT user_id, first_name, username FROM users")}

    def nm(uid):
        u = users.get(uid)
        return ((u["first_name"] or "") if u else ""), (("@" + u["username"]) if u and u["username"] else "")

    ev_rows, sum_rows = [], []
    for d in index:
        iname, iuser = nm(d["invited"])
        inm, _ = nm(d["inviter"])
        for e in d["events"]:
            ev_rows.append([_fmt_dt(e["ts"]), d["invited"], iname, iuser, d["inviter"], inm,
                            STATUS_TEXT[d["status"]], EVENT_INFO.get(e["kind"], (e["kind"],))[0],
                            e["kind"], e["detail"]])
        sum_rows.append([d["invited"], iname, iuser, d["inviter"], inm, STATUS_TEXT[d["status"]],
                         d["reason"], _fmt_dt(d["first_ts"]), _fmt_dt(d["last_ts"]), len(d["events"])])
    ev_rows.sort(key=lambda r: r[0])
    bot.send_document(
        message.chat.id,
        _doc(_csv_bytes(["الوقت (دمشق)", "ID المدعو", "اسم المدعو", "يوزر المدعو", "ID المُحيل",
                         "اسم المُحيل", "الحالة النهائية", "الحدث", "كود الحدث", "التفصيل"], ev_rows),
             "referral_events.csv"),
        caption="📥 كل أحداث الإحالات بالتفصيل"
    )
    bot.send_document(
        message.chat.id,
        _doc(_csv_bytes(["ID المدعو", "اسم المدعو", "يوزر المدعو", "ID المُحيل", "اسم المُحيل",
                         "الحالة النهائية", "السبب/التفصيل", "أول ظهور", "آخر حدث", "عدد الأحداث"], sum_rows),
             "referral_summary.csv"),
        caption=f"📥 ملخص كل محال ({len(sum_rows)})"
    )


# ---------- البث المباشر ----------
def _format_live(inviter, invited, kind, detail):
    label, cls = EVENT_INFO.get(kind, (kind, "note"))
    head = {"ok": "✅ <b>إحالة احتُسبت</b>", "rej": "❌ <b>إحالة لم تُحتسب</b>",
            "pen": "↩️ <b>إحالة أُلغيت</b>", "pend": "🆕 <b>إحالة جديدة (قيد التحقق)</b>"}.get(cls, "ℹ️")
    lines = [head, f"📌 {label}",
             f"👤 المدعو: {_user_link(invited)}  {_esc(_name_of(invited))}"]
    if inviter != invited:
        lines.append(f"📨 المُحيل: {_user_link(inviter)}  {_esc(_name_of(inviter))}")
    if detail:
        lines.append(f"📝 {_esc(detail)}")
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🔎 تتبّع المحال", callback_data=f"rt:{invited}"))
    row = []
    if invited != ADMIN_ID:
        row.append(InlineKeyboardButton("🚫 حظر المدعو", callback_data=f"ban:{invited}"))
    if inviter not in (invited, ADMIN_ID):
        row.append(InlineKeyboardButton("🚫 حظر المُحيل", callback_data=f"ban:{inviter}"))
    if row:
        kb.row(*row)
    return "\n".join(lines), kb


_LIVE_SUMMARY_LABELS = {
    "joined": "👥 دخول جديد",
    "rewarded": "✅ إحالة مكتملة",
    "penalized": "⚠️ خصم مغادرة",
    "rej_foreign": "🌍 رقم غير سوري",
    "rej_dupphone": "📵 رقم مكرر",
    "rej_banned": "🚫 محظور",
}


def live_log_worker():
    while True:
        batch = [_live_q.get()]
        time.sleep(1.0)  # فسحة قصيرة لتجميع الأحداث المتتالية
        while True:
            try:
                batch.append(_live_q.get_nowait())
            except queue.Empty:
                break
        try:
            if not ADMIN_ID or get_setting("live_log", "1") != "1":
                continue
            if len(batch) <= 3:
                for inviter, invited, kind, detail in batch:
                    text, kb = _format_live(inviter, invited, kind, detail)
                    bot.send_message(ADMIN_ID, text, reply_markup=kb)
                    time.sleep(1.0)
            else:
                counts = {}
                for _, _, kind, _ in batch:
                    counts[kind] = counts.get(kind, 0) + 1
                lines = "\n".join(
                    f"{_LIVE_SUMMARY_LABELS.get(k, k)}: <b>{v}</b>" for k, v in counts.items()
                )
                bot.send_message(
                    ADMIN_ID,
                    f"📊 <b>ملخص آخر لحظات ({len(batch)} حدث)</b>\n\n{lines}\n\n"
                    "التفاصيل الكاملة في 📊 سجل الإحالات."
                )
        except Exception as exc:
            print(f"Live log send failed: {exc}")
        time.sleep(0.05)


# ---------- النسخ الاحتياطي ----------
def make_backup(tag=""):
    """نسخة متّسقة من القاعدة بواجهة SQLite الرسمية (آمنة أثناء عمل البوت)."""
    base = os.path.splitext(os.path.basename(DB))[0]
    path = os.path.join(BACKUP_DIR, f"{base}_{time.strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000:03d}{tag}.db")
    src = connect()
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
    for old in files[:-BACKUP_KEEP]:
        try:
            os.remove(os.path.join(BACKUP_DIR, old))
        except OSError:
            pass
    return path


def send_backup_file(chat_id, path, caption):
    with open(path, "rb") as f:
        bot.send_document(chat_id, f, caption=caption)


def backup_loop():
    while True:
        try:
            now = time.time()
            if now - float(get_setting("last_backup", "0") or 0) >= BACKUP_EVERY_SEC:
                make_backup()
                set_setting("last_backup", now)
            if ADMIN_ID and now - float(get_setting("last_backup_sent", "0") or 0) >= SEND_BACKUP_EVERY_SEC:
                path = make_backup("_daily")
                try:
                    send_backup_file(ADMIN_ID, path, "💾 النسخة الاحتياطية اليومية — أرسلها للبوت مع التعليق /restore للاسترجاع")
                    set_setting("last_backup_sent", now)
                except Exception as exc:
                    print(f"Daily backup send failed: {exc}")
                    set_setting("last_backup_sent", now - SEND_BACKUP_EVERY_SEC + 3600)   # أعد المحاولة بعد ساعة
        except Exception as exc:
            print(f"Backup loop error: {exc}")
        time.sleep(300)


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "💾 نسخة احتياطية")
def admin_backup_now(message):
    path = make_backup("_manual")
    send_backup_file(
        message.chat.id, path,
        "💾 نسخة احتياطية كاملة.\nللاسترجاع أرسل الملف للبوت مع التعليق /restore"
    )


# ================= إرسال القائمة الجديدة لكل المستخدمين =================
_broadcast_running = threading.Event()
BROADCAST_DELAY = 0.12   # ثانية بين مستخدم وآخر (آمن أمام حدود تيليجرام)


def _broadcast_targets():
    with connect() as con:
        return [r["user_id"] for r in con.execute(
            "SELECT user_id FROM users WHERE COALESCE(banned,0)=0 AND phone_verified=1 ORDER BY user_id"
        ).fetchall()]


@bot.message_handler(func=lambda m: _is_admin_private(m) and m.text == "📣 تحديث القائمة للجميع")
def admin_menu_broadcast_ask(message):
    if _broadcast_running.is_set():
        bot.reply_to(message, "⏳ هناك إرسال جارٍ حاليًا، انتظر حتى ينتهي.")
        return
    total = len(_broadcast_targets())
    minutes = max(1, int(total * (BROADCAST_DELAY + 0.25) / 60) + 1)
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("✅ ابدأ الإرسال", callback_data="bc:go"),
        InlineKeyboardButton("❌ إلغاء", callback_data="bc:no"),
    )
    bot.send_message(
        message.chat.id,
        f"📣 سيُرسل البوت القائمة الجديدة إلى <b>{total:,}</b> مستخدم موثّق (غير المحظورين).\n"
        f"⏱ المدة التقريبية: نحو {minutes} دقيقة.\n\nهل تريد المتابعة؟",
        reply_markup=kb
    )


def _broadcast_menu_worker(admin_chat):
    sent = blocked = failed = 0
    try:
        ids = _broadcast_targets()
        for uid in ids:
            try:
                send_front(
                    uid,
                    "🆕 <b>تم تحديث البوت!</b>\n\n" + welcome_text(uid),
                    reply_markup=main_menu(uid)
                )
                sent += 1
            except telebot.apihelper.ApiTelegramException as exc:
                if getattr(exc, "error_code", None) in (400, 403):
                    blocked += 1      # أغلق البوت أو حذف حسابه
                else:
                    failed += 1
            except Exception:
                failed += 1
            time.sleep(BROADCAST_DELAY)
    finally:
        _broadcast_running.clear()
        try:
            bot.send_message(
                admin_chat,
                "📣 <b>انتهى إرسال القائمة الجديدة</b>\n\n"
                f"✅ وصلت: <b>{sent:,}</b>\n"
                f"🚫 أغلقوا البوت أو حذفوا حسابهم: <b>{blocked:,}</b>\n"
                f"⚠️ فشل لأسباب أخرى: <b>{failed:,}</b>"
            )
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data in ("bc:go", "bc:no") and c.from_user.id == ADMIN_ID)
def admin_menu_broadcast_confirm(call):
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except Exception:
        pass
    if call.data == "bc:no":
        bot.send_message(call.message.chat.id, "تم الإلغاء.")
        return
    if _broadcast_running.is_set():
        bot.send_message(call.message.chat.id, "⏳ هناك إرسال جارٍ حاليًا.")
        return
    _broadcast_running.set()
    bot.send_message(call.message.chat.id, "🚀 بدأ الإرسال في الخلفية، سيصلك تقرير عند الانتهاء.")
    threading.Thread(target=_broadcast_menu_worker, args=(call.message.chat.id,), daemon=True).start()


# ================= خصم مكافأة الإحالة عند مغادرة المدعو لقناة =================

LEAVE_SWEEP_INTERVAL = 3 * 3600
# False: لا تُخصم مكافأة الإحالة من المُحيل إذا غادر المدعو قناة لاحقًا.
# التحقق من الاشتراك عند الدخول يبقى إجباريًا كما هو. غيّرها إلى True لإعادة الخصم.
LEAVE_PENALTY_ENABLED = True


def apply_leave_penalty(invited_id, left_chat=None):
    """يخصم مكافأة الإحالة من المحيل مرة واحدة فقط (بغضّ النظر عن عدد القنوات)."""
    if not LEAVE_PENALTY_ENABLED:
        return None
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        ref = con.execute(
            "SELECT inviter_id, reward_paid FROM referrals "
            "WHERE invited_id=? AND rewarded=1 AND penalized=0",
            (invited_id,)
        ).fetchone()
        if not ref:
            return None
        cur = con.execute(
            "UPDATE referrals SET penalized=1 "
            "WHERE invited_id=? AND rewarded=1 AND penalized=0",
            (invited_id,)
        )
        if cur.rowcount != 1:
            return None
        inviter_id = ref["inviter_id"]
        amount = ref["reward_paid"] or referral_reward()
        row = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (inviter_id,)
        ).fetchone()
        old_balance = row["balance"] if row else 0
        deducted = min(amount, max(0, old_balance))   # لا يصبح الرصيد سالبًا
        con.execute(
            "UPDATE users SET balance=balance-? WHERE user_id=?",
            (deducted, inviter_id)
        )
        log_ref_event(con, inviter_id, invited_id, "penalized",
                      detail=f"غادر «{left_chat or 'قناة مطلوبة'}» — خُصم {deducted:,} ل.س من المُحيل")
    return inviter_id, deducted, old_balance - deducted


def notify_leave_penalty(invited_id, result):
    if not result:
        return
    inviter_id, deducted, new_balance = result
    print(f"Leave penalty: invited {invited_id} -> inviter {inviter_id}, -{deducted}")
    try:
        bot.send_message(
            inviter_id,
            "⚠️ <b>تم خصم مكافأة إحالة</b>\n\n"
            "غادر أحد الأشخاص الذين دعوتهم إحدى القنوات المطلوبة، "
            "فلم تعد إحالته محتسبة.\n"
            f"💸 المخصوم: <b>{deducted:,} ل.س</b>\n"
            f"💵 رصيدك الآن: <b>{new_balance:,} ل.س</b>"
        )
    except Exception as exc:
        print(f"Leave penalty notification failed for {inviter_id}: {exc}")


def _is_campaign_chat(chat):
    with connect() as con:
        rows = con.execute("SELECT chat_id FROM campaigns WHERE active=1").fetchall()
    ids = {str(r["chat_id"]).strip().lower() for r in rows}
    username = ("@" + chat.username).lower() if getattr(chat, "username", None) else None
    return str(chat.id) in ids or (username in ids if username else False)


def _status_is_left(member):
    return member.status in ("left", "kicked") or (
        member.status == "restricted" and not getattr(member, "is_member", True)
    )


@bot.chat_member_handler()
def on_campaign_member_change(update):
    if not LEAVE_PENALTY_ENABLED:
        return
    try:
        if not _status_is_left(update.new_chat_member):
            return
        if not _is_campaign_chat(update.chat):
            return
        invited_id = update.new_chat_member.user.id
        notify_leave_penalty(invited_id, apply_leave_penalty(
            invited_id, getattr(update.chat, "title", None) or getattr(update.chat, "username", None)))
    except Exception as exc:
        print(f"chat_member handler error: {exc}")


def sweep_leavers():
    """فحص دوري احتياطي لمن غادر أثناء توقف البوت (للإحالات المسجّلة في السجل فقط)."""
    if not LEAVE_PENALTY_ENABLED:
        return
    with connect() as con:
        chats = [r["chat_id"] for r in con.execute(
            "SELECT chat_id FROM campaigns WHERE active=1").fetchall()]
        invited = [r["invited_id"] for r in con.execute(
            "SELECT r.invited_id FROM referrals r "
            "WHERE r.rewarded=1 AND r.penalized=0 AND EXISTS "
            "(SELECT 1 FROM referral_events e WHERE e.invited_id=r.invited_id AND e.kind='rewarded')"
        ).fetchall()]
    for uid in invited:
        for chat in chats:
            try:
                member = bot.get_chat_member(chat, uid)
            except Exception:
                continue
            finally:
                time.sleep(0.05)
            if _status_is_left(member):
                notify_leave_penalty(uid, apply_leave_penalty(uid, str(chat)))
                break


def leave_sweep_loop():
    while True:
        time.sleep(LEAVE_SWEEP_INTERVAL)
        try:
            sweep_leavers()
        except Exception as exc:
            print(f"Leave sweep failed: {exc}")


# ================= الهدية اليومية والأسبوعية =================
GIFT_PERIODS = {"daily": 24 * 3600, "weekly": 7 * 24 * 3600}
GIFT_TITLES = {"daily": "اليومية", "weekly": "الأسبوعية"}


def _fmt_wait(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} يوم")
    if hours:
        parts.append(f"{hours} ساعة")
    if minutes or not parts:
        parts.append(f"{max(minutes, 1) if not parts else minutes} دقيقة")
    return " و".join(parts)


def claim_periodic_gift(user_id, kind):
    """يمنح الهدية إن انقضت مدتها منذ آخر استلام. يعيد (الحالة, المبلغ, قيمة إضافية)."""
    amount = daily_gift_amount() if kind == "daily" else weekly_gift_amount()
    if amount <= 0:
        return "disabled", 0, 0
    period = GIFT_PERIODS[kind]
    now = time.time()
    with connect() as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS gift_claims ("
            "user_id INTEGER NOT NULL, kind TEXT NOT NULL, last_claim REAL NOT NULL, "
            "total INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, kind))"
        )
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT last_claim FROM gift_claims WHERE user_id=? AND kind=?", (user_id, kind)
        ).fetchone()
        if row:
            elapsed = now - row["last_claim"]
            if 0 <= elapsed < period:
                return "wait", amount, period - elapsed
        cur = con.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?", (amount, user_id)
        )
        if cur.rowcount != 1:
            return "error", 0, 0
        con.execute(
            "INSERT INTO gift_claims(user_id, kind, last_claim, total) VALUES(?,?,?,1) "
            "ON CONFLICT(user_id, kind) DO UPDATE SET last_claim=excluded.last_claim, total=total+1",
            (user_id, kind, now)
        )
        balance = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (user_id,)
        ).fetchone()["balance"]
    return "ok", amount, balance


def _periodic_gift_flow(message, kind):
    if not require_phone(message):
        return
    title = GIFT_TITLES[kind]
    status, amount, extra = claim_periodic_gift(message.from_user.id, kind)
    if status == "ok":
        text = (
            f"🎁 <b>تم استلام الهدية {title}!</b>\n\n"
            f"💰 أُضيف إلى رصيدك: <b>{amount:,} ل.س</b>\n"
            f"💵 رصيدك الآن: <b>{extra:,} ل.س</b>\n\n"
            f"⏳ يمكنك استلام الهدية القادمة بعد {_fmt_wait(GIFT_PERIODS[kind])}."
        )
    elif status == "wait":
        text = (
            f"⏳ استلمت الهدية {title} مسبقًا.\n"
            f"يمكنك استلامها مجددًا بعد <b>{_fmt_wait(extra)}</b>."
        )
    elif status == "disabled":
        text = f"⚠️ الهدية {title} غير مفعّلة حاليًا."
    else:
        text = "❌ تعذّر استلام الهدية الآن، حاول لاحقًا."
    bot.send_message(message.chat.id, text)


def daily_gift(message):
    _periodic_gift_flow(message, "daily")


def weekly_gift(message):
    _periodic_gift_flow(message, "weekly")


# ================= معالج أزرار القائمة الرئيسية التفاعلية =================
MENU_ACTIONS = {
    "balance": "show_cash_balance",
    "daily": "daily_gift",
    "weekly": "weekly_gift",
    "withdraw": "begin_withdrawal",
    "account": "account",
    "referral": "referral_link",
    "gift": "gift_button",
    "leaders": "leaderboard",
    "campaigns": "campaigns",
    "support": "user_support_start",
    "phone": "request_phone_verification",
    "admin": "admin_panel",
}


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("menu:"))
def menu_callback(call):
    action = call.data.split(":", 1)[1]
    fn_name = MENU_ACTIONS.get(action)
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    if not fn_name or call.message is None:
        return
    # ننشئ رسالة افتراضية باسم المستخدم الضاغط ونمررها للمعالج الأصلي.
    msg = call.message
    msg.from_user = call.from_user
    try:
        globals()[fn_name](msg)
    except Exception as exc:
        print(f"Menu action {action} failed: {exc}")



# ================= تصفير الرصيد للجميع (المدير) =================

@bot.message_handler(func=lambda m: m.chat.type == "private" and m.text == "🧹 تصفير الرصيد للجميع")
def admin_reset_balances_ask(message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    with connect() as con:
        row = con.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(balance),0) AS total "
            "FROM users WHERE balance<>0"
        ).fetchone()
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("✅ نعم، صفّر الكل", callback_data="resetbal:yes"),
        InlineKeyboardButton("❌ إلغاء", callback_data="resetbal:no"),
    )
    bot.send_message(
        message.chat.id,
        "⚠️ <b>تصفير الرصيد للجميع</b>\n\n"
        f"👥 عدد المستخدمين أصحاب الرصيد: <b>{row['n']:,}</b>\n"
        f"💵 مجموع الأرصدة الحالية: <b>{row['total']:,} ل.س</b>\n\n"
        "سيصبح رصيد كل المستخدمين <b>0</b>، ولا يمكن التراجع عن العملية.\n"
        "طلبات السحب المعلّقة لا تتأثر (مبلغها خُصم مسبقًا، وإن رُفض أحدها يعود مبلغه لصاحبه).\n\n"
        "هل أنت متأكد؟",
        reply_markup=kb
    )


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("resetbal:"))
def admin_reset_balances_confirm(call):
    if call.from_user.id != ADMIN_ID or not ADMIN_ID:
        bot.answer_callback_query(call.id, "غير مصرح لك.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id
    message_id = call.message.message_id

    if action != "yes":
        bot.answer_callback_query(call.id, "تم الإلغاء.")
        try:
            bot.edit_message_text("❌ أُلغي التصفير.", chat_id, message_id)
        except Exception:
            pass
        return

    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(balance),0) AS total "
            "FROM users WHERE balance<>0"
        ).fetchone()
        con.execute("UPDATE users SET balance=0 WHERE balance<>0")

    print(f"Balances reset by admin {call.from_user.id}: {row['n']} users, {row['total']} total")
    bot.answer_callback_query(call.id, "تم التصفير ✅")
    try:
        bot.edit_message_text(
            "✅ <b>تم تصفير الرصيد للجميع.</b>\n"
            f"👥 المستخدمون المتأثرون: <b>{row['n']:,}</b>\n"
            f"💵 المبلغ الذي صُفّر: <b>{row['total']:,} ل.س</b>",
            chat_id, message_id
        )
    except Exception:
        bot.send_message(chat_id, "✅ تم تصفير الرصيد للجميع.")


if __name__ == "__main__":
    setup_db()
    ensure_referral_reward_column()
    ensure_programmer_campaign()
    ensure_verify_group_campaign()
    try:
        bot.set_my_commands([BotCommand("start", "رسالة البدء")])
        bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        print(f"Menu button setup failed: {exc}")
    threading.Thread(target=hourly_report_loop, daemon=True).start()
    threading.Thread(target=leave_sweep_loop, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=live_log_worker, daemon=True).start()
    print(f"قاعدة البيانات: {DB}")
    print("Abo Ali RF يعمل...")
    bot.infinity_polling(
        skip_pending=True,
        allowed_updates=["message", "callback_query", "chat_member"]
    )

