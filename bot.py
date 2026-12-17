"""Marufxon Speaking random bot.

Ro'yxatga olish, kanal posti va izohlar orasidan tasodifiy ishtirokchi tanlash.

Qanday ishlaydi:
  * /start         - foydalanuvchi ism-familiyasi bilan ro'yxatga olinadi, kanal linki beriladi.
  * /boshlash      - (admin) yangi raund ochadi va kanalga post tashlaydi.
                     Shu vaqtdan boshlab botga yozgan yoki kanal posti ostiga
                     izoh yozganlar raund ishtirokchisi hisoblanadi.
  * /randomadmin   - (admin) faqat shu raunddagi ishtirokchilardan birini tanlaydi.
                     Bir raundda bir kishi takror chiqmaydi (hamma chiqib bo'lsa, aylana qaytadan boshlanadi).
  * /royxat        - (admin) raund ishtirokchilari.
  * /toxtatish     - (admin) raundni yopadi.
"""
import asyncio
import html
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)
from aiogram.types import CallbackQuery, FSInputFile
from dotenv import load_dotenv

POST_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "post.jpg")

load_dotenv()
log = logging.getLogger("speakup")
rng = random.SystemRandom()

# Telegram'ning xizmat akkauntlari: kanal postining avto-nusxasi va anonim admin
SERVICE_IDS = {777000, 1087968824}

# ---------------------------------------------------------------- sozlamalar


def super_ids() -> set[int]:
    """Superadminlar (.env dagi ADMIN_IDS). Adminlarni tayinlay oladi."""
    raw = os.getenv("ADMIN_IDS", "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}


def admin_ids() -> set[int]:
    """Superadminlar + /addadmin bilan tayinlangan adminlar."""
    try:
        rows = db.execute("SELECT user_id FROM admins").fetchall()
    except Exception:  # noqa: BLE001  (baza hali ochilmagan bo'lishi mumkin)
        rows = []
    return super_ids() | {r["user_id"] for r in rows}


def channel_link() -> str:
    return os.getenv("CHANNEL_LINK", "https://t.me/Marufxon_Speaking")


def sub_channel() -> str:
    """Ro'yxatdan o'tish uchun a'zo bo'lish shart bo'lgan kanal."""
    return os.getenv("SUB_CHANNEL", "@Marufxon_Speaking")


STATE: dict = {"discussion_id": None, "bot_username": ""}

# ------------------------------------------------------------ ma'lumotlar bazasi

try:  # Postgres (Neon) uchun; lokal SQLite'da shart emas
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    user_id {INT} PRIMARY KEY,
    full_name TEXT NOT NULL,
    username TEXT,
    registered_at {INT} NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
    id {PK},
    started_at {INT} NOT NULL,
    ended_at {INT},
    post_id {INT});
CREATE TABLE IF NOT EXISTS activity(
    session_id {INT} NOT NULL,
    user_id {INT} NOT NULL,
    source TEXT NOT NULL,
    ts {INT} NOT NULL,
    PRIMARY KEY(session_id, user_id));
CREATE TABLE IF NOT EXISTS waiting(
    user_id {INT} PRIMARY KEY,
    name TEXT NOT NULL,
    ts {INT} NOT NULL);
CREATE TABLE IF NOT EXISTS admins(
    user_id {INT} PRIMARY KEY,
    added_by {INT},
    added_at {INT} NOT NULL);
CREATE TABLE IF NOT EXISTS picks(
    id {PK},
    session_id {INT} NOT NULL,
    user_id {INT} NOT NULL,
    ts {INT} NOT NULL);
