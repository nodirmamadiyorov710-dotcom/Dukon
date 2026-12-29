"""
Telegram shaxsiy moliya boti
- Har bir foydalanuvchining xarajatlari va qarzlari alohida saqlanadi.
- Oylik va kunlik hisobotlar.
- Qarzlarni ko'rish va to'langan deb belgilash.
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
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# -------------------- SOZLAMALAR --------------------

TOKEN = os.getenv("BOT_TOKEN", "").strip()
TZ = ZoneInfo("Asia/Tashkent")
DB_PATH = Path(__file__).with_name("bot_multi.db")
DB_LOCK = RLock()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("moliya_bot")

CATS = {
    "Transport": ("taksi", "benzin", "metro", "avtobus", "yandex", "yo'l", "yol"),
    "Oziq-ovqat": ("non", "go'sht", "gosht", "ovqat", "bozor", "kafe", "choy", "tushlik"),
    "Kommunal": ("svet", "elektr", "gaz", "suv", "internet", "telefon"),
    "Kiyim": ("ko'ylak", "koylak", "shim", "kiyim", "oyoq kiyim"),
    "Salomatlik": ("dori", "shifokor", "doktor", "apteka", "kasalxona"),
}

DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?!\d)"
)
AMOUNT_RE = re.compile(
    r"(?<![\w.])(\d+(?:[ ]\d{3})*(?:[,.]\d+)?)\s*(ming|mln|million|milliard|mlrd|k)?\b",
    re.IGNORECASE,
)


# -------------------- UMUMIY YORDAMCHILAR --------------------

def now_local() -> datetime:
    return datetime.now(TZ)


def clean(value: str) -> str:
    value = value.lower().replace("’", "'").replace("‘", "'").replace("ʻ", "'").replace("ʼ", "'").replace("`", "'")
    return re.sub(r"\s+", " ", value).strip()


def fmt(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " so'm"


def parse_amount(text: str):
    """Matndan summani so'mda ajratadi: 20 ming, 1.5 mln, 200 000."""
    match = AMOUNT_RE.search(clean(text))
    if not match:
        return None

    raw = match.group(1).replace(" ", "").replace(",", ".")
    unit = (match.group(2) or "").lower()

    try:
        number = Decimal(raw)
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
    return result if result > 0 else None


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
    month = int(match.group(2))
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

