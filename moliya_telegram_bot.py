"""
Telegram shaxsiy moliya boti
- Har bir foydalanuvchining kirimlari, chiqimlari va qarzlari alohida saqlanadi.
- Oylik va kunlik hisobotlar, qoldiq hisobi.
- Olingan va berilgan qarzlar; yozuvlarni tugmalar bilan qo'shish va o'chirish.
- Muddati kelgan qarzlar haqida kuniga bir martadan eslatma.

O'rnatish:
    pip install "python-telegram-bot[job-queue]>=21,<23"

Ishga tushirish (Linux/macOS):
    export BOT_TOKEN="BotFather_TOKEN"
    python bot.py

Windows PowerShell:
    $env:BOT_TOKEN="BotFather_TOKEN"
    python bot.py

Tokenni kod ichiga yozmang va hech kimga yubormang.
"""

import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# -------------------- SOZLAMALAR --------------------

TOKEN = os.getenv("BOT_TOKEN", "").strip()
TZ = ZoneInfo("Asia/Tashkent")
# Railway'da volume ulangan bo'lsa, baza o'sha yerda saqlanadi va deploydan keyin o'chmaydi.
DB_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or Path(__file__).parent)
DB_PATH = DB_DIR / "bot_multi.db"
MAX_AMOUNT = 10**15
MESSAGE_LIMIT = 4000
DB_LOCK = RLock()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("moliya_bot")
# httpx INFO darajasida so'rov URL'ini (ichida bot tokeni bor) logga yozadi.
logging.getLogger("httpx").setLevel(logging.WARNING)

CATS = {
    "Transport": ("taksi", "benzin", "metro", "avtobus", "yandex", "yo'l", "yol"),
    "Oziq-ovqat": ("non", "go'sht", "gosht", "ovqat", "bozor", "kafe", "choy", "tushlik"),
    "Kommunal": ("svet", "elektr", "gaz", "suv", "internet", "telefon"),
    "Kiyim": ("ko'ylak", "koylak", "shim", "kiyim", "oyoq kiyim"),
    "Salomatlik": ("dori", "shifokor", "doktor", "apteka", "kasalxona"),
}

# Yilsiz sanada oy ikki xonali (05.01), aks holda "1.5 mln" sana deb olinadi.
DATE_RE = re.compile(
    r"(?<![\d.,])(\d{1,2})\.(?:(\d{1,2})\.(\d{4})|(\d{2}))"
    r"(?![.,]?\d)(?!\s*(?:ming|mln|million|milliard|mlrd|k\b))",
    re.IGNORECASE,
)
AMOUNT_RE = re.compile(
    r"(?<![\w.,])"
    r"(\d{1,3}(?:[ ]\d{3})+(?:[,.]\d+)?|\d+(?:[,.]\d+)*)"
    r"(?:\s*(ming|mln|million|milliard|mlrd|k(?![a-z]))[a-z']*|(?=so'm|som|sum)|\b)",
    re.IGNORECASE,
)
# "2 ta non 5000" dagi 2 summa emas, miqdor.
QUANTITY_RE = re.compile(r"\s*(?:ta|dona|kg|litr|l)\b")


PAGE_SIZE = 8

MENU_TITLE = "Kerakli bo'limni tanlang:"
BTN_MENU = "🏠 Menyu"
# Pastda doim turadigan bitta tugma: bo'limlar ro'yxatini qayta ochadi.
HOME_KEYBOARD = ReplyKeyboardMarkup([[BTN_MENU]], resize_keyboard=True)
# Oldingi versiyaning tugmalari foydalanuvchi ekranida qolgan bo'lishi mumkin.
OLD_BUTTONS = {
    "➕ Tushum", "➖ Chiqim", "📥 Qarz oldim", "📤 Qarz berdim", "📊 Hisobot",
    "🗓 Bugun", "🤝 Qarzlar", "🗑 Tarix / o'chirish", "❌ Bekor qilish",
}