"""


class Database:
    """Bitta interfeys: DATABASE_URL bo'lsa Postgres (Neon), bo'lmasa SQLite fayl."""

    def __init__(self, url: str | None, path: str):
        self.pg = bool(url)
        self.url, self.path = url, path
        self.conn = None
        self._connect()
        kinds = {"PK": "BIGSERIAL PRIMARY KEY", "INT": "BIGINT"} if self.pg else {"PK": "INTEGER PRIMARY KEY AUTOINCREMENT", "INT": "INTEGER"}
        for stmt in SCHEMA.format(**kinds).split(";"):
            if stmt.strip():
                self.execute(stmt)
        try:  # raund ichida foydalanuvchi o'zi kiritgan ism
            self.execute("ALTER TABLE activity ADD COLUMN " + ("IF NOT EXISTS " if self.pg else "") + "display_name TEXT")
        except Exception:  # noqa: BLE001  (SQLite: ustun allaqachon bor)
            pass
        try:  # raund o'zi yopiladigan vaqt
            self.execute("ALTER TABLE sessions ADD COLUMN " + ("IF NOT EXISTS ends_at BIGINT" if self.pg else "ends_at INTEGER"))
        except Exception:  # noqa: BLE001
            pass
        self.commit()

    def _connect(self) -> None:
        if self.pg:
            if psycopg is None:
                raise SystemExit("DATABASE_URL berilgan, lekin psycopg o'rnatilmagan (pip install 'psycopg[binary]').")
            self.conn = psycopg.connect(self.url, row_factory=dict_row, autocommit=True, connect_timeout=15, prepare_threshold=None)
        else:
            self.conn = sqlite3.connect(self.path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple = ()):
        if self.pg:
            sql = sql.replace("?", "%s")
        try:
            return self.conn.execute(sql, params)
        except Exception as e:  # noqa: BLE001
            # Neon bo'sh turganda ulanishni uzadi: bir marta qayta ulanib urinamiz
            if self.pg and isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError)):
                log.warning("Baza ulanishi uzilgan, qayta ulanyapman: %s", e)
                self._connect()
                return self.conn.execute(sql, params)
            raise

    def commit(self) -> None:
        if not self.pg:
            self.conn.commit()


db: Database


def init_db(path: str | None = None) -> None:
    global db
    url = None if path else os.getenv("DATABASE_URL")
    db = Database(url, path or os.getenv("DB_PATH", "speakup.db"))


def upsert_user(u: User) -> None:
    db.execute(
        """INSERT INTO users(user_id, full_name, username, registered_at) VALUES(?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET full_name=excluded.full_name, username=excluded.username""",
        (u.id, u.full_name, u.username, int(time.time())),
    )
    db.commit()


TZ = timezone(timedelta(hours=5))  # Toshkent
AUTO_CLOSE_HOURS = float(os.getenv("AUTO_CLOSE_HOURS", "4"))  # speaking boshlanganidan keyin
FALLBACK_HOURS = 24  # vaqt matnini tushunib bo'lmasa
MONTHS = ("yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sen", "okt", "noyabr", "dekabr")


def round_ends_at(when: str, now: datetime | None = None) -> int:
    """'bugun, 20:00' kabi matndan raund yopiladigan vaqtni (unix) hisoblaydi."""
    now = now or datetime.now(TZ)
    fallback = int((now + timedelta(hours=FALLBACK_HOURS)).timestamp())
    text = when.lower()
    tm = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)", text)
    if not tm:
        return fallback
    day = now.date()
    named = re.search(r"(\d{1,2})[\s-]*(yanvar|fevral|mart|aprel|may|iyun|iyul|avgust|sen|okt|noyabr|dekabr)", text)
    if named:
        try:
            day = day.replace(month=MONTHS.index(named[2]) + 1, day=int(named[1]))
            if day < now.date() - timedelta(days=1):
                day = day.replace(year=day.year + 1)
        except ValueError:
            return fallback
    elif "ertaga" in text:
        day += timedelta(days=1)
    elif "bugun" not in text:
        return fallback
    start = datetime(day.year, day.month, day.day, int(tm[1]), int(tm[2]), tzinfo=TZ)
    end = start + timedelta(hours=AUTO_CLOSE_HOURS)
    if end <= now:  # o'tib ketgan vaqt yozilgan bo'lsa ham raund darrov yopilib qolmasin
        end = now + timedelta(hours=AUTO_CLOSE_HOURS)
    return int(end.timestamp())


def active_session():
    """Faol raund. Vaqti o'tgan raund shu yerda yopiladi."""
    row = db.execute("SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    ends = row["ends_at"] or row["started_at"] + FALLBACK_HOURS * 3600
    if time.time() >= ends:
        db.execute("UPDATE sessions SET ended_at=? WHERE id=?", (ends, row["id"]))
        db.commit()
        return None
    return row


def fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def start_session(post_id: int | None, ends_at: int | None = None) -> int:
    now = int(time.time())
    db.execute("UPDATE sessions SET ended_at=? WHERE ended_at IS NULL", (now,))
    ends_at = ends_at or int(now + FALLBACK_HOURS * 3600)
    row = db.execute(
        "INSERT INTO sessions(started_at, post_id, ends_at) VALUES(?,?,?) RETURNING id", (now, post_id, ends_at)
    ).fetchone()
    # raunddan oldin ro'yxatdan o'tganlar yangi raundning qopchasiga tushadi
    for w in db.execute("SELECT user_id, name FROM waiting").fetchall():
        db.execute(
            "INSERT INTO activity(session_id, user_id, source, ts, display_name) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
            (row["id"], w["user_id"], "bot", now, w["name"]),
        )
    db.execute("DELETE FROM waiting")
    db.commit()
    return row["id"]


def waiting_count() -> int:
    return db.execute("SELECT COUNT(*) AS n FROM waiting").fetchone()["n"]


def waiting_rows():
    return db.execute("SELECT user_id, name FROM waiting ORDER BY ts").fetchall()


def clear_waiting() -> int:
    cur = db.execute("DELETE FROM waiting")
    db.commit()
    return cur.rowcount


def find_name(user_id: int) -> str | None:
    """Foydalanuvchining ro'yxatdagi ismi (faol raundda yoki keyingi raundni kutayotgan)."""
    s = active_session()
    if s:
        r = activity_row(s["id"], user_id)
        if r and r["display_name"]:
            return r["display_name"]
    w = db.execute("SELECT name FROM waiting WHERE user_id=?", (user_id,)).fetchone()
    return w["name"] if w else None


def save_name(user: User, name: str) -> bool:
    """Ismni saqlaydi. Bu raund (yoki keyingi raund) uchun allaqachon yozilgan bo'lsa, o'zgartirmaydi va False qaytaradi."""
    if find_name(user.id):
        return False
    s = active_session()
    if s:
        record_activity(s["id"], user, "bot")
        cur = db.execute(
            "UPDATE activity SET display_name=? WHERE session_id=? AND user_id=? AND display_name IS NULL",
            (name, s["id"], user.id),
        )
        db.commit()
        return cur.rowcount > 0
    upsert_user(user)
    cur = db.execute(
        "INSERT INTO waiting(user_id, name, ts) VALUES(?,?,?) ON CONFLICT DO NOTHING",
        (user.id, name, int(time.time())),
    )
    db.commit()
    return cur.rowcount > 0


def end_session() -> bool:
    cur = db.execute("UPDATE sessions SET ended_at=? WHERE ended_at IS NULL", (int(time.time()),))
    db.commit()
    return cur.rowcount > 0


def record_activity(session_id: int, user: User, source: str) -> bool:
    """Ishtirokchini raundga qo'shadi. Yangi qo'shilgan bo'lsa True."""
    upsert_user(user)
    cur = db.execute(
        "INSERT INTO activity(session_id, user_id, source, ts) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
        (session_id, user.id, source, int(time.time())),
    )
    db.commit()
    return cur.rowcount > 0


def activity_row(session_id: int, user_id: int):
    return db.execute("SELECT * FROM activity WHERE session_id=? AND user_id=?", (session_id, user_id)).fetchone()


def set_display_name(session_id: int, user_id: int, name: str) -> None:
    db.execute("UPDATE activity SET display_name=? WHERE session_id=? AND user_id=?", (name, session_id, user_id))
    db.commit()


def participants(session_id: int):
    return db.execute(
        """SELECT u.user_id, COALESCE(a.display_name, u.full_name) AS full_name, u.username, a.source,
                  EXISTS(SELECT 1 FROM picks p WHERE p.session_id=a.session_id AND p.user_id=a.user_id) AS picked
           FROM activity a JOIN users u ON u.user_id=a.user_id
           WHERE a.session_id=? ORDER BY a.ts""",
        (session_id,),
    ).fetchall()


def pick_random(session_id: int, exclude: set[int]):
    """(tanlangan qator, qolganlar soni, aylana yangilandimi, jami) qaytaradi."""
    people = [p for p in participants(session_id) if p["user_id"] not in exclude]
    if not people:
        return None, 0, False, 0
    fresh = [p for p in people if not p["picked"]]
    reset = False
    if not fresh:
        db.execute("DELETE FROM picks WHERE session_id=?", (session_id,))
        fresh, reset = people, True
    chosen = rng.choice(fresh)
    db.execute(
        "INSERT INTO picks(session_id, user_id, ts) VALUES(?,?,?)",
        (session_id, chosen["user_id"], int(time.time())),
    )
    db.commit()
    return chosen, len(fresh) - 1, reset, len(people)


# ------------------------------------------------------------------ yordamchilar


def mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def is_admin(user: User | None) -> bool:
    return bool(user) and user.id in admin_ids()


def is_super(user: User | None) -> bool:
    return bool(user) and user.id in super_ids()



HELP_USER = (
    "📖 <b>Qo'llanma</b>\n\n"
    "• /start - ro'yxatdan o'tish (ismingizni kiritasiz)\n"
    "• /help - yordam\n\n"
    "🎙 Speaking e'lon qilinganda /start bosib ismingizni kiriting - ismingiz tasodifiy tanlov qopchasiga tushadi."
)
HELP_ADMIN = (
    "\n\n🛠 <b>Admin buyruqlari</b> (hammasi /menu dagi tugmalarda ham bor)\n"
    "• /menu - tugmali boshqaruv paneli\n"
    "• /boshlash - kun va soatni tugmalardan tanlab, kanalga rasmli post tashlash (yoki darrov: /boshlash bugun, 20:20)\n"
    "• /randomadmin - raund ishtirokchilaridan birini tanlash\n"
    "• /royxat - raund ishtirokchilari\n"
    "• /toxtatish - raundni yopish\n"
    "• /admins - adminlar ro'yxati\n"
    "• /users - bot foydalanuvchilari soni\n"
    "• /id - ID'ingiz va chat ID"
)
HELP_SUPER = (
    "\n\n👑 <b>Superadmin</b>\n"
    "• /addadmin ID yoki @username - admin tayinlash (yoki odam xabariga javob qilib)\n"
    "• /deladmin ID yoki @username - adminlikdan olish"
)


# ---------------------------------------------------------------------- handlerlar

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)  # guruhdagi buyruqlarga bot javob yozmaydi


@router.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"👤 Sizning ID: <code>{m.from_user.id}</code>\n💬 Chat ID: <code>{m.chat.id}</code>")