def get_db():
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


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

        conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_user_ts ON exp(user_id, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_debt_user_paid ON debt(user_id, paid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_debt_due ON debt(paid, due)")


# -------------------- TELEGRAM HANDLERLARI --------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = (
        "Assalomu alaykum! 👋\n"
        "Men xarajat va qarzlaringizni hisoblab boraman.\n\n"
        "📝 Xarajat yozish:\n"
        "• taksi 20 ming\n"
        "• bozor 150 000\n"
        "• dori 45 ming\n\n"
        "🤝 Qarz yozish:\n"
        "• qarz Ali 200 ming 05.01\n"
        "• qarz Vali 1.5 mln ertaga\n\n"
        "📊 Buyruqlar:\n"
        "/hisobot — shu oy hisoboti\n"
        "/bugun — bugungi xarajatlar\n"
        "/qarzlar — yopilmagan qarzlar\n"
        "/tolandi ID — qarzni yopish\n"
        "/yordam — qo'llanma"
    )
    await update.effective_message.reply_text(message)


async def yordam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message or not update.effective_message.text:
        return

    user_id = update.effective_user.id
    original = update.effective_message.text.strip()
    normalized = clean(original)

    # Qarz: "qarz Ali 200 ming 05.01"
    if normalized.startswith("qarz "):
        rest = original.strip()[5:].strip()
        due = parse_date(rest)
        without_date = remove_date_from_text(rest)
        amount = parse_amount(without_date)

        if not amount:
            await update.effective_message.reply_text(
                "Qarz summasini aniqlay olmadim.\n"
                "Namuna: qarz Ali 200 ming 05.01"
            )
            return

        amount_match = AMOUNT_RE.search(clean(without_date))
        who = without_date[:amount_match.start()].strip(" ,.-") if amount_match else ""
        if not who:
            await update.effective_message.reply_text(
                "Qarz kimga yoki kimdan ekanini yozing.\n"
                "Namuna: qarz Ali 200 ming 05.01"
            )
            return

        with DB_LOCK, get_db() as conn:
            cursor = conn.execute(
                "INSERT INTO debt(user_id, who, amount, due) VALUES(?,?,?,?)",
                (user_id, who, amount, due.isoformat() if due else None),
            )
            debt_id = cursor.lastrowid

        await update.effective_message.reply_text(
            f"✅ Qarz saqlandi!\n"
            f"ID: {debt_id}\n"
            f"Kim: {who}\n"
            f"Summa: {fmt(amount)}\n"
            f"Muddat: {due.strftime('%d.%m.%Y') if due else 'belgilanmagan'}"
        )
        return

    amount = parse_amount(original)
    if not amount:
        await update.effective_message.reply_text(
            "Summani topa olmadim.\nNamuna: taksi 20 ming yoki bozor 150 000"
        )
        return

    cat = category(original)
    with DB_LOCK, get_db() as conn:
        conn.execute(
            "INSERT INTO exp(user_id, ts, amount, cat, note) VALUES(?,?,?,?,?)",
            (user_id, now_local().isoformat(), amount, cat, original),
        )

    await update.effective_message.reply_text(
        f"✅ Xarajat saqlandi!\nSumma: {fmt(amount)}\nKategoriya: {cat}"
    )


async def hisobot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    month = now_local().strftime("%Y-%m")

    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            """
            SELECT cat, SUM(amount) AS total
            FROM exp
            WHERE user_id=? AND ts LIKE ?
            GROUP BY cat
            ORDER BY total DESC
            """,
            (user_id, month + "%"),
        ).fetchall()

    if not rows:
        await update.effective_message.reply_text("Bu oy xarajatlar hali yozilmagan.")
        return

    total = sum(row["total"] for row in rows)
    lines = [f"📊 {now_local().strftime('%Y-%m')} oyi hisoboti"]
    lines.extend(f"• {row['cat']}: {fmt(row['total'])}" for row in rows)
    lines.append(f"\n💰 Jami: {fmt(total)}")
    await update.effective_message.reply_text("\n".join(lines))


async def bugun(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    today = now_local().date().isoformat()

    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            """
            SELECT amount, cat, note FROM exp
            WHERE user_id=? AND substr(ts,1,10)=?
            ORDER BY ts DESC
            """,
            (user_id, today),
        ).fetchall()

    if not rows:
        await update.effective_message.reply_text("Bugun xarajat yozilmagan.")
        return

    total = sum(row["amount"] for row in rows)
    lines = ["🗓 Bugungi xarajatlar:"]
    lines.extend(f"• {row['note']} — {fmt(row['amount'])} ({row['cat']})" for row in rows)
    lines.append(f"\n💰 Jami: {fmt(total)}")
    await update.effective_message.reply_text("\n".join(lines))


async def qarzlar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    with DB_LOCK, get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, who, amount, due FROM debt
            WHERE user_id=? AND paid=0
            ORDER BY CASE WHEN due IS NULL THEN 1 ELSE 0 END, due, id
            """,
            (user_id,),
        ).fetchall()

    if not rows:
        await update.effective_message.reply_text("🎉 Yopilmagan qarzlar yo'q.")
        return

    total = sum(row["amount"] for row in rows)
    lines = ["🤝 Yopilmagan qarzlar:"]
    for row in rows:
        due_text = row["due"] or "belgilanmagan"
        lines.append(
            f"ID: {row['id']} | {row['who']}\n"
            f"   {fmt(row['amount'])} | Muddat: {due_text}"
        )
    lines.append(f"\nJami qarz: {fmt(total)}")
    lines.append("\nYopish: /tolandi ID")
    await update.effective_message.reply_text("\n".join(lines))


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
            SELECT id, user_id, who, amount, due
            FROM debt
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
                text=(
                    f"⏰ Qarz eslatmasi!\n"
                    f"Kim: {row['who']}\n"
                    f"Summa: {fmt(row['amount'])}\n"
                    f"Muddat: {row['due']}\n"
                    f"Yopish: /tolandi {row['id']}"
                ),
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
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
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