MENU = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("➕ Kirim", callback_data="menu:tushum"),
        InlineKeyboardButton("➖ Chiqim", callback_data="menu:chiqim"),
    ],
    [
        InlineKeyboardButton("📥 Qarz olindi", callback_data="menu:olindi"),
        InlineKeyboardButton("📤 Qarz berildi", callback_data="menu:berildi"),
    ],
    [
        InlineKeyboardButton("🗓 Kunlik hisobot", callback_data="menu:kunlik"),
        InlineKeyboardButton("📊 Oylik hisobot", callback_data="menu:oylik"),
    ],
    [
        InlineKeyboardButton("🤝 Qarzlar", callback_data="menu:qarzlar"),
        InlineKeyboardButton("🗑 Tarix / o'chirish", callback_data="menu:tarix"),
    ],
])
CANCEL_MENU = InlineKeyboardMarkup(
    [[InlineKeyboardButton("❌ Bekor qilish", callback_data="menu:bekor")]]
)

# Tugma bosilgandan keyin bot nimani kutayotgani.
PROMPTS = {
    "tushum": "➕ Kirim summasi va izohini yozing.\nNamuna: oylik 5 mln",
    "chiqim": "➖ Chiqim summasi va izohini yozing.\nNamuna: taksi 20 ming",
    "olindi": "📥 Kimdan, qancha qarz oldingiz? Muddati bo'lsa qo'shing.\nNamuna: Ali 200 ming 05.01",
    "berildi": "📤 Kimga, qancha qarz berdingiz? Muddati bo'lsa qo'shing.\nNamuna: Vali 1.5 mln ertaga",
}
DEBT_LABELS = {"olindi": "📥 Qarz olindi", "berildi": "📤 Qarz berildi", None: "❔ Turi belgilanmagan"}
KIND_ICONS = {"tushum": "➕", "chiqim": "➖"}


# -------------------- UMUMIY YORDAMCHILAR --------------------

def now_local() -> datetime:
    return datetime.now(TZ)


def clean(value: str) -> str:
    value = value.lower().replace("’", "'").replace("‘", "'").replace("ʻ", "'").replace("ʼ", "'").replace("`", "'")
    return re.sub(r"\s+", " ", value).strip()