DONE_TEXT = (
    "🎉 <b>Tabriklaymiz, {name}!</b>\n"
    "Siz ro'yxatga olindingiz.\n\n"
    "🎙 Speaking mock test shu kanalda bo'lib o'tadi, g'olib ham shu kanalda e'lon qilinadi."
)
ANIM_DELAY = float(os.getenv("ANIM_DELAY", "0.8"))


WAIT_NOTE = "\n\n🕒 Speaking vaqti hali e'lon qilinmagan. E'lon qilinganda shu yerda sizga xabar beraman."


def done_text(name: str) -> str:
    text = DONE_TEXT.format(name=html.escape(name))
    return text if active_session() else text + WAIT_NOTE


def channel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📢 Kanalga o'tish", url=channel_link())]])


ALREADY = "ℹ️ Siz bu raund uchun allaqachon ro'yxatdan o'tgansiz.\n\n"


def final_markup(text: str):
    return channel_kb() if "Tabriklaymiz" in text else None
PENDING_NAME: set[int] = set()  # ism kiritishi kutilayotgan foydalanuvchilar


def name_prompt() -> str:
    return (
        "📝 <b>Ro'yxatdan o'tish uchun ism va familiyangizni yozing.</b>\n"
        "Masalan: <i>Aziz Karimov</i>"
    )


async def is_subscribed(bot: Bot, uid: int) -> bool:
    try:
        mem = await bot.get_chat_member(sub_channel(), uid)
    except Exception as e:  # noqa: BLE001  (bot kanalda admin emas va hokazo: odamni to'sib qo'ymaymiz)
        log.warning("A'zolikni tekshirib bo'lmadi: %s", e)
        return True
    if mem.status in ("left", "kicked"):
        return False
    return getattr(mem, "is_member", True) is not False


SUB_TEXT = (
    "📢 <b>Ro'yxatdan o'tish uchun avval kanalimizga a'zo bo'ling.</b>\n\n"
    "1) «Kanalga a'zo bo'lish» tugmasini bosing\n"
    "2) A'zo bo'lgach, «✅ Tekshirish» tugmasini bosing"
)


def sub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Kanalga a'zo bo'lish", url=channel_link())],
        [InlineKeyboardButton(text="✅ Tekshirish", callback_data="sub")],
    ])


async def sub_gate(m: Message, bot: Bot) -> bool:
    """True: a'zo, davom etish mumkin. False: a'zo emas, ogohlantirish yuborildi."""
    if await is_subscribed(bot, m.from_user.id):
        return True
    PENDING_NAME.discard(m.from_user.id)
    await m.answer(SUB_TEXT, reply_markup=sub_kb(), disable_web_page_preview=True)
    return False


@router.callback_query(F.data == "sub")
async def on_sub_check(cb: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, cb.from_user.id):
        await cb.answer("Hali a'zo bo'lmagansiz. Avval kanalga a'zo bo'ling.", show_alert=True)
        return
    await cb.answer("✅ A'zolik tasdiqlandi")
    if cb.message:
        await cb.message.edit_reply_markup(reply_markup=None)
        text = await start_flow(cb.message, cb.from_user)
        await cb.message.answer(text, reply_markup=final_markup(text), disable_web_page_preview=True)


async def start_flow(m: Message, u: User | None = None) -> str:
    u = u or m.from_user
    upsert_user(u)
    if is_admin(u):
        return "🛡 Siz adminsiz, tanlov ro'yxatiga kirmaysiz.\nBuyruqlar: /help"
    name = find_name(u.id)
    if name:  # bir raundga bir marta
        return ALREADY + done_text(name)
    PENDING_NAME.add(u.id)
    return f"👋 Salom, <b>{html.escape(u.full_name)}</b>!\n\n" + name_prompt()


@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message, bot: Bot):
    if is_admin(m.from_user):
        upsert_user(m.from_user)
        await m.answer(panel_text(), reply_markup=menu_kb(m.from_user))
        return
    upsert_user(m.from_user)
    if not await sub_gate(m, bot):
        return
    text = await start_flow(m)
    await m.answer(text, reply_markup=final_markup(text), disable_web_page_preview=True)


@router.message(Command("info_passer"), F.chat.type == ChatType.PRIVATE)
async def cmd_info(m: Message, bot: Bot):
    if is_admin(m.from_user):
        await m.answer(panel_text(), reply_markup=menu_kb(m.from_user))
        return
    upsert_user(m.from_user)
    if not await sub_gate(m, bot):
        return
    text = await start_flow(m)
    await m.answer(text, reply_markup=final_markup(text), disable_web_page_preview=True)


@router.message(
    F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"),
    F.func(lambda m: m.from_user and m.from_user.id in PENDING_NAME),
)
async def got_name(m: Message, bot: Bot):
    uid = m.from_user.id
    if not await sub_gate(m, bot):
        return
    name = " ".join(m.text.split())
    if not 2 <= len(name) <= 60:
        await m.answer("Ism 2 dan 60 gacha belgi bo'lsin. Qayta yozing ✍️")
        return
    PENDING_NAME.discard(uid)
    if not save_name(m.from_user, name):
        await m.answer(ALREADY + done_text(find_name(uid) or name), reply_markup=channel_kb(), disable_web_page_preview=True)
        return
    await bag_animation(bot, m, name)


async def bag_animation(bot: Bot, m: Message, name: str) -> None:
    """Ism qopchaga tushayotganini xabarni tahrirlab ko'rsatadi, oxirida tabrik + kanal linki."""
    n = html.escape(name)
    frames = [
        f"📝 <b>{n}</b>\n\n⬇️\n🎒",
        f"✨ <b>{n}</b> qopchaga solinmoqda...\n\n📝 ➜ 🎒",
        f"🎲 Qopcha aralashtirilmoqda...\n\n🎒🎲🎒🎲🎒",
        f"✅ <b>{n}</b> qopchaga tushdi! 🎒",
    ]
    msg = await m.answer(frames[0])
    for f in frames[1:]:
        await asyncio.sleep(ANIM_DELAY)
        try:
            await bot.edit_message_text(f, chat_id=m.chat.id, message_id=msg.message_id)
        except Exception:  # noqa: BLE001  (tahrirlash xatosi ro'yxatga olinishga xalaqit bermasin)
            pass
    await asyncio.sleep(ANIM_DELAY)
    try:
        await bot.edit_message_text(
            done_text(name), chat_id=m.chat.id, message_id=msg.message_id,
            reply_markup=channel_kb(), disable_web_page_preview=True,
        )
    except Exception:  # noqa: BLE001
        await m.answer(done_text(name), reply_markup=channel_kb(), disable_web_page_preview=True)


@router.message(Command("help", "qollanma"))
async def cmd_help(m: Message):
    markup = kb([[("🛠 Boshqaruv paneli", "m:menu")]]) if is_admin(m.from_user) else None
    await m.answer(HELP_USER + (HELP_ADMIN if is_admin(m.from_user) else "") + (HELP_SUPER if is_super(m.from_user) else ""), reply_markup=markup)


USER_CMDS = [
    BotCommand(command="start", description="🚀 botni ishga tushirish"),
    BotCommand(command="qollanma", description="👀 qo'llanmani o'qish"),
    BotCommand(command="info_passer", description="🔰 ishtirokchi bo'lish"),
    BotCommand(command="help", description="🫴 yordam"),
]
ADMIN_CMDS = USER_CMDS + [
    BotCommand(command="menu", description="🛠 boshqaruv paneli (tugmalar)"),
    BotCommand(command="boshlash", description="▶️ yangi raund + kanalga post"),
    BotCommand(command="randomadmin", description="🎰 tasodifiy ishtirokchi"),
    BotCommand(command="royxat", description="👥 raund ishtirokchilari"),
    BotCommand(command="toxtatish", description="⏹ raundni yopish"),
    BotCommand(command="users", description="📊 bot foydalanuvchilari soni"),
    BotCommand(command="admins", description="🛡 adminlar ro'yxati"),
]
SUPER_CMDS = ADMIN_CMDS + [
    BotCommand(command="addadmin", description="➕ admin tayinlash"),
    BotCommand(command="deladmin", description="➖ adminni olib tashlash"),
]


async def apply_commands(bot: Bot, uid: int, admin: bool, superadmin: bool = False) -> bool:
    """Foydalanuvchining buyruqlar menyusini yangilaydi. Bot bilan chat ochilmagan bo'lsa False."""
    try:
        scope = BotCommandScopeChat(chat_id=uid)
        if admin:
            await bot.set_my_commands(SUPER_CMDS if superadmin else ADMIN_CMDS, scope=scope)
        else:
            await bot.delete_my_commands(scope=scope)
        return True
    except Exception:  # noqa: BLE001
        return False