def fmt(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " so'm"


def find_amount(value: str):
    """Summa bo'lishi mumkin bo'lgan raqamni tanlaydi."""
    matches = list(AMOUNT_RE.finditer(value))
    for match in matches:
        if match.group(2):
            return match
    for match in matches:
        if not QUANTITY_RE.match(value, match.end()):
            return match
    return None


def parse_amount(text: str):
    """Matndan summani so'mda ajratadi: 20 ming, 1.5 mln, 200 000, 150,000."""
    match = find_amount(clean(text))
    if not match:
        return None

    raw = match.group(1).replace(" ", "")
    unit = (match.group(2) or "").lower()

    # Birliksiz 150,000 yoki 1.500.000 da nuqta/vergul minglik ajratgich.
    if not unit and re.fullmatch(r"\d{1,3}(?:([.,])\d{3})(?:\1\d{3})*", raw):
        raw = re.sub(r"[.,]", "", raw)

    try:
        number = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return None

    multiplier = {
        "ming": 1_000,
        "k": 1_000,
        "mln": 1_000_000,
        "million": 1_000_000,
        "milliard": 1_000_000_000,
        "mlrd": 1_000_000_000,
    }.get(unit, 1)

    result = int(number * multiplier)
    return result if 0 < result <= MAX_AMOUNT else None


def parse_date(text: str):
    """Bugun, ertaga, 05.01 yoki 05.01.2027 sanalarini taniydi."""
    value = clean(text)
    today = now_local().date()

    if re.search(r"\bbugun\b", value):
        return today
    if re.search(r"\bertaga\b", value):
        return today + timedelta(days=1)
    if re.search(r"\bindin\b", value):
        return today + timedelta(days=2)

    match = DATE_RE.search(value)
    if not match:
        return None

    day = int(match.group(1))
    month = int(match.group(2) or match.group(4))
    year_text = match.group(3)

    try:
        year = int(year_text) if year_text else today.year
        parsed = date(year, month, day)
        if not year_text and parsed < today:
            parsed = date(year + 1, month, day)
        return parsed
    except ValueError:
        return None


def category(text: str) -> str:
    value = clean(text)
    for cat, keywords in CATS.items():
        for keyword in keywords:
            if re.search(r"(?<!\w)" + re.escape(keyword) + r"(?!\w)", value):
                return cat
    return "Boshqa"


def remove_date_from_text(text: str) -> str:
    value = DATE_RE.sub(" ", text)
    value = re.sub(r"\b(bugun|ertaga|indin)\b", " ", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value).strip()


# -------------------- BAZA --------------------

@contextmanager
def get_db():
    """Tranzaksiya yakunida ulanishni yopadi (sqlite3 buni o'zi qilmaydi)."""
    connection = sqlite3.connect(DB_PATH, timeout=20)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    with DB_LOCK, get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exp (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                cat TEXT NOT NULL,
                note TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS debt (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                who TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                due TEXT,
                paid INTEGER NOT NULL DEFAULT 0,
                last_reminded TEXT
            )
        """)

        # Avvalgi bot_multi.db bazasi bo'lsa, yangi ustunni xavfsiz qo'shamiz.
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(debt)").fetchall()
        }
        if "last_reminded" not in columns:
            conn.execute("ALTER TABLE debt ADD COLUMN last_reminded TEXT")
        # Eski qarzlarda yo'nalish noma'lum (NULL), foydalanuvchi tugma bilan belgilaydi.
        if "direction" not in columns:
            conn.execute("ALTER TABLE debt ADD COLUMN direction TEXT")

        # Eski yozuvlarning hammasi chiqim.
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(exp)").fetchall()
        }
        if "kind" not in columns:
            conn.execute("ALTER TABLE exp ADD COLUMN kind TEXT NOT NULL DEFAULT 'chiqim'")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_user_ts ON exp(user_id, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_debt_user_paid ON debt(user_id, paid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_debt_due ON debt(paid, due)")


# -------------------- MATN VA TUGMALARNI YASASH --------------------

def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def day(value: str) -> str:
    return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")


def short(value: str) -> str:
    return value if len(value) <= 100 else value[:99] + "…"


def entry_text(row) -> str:
    extra = f" ({row['cat']})" if row["kind"] == "chiqim" else ""
    return f"{KIND_ICONS[row['kind']]} {fmt(row['amount'])}{extra}\n{short(row['note'])} · {day(row['ts'])}"


def entry_buttons(row) -> InlineKeyboardMarkup:
    other = "Chiqimga" if row["kind"] == "tushum" else "Kirimga"
    return InlineKeyboardMarkup([[
        button(f"🔁 {other} o'tkazish", f"swap:{row['id']}"),
        button("🗑 O'chirish", f"del:e:{row['id']}"),
    ]])


def debt_text(row) -> str:
    due = day(row["due"]) if row["due"] else "belgilanmagan"
    closed = "\n✅ Yopilgan" if row["paid"] else ""
    return (
        f"{DEBT_LABELS[row['direction']]}\n"
        f"Kim: {short(row['who'])}\n"
        f"Summa: {fmt(row['amount'])}\n"
        f"Muddat: {due}{closed}"
    )


def debt_buttons(row) -> InlineKeyboardMarkup:
    debt_id = row["id"]
    delete = button("🗑 O'chirish", f"del:d:{debt_id}")
    if row["paid"]:
        return InlineKeyboardMarkup([[button("↩️ Qayta ochish", f"open:{debt_id}"), delete]])
    keys = []
    if row["direction"] is None:
        keys.append([
            button("📥 Men oldim", f"dir:olindi:{debt_id}"),
            button("📤 Men berdim", f"dir:berildi:{debt_id}"),
        ])
    keys.append([button("✅ Yopildi", f"pay:{debt_id}"), delete])
    return InlineKeyboardMarkup(keys)


def find_row(table: str, row_id: int, user_id: int):
    """Faqat shu foydalanuvchining yozuvini qaytaradi."""
    with DB_LOCK, get_db() as conn:
        return conn.execute(
            f"SELECT * FROM {table} WHERE id=? AND user_id=?", (row_id, user_id)
        ).fetchone()


def page_of(table: str, where: str, order: str, user_id: int, page: int):
    with DB_LOCK, get_db() as conn:
        count = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {where}", (user_id,)
        ).fetchone()[0]
        pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (user_id, PAGE_SIZE, page * PAGE_SIZE),
        ).fetchall()
    return rows, page, pages


def nav_row(prefix: str, page: int, pages: int) -> list:
    row = []
    if page > 0:
        row.append(button("◀️ Oldingi", f"{prefix}:{page - 1}"))
    if page < pages - 1:
        row.append(button("Keyingi ▶️", f"{prefix}:{page + 1}"))
    return row


def history_view(user_id: int, page: int = 0):
    rows, page, pages = page_of("exp", "user_id=?", "ts DESC, id DESC", user_id, page)
    if not rows:
        return "Hali kirim yoki chiqim yozilmagan.", None
    lines = [f"📜 Tarix ({page + 1}/{pages})", "O'chirish uchun raqamni bosing.\n"]
    numbers = []
    for number, row in enumerate(rows, 1):
        lines.append(f"{number}. {entry_text(row)}")
        numbers.append(button(str(number), f"show:e:{row['id']}"))
    keys = [numbers[i:i + 4] for i in range(0, len(numbers), 4)]
    keys.append(nav_row("hist", page, pages))
    return "\n".join(lines), InlineKeyboardMarkup([k for k in keys if k])


def debts_view(user_id: int, page: int = 0):
    rows, page, pages = page_of(
        "debt", "user_id=? AND paid=0",
        "CASE WHEN due IS NULL THEN 1 ELSE 0 END, due, id", user_id, page,
    )
    if not rows:
        return "🎉 Yopilmagan qarzlar yo'q.", None
    with DB_LOCK, get_db() as conn:
        totals = dict(conn.execute(
            "SELECT direction, SUM(amount) FROM debt WHERE user_id=? AND paid=0 GROUP BY direction",
            (user_id,),
        ).fetchall())
    lines = [f"🤝 Yopilmagan qarzlar ({page + 1}/{pages})\n"]
    numbers = []
    for number, row in enumerate(rows, 1):
        due = day(row["due"]) if row["due"] else "muddatsiz"
        lines.append(
            f"{number}. {DEBT_LABELS[row['direction']]}: {short(row['who'])}\n"
            f"    {fmt(row['amount'])} · {due}"
        )
        numbers.append(button(str(number), f"show:d:{row['id']}"))
    lines.append(f"\n📥 Men qaytarishim kerak: {fmt(totals.get('olindi', 0))}")
    lines.append(f"📤 Menga qaytarishlari kerak: {fmt(totals.get('berildi', 0))}")
    if totals.get(None):
        lines.append(f"❔ Turi belgilanmagan: {fmt(totals[None])}")
    lines.append("\nYopish yoki o'chirish uchun raqamni bosing.")
    keys = [numbers[i:i + 4] for i in range(0, len(numbers), 4)]
    keys.append(nav_row("debts", page, pages))
    return "\n".join(lines), InlineKeyboardMarkup([k for k in keys if k])


def report_text(user_id: int) -> str:
    month = now_local().strftime("%Y-%m")
    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            """
            SELECT kind, cat, SUM(amount) AS total FROM exp
            WHERE user_id=? AND ts LIKE ?
            GROUP BY kind, cat ORDER BY total DESC
            """,
            (user_id, month + "%"),
        ).fetchall()
        everything = dict(conn.execute(
            "SELECT kind, SUM(amount) FROM exp WHERE user_id=? GROUP BY kind", (user_id,)
        ).fetchall())
        debts = dict(conn.execute(
            "SELECT direction, SUM(amount) FROM debt WHERE user_id=? AND paid=0 GROUP BY direction",
            (user_id,),
        ).fetchall())

    income = sum(row["total"] for row in rows if row["kind"] == "tushum")
    expenses = [row for row in rows if row["kind"] == "chiqim"]
    expense = sum(row["total"] for row in expenses)
    borrowed, lent = debts.get("olindi", 0), debts.get("berildi", 0)
    balance = everything.get("tushum", 0) - everything.get("chiqim", 0)

    lines = [
        f"📊 {now_local().strftime('%m.%Y')} oyi hisoboti\n",
        f"➕ Kirim: {fmt(income)}",
        f"➖ Chiqim: {fmt(expense)}",
        f"🧮 Oy farqi: {fmt(income - expense)}",
    ]
    if expenses:
        lines.append("\nChiqim turlari:")
        lines.extend(f"• {row['cat']}: {fmt(row['total'])}" for row in expenses)
    lines.append(f"\n📥 Men qarzman: {fmt(borrowed)}")
    lines.append(f"📤 Menga qarz: {fmt(lent)}")
    if debts.get(None):
        lines.append(f"❔ Turi belgilanmagan qarz: {fmt(debts[None])} (hisobga qo'shilmagan)")
    # Olingan qarz qo'ldagi pulni ko'paytiradi, berilgani kamaytiradi.
    lines.append(f"\n💰 Qo'lda bo'lishi kerak (butun davr): {fmt(balance + borrowed - lent)}")
    return "\n".join(lines)


def today_text(user_id: int) -> str:
    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM exp WHERE user_id=? AND substr(ts,1,10)=? ORDER BY ts DESC",
            (user_id, now_local().date().isoformat()),
        ).fetchall()
    if not rows:
        return "Bugun kirim yoki chiqim yozilmagan."
    lines = [f"🗓 Kunlik hisobot: {now_local().strftime('%d.%m.%Y')}"]
    for kind, title in (("tushum", "➕ Kirimlar"), ("chiqim", "➖ Chiqimlar")):
        items = [row for row in rows if row["kind"] == kind]
        if not items:
            continue
        lines.append(f"\n{title}:")
        lines.extend(f"• {short(row['note'])} — {fmt(row['amount'])}" for row in items)
        lines.append(f"Jami: {fmt(sum(row['amount'] for row in items))}")
    totals = {kind: sum(r["amount"] for r in rows if r["kind"] == kind) for kind in ("tushum", "chiqim")}
    lines.append(f"\n🧮 Kun farqi: {fmt(totals['tushum'] - totals['chiqim'])}")
    return "\n".join(lines)


# -------------------- TELEGRAM HANDLERLARI --------------------

async def reply_long(update: Update, text: str):
    """Telegram 4096 belgidan uzun xabarni qabul qilmaydi, bo'lib yuboramiz."""
    chunk = ""
    for line in text.split("\n"):
        line = line[:MESSAGE_LIMIT]
        if chunk and len(chunk) + len(line) + 1 > MESSAGE_LIMIT:
            await update.effective_message.reply_text(chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        await update.effective_message.reply_text(chunk)


async def show_menu(update: Update):
    await update.effective_message.reply_text(MENU_TITLE, reply_markup=MENU)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("mode", None)
    message = (
        "Assalomu alaykum! 👋\n"
        "Men kirim, chiqim va qarzlaringizni hisoblab boraman.\n\n"
        "Bo'limni tanlab, summani yozing.\n"
        "Bo'lim tanlamasdan yozsangiz chiqim hisoblanadi: taksi 20 ming\n"
        "Qarzni shunday ham yozish mumkin: qarz Ali 200 ming 05.01"
    )
    await update.effective_message.reply_text(message, reply_markup=HOME_KEYBOARD)
    await show_menu(update)


async def yordam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def save_entry(update: Update, kind: str, amount: int, original: str):
    user_id = update.effective_user.id
    cat = category(original) if kind == "chiqim" else "Tushum"
    with DB_LOCK, get_db() as conn:
        row_id = conn.execute(
            "INSERT INTO exp(user_id, ts, amount, cat, note, kind) VALUES(?,?,?,?,?,?)",
            (user_id, now_local().isoformat(), amount, cat, original, kind),
        ).lastrowid
    row = find_row("exp", row_id, user_id)
    title = "Kirim" if kind == "tushum" else "Chiqim"
    await update.effective_message.reply_text(
        f"✅ {title} saqlandi!\n{entry_text(row)}", reply_markup=entry_buttons(row)
    )
    await show_menu(update)


async def save_debt(update: Update, context: ContextTypes.DEFAULT_TYPE, direction, rest: str):
    user_id = update.effective_user.id
    due = parse_date(rest)
    without_date = remove_date_from_text(rest)
    amount = parse_amount(without_date)

    if not amount:
        await update.effective_message.reply_text(
            "Qarz summasini aniqlay olmadim.\nNamuna: Ali 200 ming 05.01"
        )
        return

    amount_match = find_amount(clean(without_date))
    who = without_date[:amount_match.start()].strip(" ,.-") if amount_match else ""
    if not who:
        await update.effective_message.reply_text(
            "Qarz kimga yoki kimdan ekanini summadan oldin yozing.\nNamuna: Ali 200 ming 05.01"
        )
        return

    with DB_LOCK, get_db() as conn:
        debt_id = conn.execute(
            "INSERT INTO debt(user_id, who, amount, due, direction) VALUES(?,?,?,?,?)",
            (user_id, who, amount, due.isoformat() if due else None, direction),
        ).lastrowid

    row = find_row("debt", debt_id, user_id)
    hint = "" if direction else "\n\nOldingizmi yoki berdingizmi? Tugmani bosing."
    context.user_data.pop("mode", None)
    await update.effective_message.reply_text(
        f"✅ Qarz saqlandi!\n{debt_text(row)}{hint}", reply_markup=debt_buttons(row)
    )
    await show_menu(update)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message or not update.effective_message.text:
        return

    user_id = update.effective_user.id
    original = update.effective_message.text.strip()
    normalized = clean(original)

    if original == BTN_MENU:
        context.user_data.pop("mode", None)
        await show_menu(update)
        return
    if original in OLD_BUTTONS:
        await start(update, context)
        return

    mode = context.user_data.get("mode")

    # Qarz: "qarz Ali 200 ming 05.01"
    if normalized.startswith("qarz "):
        direction = mode if mode in ("olindi", "berildi") else None
        await save_debt(update, context, direction, original[5:].strip())
        return
    if mode in ("olindi", "berildi"):
        await save_debt(update, context, mode, original)
        return

    amount = parse_amount(remove_date_from_text(original))
    if not amount:
        await update.effective_message.reply_text(
            "Summani topa olmadim.\nNamuna: taksi 20 ming yoki bozor 150 000"
        )
        return

    context.user_data.pop("mode", None)
    await save_entry(update, mode or "chiqim", amount, original)


async def on_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, choice: str):
    """"Kerakli bo'limni tanlang" ostidagi tugmalar."""
    query = update.callback_query
    context.user_data.pop("mode", None)

    if choice in PROMPTS:
        context.user_data["mode"] = choice
        await query.edit_message_text(PROMPTS[choice], reply_markup=CANCEL_MENU)
        return
    if choice == "bekor":
        await query.edit_message_text(MENU_TITLE, reply_markup=MENU)
        return

    views = {"kunlik": bugun, "oylik": hisobot, "qarzlar": qarzlar, "tarix": tarix}
    if choice in views:
        await views[choice](update, context)
        await show_menu(update)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    action, *args = query.data.split(":")

    if action == "menu":
        await on_menu(update, context, args[0])
        return

    if action in ("hist", "debts"):
        view = history_view if action == "hist" else debts_view
        text, keys = view(user_id, int(args[0]))
        await query.edit_message_text(text, reply_markup=keys)
        return

    row_id = int(args[-1])
    is_debt = action in ("pay", "open", "dir") or args[0] == "d"
    table = "debt" if is_debt else "exp"
    show, keyboard = (debt_text, debt_buttons) if is_debt else (entry_text, entry_buttons)

    row = find_row(table, row_id, user_id)
    if row is None:
        await query.edit_message_text("Bu yozuv allaqachon o'chirilgan.")
        return

    if action == "del":
        await query.edit_message_text(
            f"{show(row)}\n\nRostdan ham o'chirilsinmi?",
            reply_markup=InlineKeyboardMarkup([[
                button("Ha, o'chirilsin", f"yes:{args[0]}:{row_id}"),
                button("Yo'q", f"show:{args[0]}:{row_id}"),
            ]]),
        )
        return

    if action == "yes":
        with DB_LOCK, get_db() as conn:
            conn.execute(f"DELETE FROM {table} WHERE id=? AND user_id=?", (row_id, user_id))
        await query.edit_message_text(f"🗑 O'chirildi:\n{show(row)}")
        return

    if action != "show":
        with DB_LOCK, get_db() as conn:
            if action == "swap":
                kind = "chiqim" if row["kind"] == "tushum" else "tushum"
                cat = category(row["note"]) if kind == "chiqim" else "Tushum"
                conn.execute("UPDATE exp SET kind=?, cat=? WHERE id=?", (kind, cat, row_id))
            elif action in ("pay", "open"):
                conn.execute("UPDATE debt SET paid=? WHERE id=?", (int(action == "pay"), row_id))
            elif action == "dir" and args[0] in ("olindi", "berildi"):
                conn.execute("UPDATE debt SET direction=? WHERE id=?", (args[0], row_id))
        row = find_row(table, row_id, user_id)

    await query.edit_message_text(show(row), reply_markup=keyboard(row))


async def hisobot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply_long(update, report_text(update.effective_user.id))


async def bugun(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply_long(update, today_text(update.effective_user.id))


async def qarzlar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, keys = debts_view(update.effective_user.id)
    await update.effective_message.reply_text(text, reply_markup=keys)


async def tarix(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, keys = history_view(update.effective_user.id)
    await update.effective_message.reply_text(text, reply_markup=keys)


async def tolandi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Foydalanish: /tolandi 3")
        return

    debt_id = int(context.args[0])
    user_id = update.effective_user.id

    with DB_LOCK, get_db() as conn:
        cursor = conn.execute(
            "UPDATE debt SET paid=1 WHERE id=? AND user_id=? AND paid=0",
            (debt_id, user_id),
        )

    if cursor.rowcount:
        await update.effective_message.reply_text(f"✅ {debt_id}-raqamli qarz yopildi.")
    else:
        await update.effective_message.reply_text("Bunday ochiq qarz topilmadi.")


# -------------------- QARZ ESLATMALARI --------------------

async def eslatma(context: ContextTypes.DEFAULT_TYPE):
    today = now_local().date().isoformat()

    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM debt
            WHERE paid=0 AND due IS NOT NULL AND due<=?
              AND (last_reminded IS NULL OR last_reminded<>?)
            """,
            (today, today),
        ).fetchall()

        # Avval bugungi eslatma belgilanadi: qayta ishga tushganda dublikat kamayadi.
        for row in rows:
            conn.execute(
                "UPDATE debt SET last_reminded=? WHERE id=?",
                (today, row["id"]),
            )

    for row in rows:
        try:
            await context.bot.send_message(
                chat_id=row["user_id"],
                text=f"⏰ Qarz eslatmasi!\n{debt_text(row)}",
                reply_markup=debt_buttons(row),
            )
        except TelegramError as exc:
            logger.warning("Eslatma yuborilmadi (user_id=%s): %s", row["user_id"], exc)


# -------------------- XATOLARNI QAYD ETISH VA ISHGA TUSHIRISH --------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Telegram handler xatosi", exc_info=context.error)


def main():
    if not TOKEN:
        raise RuntimeError(
            "BOT_TOKEN topilmadi. Tokenni muhit o'zgaruvchisiga BOT_TOKEN nomi bilan kiriting."
        )

    init_db()

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("yordam", yordam))
    app.add_handler(CommandHandler("hisobot", hisobot))
    app.add_handler(CommandHandler("bugun", bugun))
    app.add_handler(CommandHandler("qarzlar", qarzlar))
    app.add_handler(CommandHandler("tolandi", tolandi))
    app.add_handler(CommandHandler("tarix", tarix))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(
        # Tahrirlangan xabar xarajatni ikkinchi marta yozmasin.
        filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, on_text
    ))
    app.add_error_handler(error_handler)

    if app.job_queue is None:
        raise RuntimeError(
            'Eslatmalar uchun JobQueue kerak. O\'rnating: pip install "python-telegram-bot[job-queue]>=21,<23"'
        )

    app.job_queue.run_daily(eslatma, time=time(9, 0, tzinfo=TZ))
    logger.info("Moliya boti ishga tushmoqda...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