def user_label(uid: int) -> str:
    row = db.execute("SELECT full_name, username FROM users WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return f"<code>{uid}</code>"
    extra = f" @{row['username']}" if row["username"] else ""
    return f"{mention(uid, row['full_name'])}{extra} (<code>{uid}</code>)"


def resolve_target(m: Message) -> int | None:
    """Admin buyrug'idagi odamni topadi: javob (reply), ID yoki @username."""
    r = m.reply_to_message
    if r and r.from_user and not r.from_user.is_bot:
        upsert_user(r.from_user)
        return r.from_user.id
    return resolve_arg((m.text or "").partition(" ")[2].strip().split(" ")[0])


def resolve_arg(arg: str) -> int | None:
    if arg.lstrip("-").isdigit():
        return int(arg)
    if arg.startswith("@") and len(arg) > 1:
        row = db.execute("SELECT user_id FROM users WHERE lower(username)=?", (arg[1:].lower(),)).fetchone()
        return row["user_id"] if row else None
    return None


def target_from_message(m: Message) -> int | None:
    """Tugma orqali admin tayinlashda: yo'naltirilgan (forward) xabar, ID yoki @username."""
    origin = getattr(m, "forward_origin", None)
    sender = getattr(origin, "sender_user", None)
    if sender and not sender.is_bot:
        upsert_user(sender)
        return sender.id
    words = (m.text or "").strip().split()
    return resolve_arg(words[0]) if words else None


ADMIN_USAGE = (
    "Kimni tanlash kerak:\n"
    "• <code>/{cmd} 123456789</code> (Telegram ID)\n"
    "• <code>/{cmd} @username</code> (u botga /start bosgan bo'lsa)\n"
    "• yoki uning xabariga <b>javob</b> qilib <code>/{cmd}</code> yozing\n\n"
    "ID'ni odam botga <code>/id</code> yozsa bilib oladi."
)


async def add_admin_core(bot: Bot, actor: User, uid: int) -> str:
    if uid in super_ids():
        return "Bu odam allaqachon superadmin."
    if uid in admin_ids():
        return f"{user_label(uid)} allaqachon admin."
    db.execute("INSERT INTO admins(user_id, added_by, added_at) VALUES(?,?,?)", (uid, actor.id, int(time.time())))
    db.commit()
    reached = await apply_commands(bot, uid, True)
    if reached:
        try:
            await bot.send_message(uid, "🛡 Siz botda <b>admin</b> etib tayinlandingiz.\nBoshqaruv paneli: /menu")
        except Exception:  # noqa: BLE001
            reached = False
    text = f"✅ {user_label(uid)} admin qilindi."
    if not reached:
        text += "\nℹ️ U hali botga /start bosmagan, shuning uchun xabar bormadi. /start bossa, admin paneli ochiladi."
    return text


async def del_admin_core(bot: Bot, uid: int) -> str:
    if uid in super_ids():
        return "Superadminni olib tashlab bo'lmaydi."
    cur = db.execute("DELETE FROM admins WHERE user_id=?", (uid,))
    db.commit()
    if not cur.rowcount:
        return f"{user_label(uid)} admin emas ekan."
    await apply_commands(bot, uid, False)
    return f"➖ {user_label(uid)} adminlikdan olindi."


@router.message(Command("addadmin"))
async def cmd_addadmin(m: Message, bot: Bot):
    if not is_super(m.from_user):
        return
    uid = resolve_target(m)
    if uid is None:
        await m.answer(ADMIN_USAGE.format(cmd="addadmin"))
        return
    await m.answer(await add_admin_core(bot, m.from_user, uid), reply_markup=kb([[("🛡 Adminlar", "m:admins"), ("🏠 Menyu", "m:menu")]]))


@router.message(Command("deladmin"))
async def cmd_deladmin(m: Message, bot: Bot):
    if not is_super(m.from_user):
        return
    uid = resolve_target(m)
    if uid is None:
        await m.answer(ADMIN_USAGE.format(cmd="deladmin"))
        return
    await m.answer(await del_admin_core(bot, uid), reply_markup=kb([[("🛡 Adminlar", "m:admins"), ("🏠 Menyu", "m:menu")]]))


def admins_result(user: User | None):
    sup = sorted(super_ids())
    adm = sorted(admin_ids() - set(sup))
    text = "👑 <b>Superadmin</b>\n" + "\n".join(f"• {user_label(i)}" for i in sup)
    text += "\n\n🛡 <b>Adminlar</b>\n" + ("\n".join(f"• {user_label(i)}" for i in adm) if adm else "Hozircha yo'q")
    rows = [[("➕ Admin qo'shish", "m:add"), ("➖ Admin olish", "m:del")]] if is_super(user) else []
    return text, kb(rows + [[("🏠 Menyu", "m:menu")]])


@router.message(Command("admins"))
async def cmd_admins(m: Message):
    if not is_admin(m.from_user):
        return
    text, markup = admins_result(m.from_user)
    await m.answer(text, reply_markup=markup)


DEFAULT_WHEN = "ertaga, 20:20"
TIMES = ["14:00", "15:00", "16:00", "17:00", "18:00", "19:00", "19:30", "20:00", "20:30", "21:00", "21:30", "22:00"]
PENDING_TEXT: set[int] = set()  # vaqtni qo'lda yozishi kutilayotgan adminlar
CHOSEN: dict[int, str] = {}     # admin tanlagan vaqt (tasdiqlashgacha)


def join_kb() -> InlineKeyboardMarkup:
    """Kanal posti ostidagi tugma: botga olib boradi (izohga emas)."""
    user = STATE.get("bot_username") or os.getenv("BOT_USERNAME") or "Marufxon_randbot"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📝 Ro'yxatdan o'tish", url=f"https://t.me/{user}?start=r")]]
    )


def post_body(when: str) -> str:
    return (
        "📢 <b>Speaking Mock Test</b>\n\n"
        f"🗓 {html.escape(when)}\n\n"
        "🎯 Ishtirokchilar randomly tanlanadi\n\n"
        "✍️ Ro‘yxatdan o‘tish uchun pastdagi tugmani bosing."
    )


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    def button(t: str, d: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=t, url=d[4:]) if d.startswith("URL:") else InlineKeyboardButton(text=t, callback_data=d)

    return InlineKeyboardMarkup(inline_keyboard=[[button(t, d) for t, d in row] for row in rows])


DAY_KB = kb([[("📅 Bugun", "d:bugun"), ("📅 Ertaga", "d:ertaga")], [("✍️ Boshqa kun/vaqt yozaman", "x")], [("❌ Bekor", "no")]])


def time_kb(day: str) -> InlineKeyboardMarkup:
    rows = [[(t, f"t:{day}:{t}") for t in TIMES[i : i + 4]] for i in range(0, len(TIMES), 4)]
    rows.append([("✍️ Boshqa soat yozaman", "x"), ("⬅️ Orqaga", "back")])
    return kb(rows)


async def notify_waiting(bot: Bot, rows, when: str) -> int:
    """Raunddan oldin yozilganlarga speaking e'lon qilinganini bildiradi. Yuborilganlar sonini qaytaradi."""
    ok = 0
    for r in rows:
        text = (
            f"📢 <b>Speaking e'lon qilindi!</b>\n🗓 {html.escape(when)}\n\n"
            f"✅ Siz ro'yxatdasiz: <b>{html.escape(r['name'])}</b>\n"
            "🎙 Mock test kanalda bo'lib o'tadi, g'olib ham shu kanalda e'lon qilinadi."
        )
        try:
            await bot.send_message(r["user_id"], text, reply_markup=channel_kb())
            ok += 1
        except Exception:  # noqa: BLE001  (odam botni bloklagan bo'lishi mumkin)
            pass
        await asyncio.sleep(0.05)
    return ok


async def do_begin(bot: Bot, m: Message, when: str) -> None:
    """Yangi raund ochadi va kanalga rasmli post tashlaydi."""
    post_id, note = None, ""
    channel = os.getenv("CHANNEL_ID")
    if channel:
        try:
            sent = await bot.send_photo(channel, FSInputFile(POST_IMAGE), caption=post_body(when), reply_markup=join_kb())
            post_id = sent.message_id
            note = "📣 Kanalga post tashlandi."
        except Exception as e:  # noqa: BLE001
            note = f"⚠️ Kanalga post tashlab bo'lmadi: {e}\nBot kanalda admin ekanini tekshiring."
    else:
        note = "ℹ️ CHANNEL_ID berilmagan, post tashlanmadi."
    early_rows = waiting_rows()
    early = len(early_rows)
    ends_at = round_ends_at(when)
    start_session(post_id, ends_at)
    extra = f"\n⏱ Raund {fmt_time(ends_at)} da o'zi yopiladi."
    if early:
        sent_ok = await notify_waiting(bot, early_rows, when)
        extra += f"\n👥 Oldindan ro'yxatdan o'tganlar qopchaga solindi: {early} (xabar yuborildi: {sent_ok})"
    await m.answer(
        f"▶️ Yangi raund boshlandi ({html.escape(when)}).\n{note}{extra}\nBotda /start bosib ism kiritganlar ro'yxatga tushadi.",
        reply_markup=kb([[("👥 Ro'yxat", "m:list"), ("🏠 Menyu", "m:menu")]]),
    )


@router.message(Command("boshlash"))
async def cmd_begin(m: Message, bot: Bot):
    if not is_admin(m.from_user):
        return
    when = (m.text or "").partition(" ")[2].strip()
    if when:  # /boshlash bugun, 20:20  - darrov
        await do_begin(bot, m, when)
        return
    PENDING_TEXT.discard(m.from_user.id)
    await m.answer("🗓 Speaking qaysi kuni bo'ladi?", reply_markup=DAY_KB)


async def ask_confirm(msg: Message, admin_id: int, when: str, edit: bool) -> None:
    CHOSEN[admin_id] = when
    text = f"👀 <b>Kanalga shu post tashlanadi:</b>\n\n{post_body(when)}\n\nTasdiqlaysizmi?"
    markup = kb([[("✅ Kanalga tashlash", "ok"), ("❌ Bekor", "no")], [("⬅️ Vaqtni o'zgartirish", "back")]])
    if edit:
        await msg.edit_text(text, reply_markup=markup)
    else:
        await msg.answer(text, reply_markup=markup)


@router.callback_query()
async def on_button(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user) or not cb.message:
        await cb.answer("Faqat admin uchun", show_alert=True)
        return
    uid, data = cb.from_user.id, cb.data or ""
    if data == "no":
        PENDING_TEXT.discard(uid)
        CHOSEN.pop(uid, None)
        await cb.message.edit_text("Bekor qilindi.", reply_markup=kb([[("🏠 Menyu", "m:menu")]]))
    elif data == "back":
        PENDING_TEXT.discard(uid)
        await cb.message.edit_text("🗓 Speaking qaysi kuni bo'ladi?", reply_markup=DAY_KB)
    elif data.startswith("d:"):
        day = data[2:]
        await cb.message.edit_text(f"⏰ Soat nechada? ({day})", reply_markup=time_kb(day))
    elif data.startswith("t:"):
        _, day, hh, mm = data.split(":")
        await ask_confirm(cb.message, uid, f"{day}, {hh}:{mm}", edit=True)
    elif data == "x":
        PENDING_TEXT.add(uid)
        await cb.message.edit_text(
            "✍️ Vaqtni yozib yuboring. Masalan:\n<code>bugun, 20:20</code>\n<code>25-dekabr, 19:00</code>"
        )
    elif data.startswith("m:"):
        await menu_action(cb, bot, data[2:])
    elif data == "ok":
        when = CHOSEN.pop(uid, None)
        if not when:
            await cb.message.edit_text("Vaqt topilmadi, /boshlash ni qayta bosing.")
        else:
            await cb.message.edit_reply_markup(reply_markup=None)
            await do_begin(bot, cb.message, when)
    await cb.answer()


@router.message(F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"), F.func(lambda m: m.from_user and m.from_user.id in PENDING_TEXT))
async def custom_when(m: Message):
    PENDING_TEXT.discard(m.from_user.id)
    await ask_confirm(m, m.from_user.id, m.text.strip()[:100], edit=False)


def pick_result():
    s = active_session()
    if not s:
        return "Faol raund yo'q. Avval raundni boshlang.", kb([[("▶️ Raund boshlash", "m:begin")], [("🏠 Menyu", "m:menu")]])
    chosen, left, reset, total = pick_random(s["id"], admin_ids())
    if not chosen:
        return "Hozircha hech kim yozmadi - tanlash uchun ishtirokchi yo'q.", kb([[("🏠 Menyu", "m:menu")]])
    text = f"🎰 <b>Tanlangan ishtirokchi:</b> {mention(chosen['user_id'], chosen['full_name'])}"
    if chosen["username"]:
        text += f" (@{chosen['username']})"
    text += f"\n\n👥 Ro'yxatda: {total} · tanlanmaganlar: {left}"
    if reset:
        text += "\n🔄 Hamma tanlab bo'lindi, aylana qaytadan boshlandi."
    return text, kb([[("🎰 Yana tanlash", "m:pick")], [("👥 Ro'yxat", "m:list"), ("🏠 Menyu", "m:menu")]])


def list_result():
    s = active_session()
    home = kb([[("🏠 Menyu", "m:menu")]])
    if not s:
        w = waiting_rows()
        start = [("▶️ Raund boshlash", "m:begin")]
        if not w:
            return "Faol raund yo'q.", kb([start, [("🏠 Menyu", "m:menu")]])
        lines = [f"{i}. {html.escape(r['name'])}" for i, r in enumerate(w, 1)]
        text = (
            f"🕒 <b>Oldindan ro'yxatdan o'tganlar ({len(w)})</b>\n"
            "Raund hali ochilmagan. Raund boshlanganda ular qopchaga tushadi va ularga xabar boradi.\n\n" + "\n".join(lines)
        )
        return text, kb([start, [("🗑 Bittasini o'chirish", "m:kick"), ("🧹 Hammasini tozalash", "m:clearwait")], [("🏠 Menyu", "m:menu")]])
    rows = [p for p in participants(s["id"]) if p["user_id"] not in admin_ids()]
    if not rows:
        return "Hozircha hech kim yozmadi.", home
    lines = [
        f"{i}. {'✅' if p['picked'] else '▫️'} {html.escape(p['full_name'])} "
        f"{'💬' if p['source'] == 'comment' else '🤖'}"
        for i, p in enumerate(rows, 1)
    ]
    text = f"👥 <b>Raund ishtirokchilari ({len(rows)})</b>\n✅ tanlangan · 💬 izoh · 🤖 bot\n\n" + "\n".join(lines)
    return text, kb([[("🎰 G'olibni tanlash", "m:pick")], [("🗑 Ishtirokchini o'chirish", "m:kick")], [("🏠 Menyu", "m:menu")]])


def current_people() -> list[tuple[int, str]]:
    """Faol raund ishtirokchilari, raund yo'q bo'lsa kutayotganlar."""
    s = active_session()
    if s:
        return [(p["user_id"], p["full_name"]) for p in participants(s["id"]) if p["user_id"] not in admin_ids()]
    return [(r["user_id"], r["name"]) for r in waiting_rows()]


def remove_person(uid: int) -> str | None:
    """Odamni joriy ro'yxatdan o'chiradi. Ismini qaytaradi (topilmasa None)."""
    name = dict(current_people()).get(uid)
    if name is None:
        return None
    s = active_session()
    if s:
        db.execute("DELETE FROM picks WHERE session_id=? AND user_id=?", (s["id"], uid))
        db.execute("DELETE FROM activity WHERE session_id=? AND user_id=?", (s["id"], uid))
    else:
        db.execute("DELETE FROM waiting WHERE user_id=?", (uid,))
    db.commit()
    return name


def kick_kb() -> InlineKeyboardMarkup:
    rows = [[(f"🗑 {name[:40]}", f"m:kk:{uid}")] for uid, name in current_people()[:90]]
    return kb(rows + [[("⬅️ Orqaga", "m:list")]])


def stop_result():
    text = "⏹ Raund yopildi." if end_session() else "Faol raund yo'q."
    return text, kb([[("▶️ Yangi raund", "m:begin")], [("🏠 Menyu", "m:menu")]])


@router.message(Command("randomadmin"))
async def cmd_random(m: Message):
    if is_admin(m.from_user):
        text, markup = pick_result()
        await m.answer(text, reply_markup=markup)


@router.message(Command("royxat"))
async def cmd_list(m: Message):
    if is_admin(m.from_user):
        text, markup = list_result()
        await m.answer(text, reply_markup=markup)


@router.message(Command("toxtatish"))
async def cmd_stop(m: Message):
    if is_admin(m.from_user):
        text, markup = stop_result()
        await m.answer(text, reply_markup=markup)


def users_result():
    ids = admin_ids()
    total = [r for r in db.execute("SELECT user_id FROM users").fetchall() if r["user_id"] not in ids]
    s = active_session()
    inround = len([p for p in participants(s["id"]) if p["user_id"] not in ids]) if s else 0
    text = (
        "📊 <b>Bot foydalanuvchilari</b>\n\n"
        f"👤 Jami (/start bosganlar): <b>{len(total)}</b>\n"
        f"🟢 Joriy raundda: <b>{inround}</b>\n"
        f"🕒 Oldindan yozilganlar: <b>{waiting_count()}</b>"
    )
    return text, kb([[("🏠 Menyu", "m:menu")]])


@router.message(Command("users", "foydalanuvchilar"))
async def cmd_users(m: Message):
    if is_admin(m.from_user):
        await m.answer(users_result()[0])


@router.message(Command("menu", "panel"))
async def cmd_menu(m: Message):
    if is_admin(m.from_user):
        await m.answer(panel_text(), reply_markup=menu_kb(m.from_user))


# ---- boshqaruv paneli (inline tugmalar)


def menu_kb(user: User | None) -> InlineKeyboardMarkup:
    rows = [
        [("▶️ Raund boshlash", "m:begin"), ("🎰 G'olibni tanlash", "m:pick")],
        [("👥 Ro'yxat", "m:list"), ("⏹ Raundni yopish", "m:stop")],
        [("🛡 Adminlar", "m:admins"), ("📊 Foydalanuvchilar", "m:users")],
        [("📖 Qo'llanma", "m:help")],
    ]
    if is_super(user):
        rows.append([("➕ Admin qo'shish", "m:add"), ("➖ Admin olish", "m:del")])
    return kb(rows)


def panel_text() -> str:
    s = active_session()
    if s:
        n = len([p for p in participants(s["id"]) if p["user_id"] not in admin_ids()])
        state = f"🟢 Raund ochiq · ro'yxatda: <b>{n}</b>\n⏱ O'zi yopiladi: {fmt_time(s['ends_at'] or s['started_at'] + FALLBACK_HOURS * 3600)}"
    else:
        w = waiting_count()
        state = "⚪️ Raund yo'q" + (f" · oldindan yozilganlar: <b>{w}</b>" if w else "")
    return f"🛠 <b>Boshqaruv paneli</b>\n\n{state}\n\nKerakli tugmani bosing. Adminlar tanlov ro'yxatiga kirmaydi."


PENDING_ADD: set[int] = set()  # admin tayinlash uchun odam kutilayotgan superadminlar


async def respond(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
    """Eski xabardan tugmalarni olib, natijani yangi xabar qilib yuboradi (tarix saqlanadi)."""
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
    await cb.message.answer(text, reply_markup=markup)


async def menu_action(cb: CallbackQuery, bot: Bot, act: str) -> None:
    u = cb.from_user
    PENDING_TEXT.discard(u.id)
    PENDING_ADD.discard(u.id)
    if act == "menu":
        await respond(cb, panel_text(), menu_kb(u))
    elif act == "begin":
        await cb.message.edit_text("🗓 Speaking qaysi kuni bo'ladi?", reply_markup=DAY_KB)
    elif act == "pick":
        await respond(cb, *pick_result())
    elif act == "list":
        await respond(cb, *list_result())
    elif act == "users":
        await respond(cb, *users_result())
    elif act == "kick":
        if not current_people():
            await cb.answer("Ro'yxat bo'sh", show_alert=True)
            return
        await cb.message.edit_text("🗑 Kimni ro'yxatdan o'chiramiz?", reply_markup=kick_kb())
    elif act.startswith("kk:"):
        uid = int(act[3:])
        name = dict(current_people()).get(uid)
        if name is None:
            await cb.answer("Bu odam ro'yxatda yo'q", show_alert=True)
            return
        await cb.message.edit_text(
            f"<b>{html.escape(name)}</b> ro'yxatdan o'chirilsinmi? U keyin ismini qayta yozib kirishi mumkin.",
            reply_markup=kb([[("✅ Ha, o'chirilsin", f"m:kky:{uid}"), ("❌ Yo'q", "m:kick")]]),
        )
    elif act.startswith("kky:"):
        name = remove_person(int(act[4:]))
        text = f"🗑 <b>{html.escape(name)}</b> ro'yxatdan o'chirildi." if name else "Bu odam ro'yxatda yo'q."
        await respond(cb, text, kb([[("👥 Ro'yxat", "m:list"), ("🏠 Menyu", "m:menu")]]))
    elif act == "clearwait":
        n = waiting_count()
        if not n:
            await cb.answer("Ro'yxat bo'sh", show_alert=True)
            return
        await cb.message.edit_text(
            f"🧹 Oldindan yozilgan {n} kishining ismi o'chiriladi. Ular keyingi raundga tushmaydi. Davom etamizmi?",
            reply_markup=kb([[("✅ Ha, tozalansin", "m:clearwaity"), ("❌ Yo'q", "m:list")]]),
        )
    elif act == "clearwaity":
        n = clear_waiting()
        await respond(cb, f"🧹 {n} ta oldindan yozilgan ism o'chirildi.", kb([[("🏠 Menyu", "m:menu")]]))
    elif act == "stop":
        await respond(cb, *stop_result())
    elif act == "admins":
        await respond(cb, *admins_result(u))
    elif act == "help":
        await respond(cb, HELP_USER + HELP_ADMIN + (HELP_SUPER if is_super(u) else ""), kb([[("🏠 Menyu", "m:menu")]]))
    elif act in ("add", "del", "") or act.startswith(("rm:", "rmy:")):
        if not is_super(u):
            await cb.answer("Faqat superadmin uchun", show_alert=True)
            return
        if act == "add":
            PENDING_ADD.add(u.id)
            await cb.message.edit_text(
                "➕ <b>Admin tayinlash</b>\n\nOdamning <b>ID raqamini</b> yoki <b>@username</b> ini yozing, "
                "yoki uning biror xabarini shu yerga <b>yo'naltiring</b> (forward).\n\n"
                "ID ni odam botga /start bosib, keyin <code>/id</code> yozsa bilib oladi.",
                reply_markup=kb([[("❌ Bekor", "m:menu")]]),
            )
        elif act == "del":
            adm = sorted(admin_ids() - super_ids())
            if not adm:
                await cb.message.edit_text("Olinadigan admin yo'q.", reply_markup=kb([[("🏠 Menyu", "m:menu")]]))
            else:
                rows = [[(f"➖ {user_name(i)}", f"m:rm:{i}")] for i in adm] + [[("⬅️ Orqaga", "m:menu")]]
                await cb.message.edit_text("➖ Kimni adminlikdan olamiz?", reply_markup=kb(rows))
        elif act.startswith("rm:"):
            uid = int(act[3:])
            await cb.message.edit_text(
                f"{user_label(uid)}ni adminlikdan olasizmi?",
                reply_markup=kb([[("✅ Ha, olinsin", f"m:rmy:{uid}"), ("❌ Yo'q", "m:del")]]),
            )
        elif act.startswith("rmy:"):
            text = await del_admin_core(bot, int(act[4:]))
            await respond(cb, text, kb([[("🛡 Adminlar", "m:admins"), ("🏠 Menyu", "m:menu")]]))


def user_name(uid: int) -> str:
    row = db.execute("SELECT full_name FROM users WHERE user_id=?", (uid,)).fetchone()
    return (row["full_name"] if row else str(uid))[:30]


@router.message(
    F.chat.type == ChatType.PRIVATE,
    F.func(lambda m: m.from_user and m.from_user.id in PENDING_ADD and not (m.text or "").startswith("/")),
)
async def add_target(m: Message, bot: Bot):
    if not is_super(m.from_user):
        PENDING_ADD.discard(m.from_user.id)
        return
    uid = target_from_message(m)
    if uid is None:
        await m.answer(
            "Odamni topa olmadim. ID raqamini yozing, yoki uning xabarini yo'naltiring. "
            "@username faqat u botga /start bosgan bo'lsa ishlaydi.",
            reply_markup=kb([[("❌ Bekor", "m:menu")]]),
        )
        return
    PENDING_ADD.discard(m.from_user.id)
    await m.answer(await add_admin_core(bot, m.from_user, uid), reply_markup=kb([[("🛡 Adminlar", "m:admins"), ("🏠 Menyu", "m:menu")]]))


# ---- faol raundda yozganlarni hisobga olish (buyruqlardan keyin ro'yxatdan o'tgan)


@router.message(F.chat.type == ChatType.PRIVATE)
async def private_any(m: Message, bot: Bot):
    if not m.from_user or is_admin(m.from_user):
        return
    upsert_user(m.from_user)
    if not await sub_gate(m, bot):
        return
    name = find_name(m.from_user.id)
    if name:
        await m.answer(ALREADY + done_text(name), reply_markup=channel_kb(), disable_web_page_preview=True)
        return
    PENDING_NAME.add(m.from_user.id)
    await m.answer(name_prompt())


@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def discussion_any(m: Message):
    return  # ro'yxatga faqat botda /start orqali o'tiladi, izohlar hisobga olinmaydi
    u = m.from_user
    if not u or u.is_bot or u.id in SERVICE_IDS or m.sender_chat or is_admin(u):
        return
    s = active_session()
    if s:
        record_activity(s["id"], u, "comment")


# ------------------------------------------------------------------------ ishga tushirish


async def setup(bot: Bot) -> None:
    me = await bot.get_me()
    STATE["bot_username"] = me.username
    chat_id = os.getenv("DISCUSSION_CHAT_ID")
    if chat_id:
        STATE["discussion_id"] = int(chat_id)
    elif os.getenv("CHANNEL_ID"):
        try:
            STATE["discussion_id"] = (await bot.get_chat(os.getenv("CHANNEL_ID"))).linked_chat_id
        except Exception as e:  # noqa: BLE001
            log.warning("Muhokama guruhini aniqlab bo'lmadi: %s", e)
    log.info("Bot @%s | muhokama guruhi: %s | adminlar: %s", me.username, STATE["discussion_id"], admin_ids())

    await bot.set_my_commands(USER_CMDS)
    for aid in admin_ids():
        await apply_commands(bot, aid, True, aid in super_ids())


async def run_webhook(bot: Bot, dp: Dispatcher, base_url: str) -> None:
    """Render uchun: Telegram yangilanishlarni HTTPS orqali yuboradi. '/' - UptimeRobot uchun."""
    import hashlib

    from aiohttp import web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

    secret = os.getenv("WEBHOOK_SECRET") or hashlib.sha256(bot.token.encode()).hexdigest()[:48]
    app = web.Application()
    app.router.add_get("/", lambda _r: web.Response(text="ok"))
    SimpleRequestHandler(dp, bot, secret_token=secret).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    await bot.set_webhook(
        base_url.rstrip("/") + "/webhook", secret_token=secret, allowed_updates=ALLOWED_UPDATES
    )
    log.info("Webhook rejimi: %s/webhook", base_url.rstrip("/"))
    await asyncio.Event().wait()


ALLOWED_UPDATES = ["message", "callback_query"]


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN topilmadi (.env faylga yozing).")
    init_db()
    log.info("Baza: %s", "Postgres (DATABASE_URL)" if db.pg else f"SQLite ({db.path})")
    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await setup(bot)
    base_url = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if base_url:
        await run_webhook(bot, dp, base_url)
    else:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=ALLOWED_UPDATES)


if __name__ == "__main__":
    asyncio.run(main())
