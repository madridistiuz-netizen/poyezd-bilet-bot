"""Poyezd bilet ESLATUVCHI Telegram bot.

eticket.uzrailpass.uz endi poyezd qidiruvini faqat brauzerda tekshiruvdan o'tgan
foydalanuvchiga ochadi, shuning uchun bot saytga umuman so'rov yubormaydi.
Buning o'rniga u siz tanlagan yo'nalish va sanalarni kerakli vaqtlarda eslatadi,
siz esa havolani bosib, biletni brauzerda o'zingiz tekshirasiz.

- Sana yaqin bo'lsa tez-tez, uzoq bo'lsa kamroq eslatadi.
- 23:00–07:00 oralig'ida jim turadi.
- "🔥 Bilet chiqdi" tugmasini bossangiz, vaqtni eslab qoladi va keyingi kunlari
  o'sha vaqt atrofida tez-tez eslatadi.
"""

import html
import json
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Kb
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import storage

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
TZ = ZoneInfo("Asia/Tashkent")
SITE_URL = "https://eticket.uzrailpass.uz/uz/home"

# Tungi tanaffus: shu soatlar oralig'ida eslatma yuborilmaydi
QUIET_START = int(os.getenv("QUIET_START", "23"))
QUIET_END = int(os.getenv("QUIET_END", "7"))

# Sana qanchalik uzoq bo'lsa, shunchalik kam eslatiladi: (kungacha, daqiqa)
DISTANCE_TIERS = [(1, 20), (3, 30), (7, 60), (10_000, 120)]
HOT_INTERVAL_MIN = int(os.getenv("HOT_INTERVAL_MIN", "10"))   # issiq vaqtda har necha daqiqada
HOT_WINDOW_MIN = int(os.getenv("HOT_WINDOW_MIN", "20"))       # issiq vaqtdan ±20 daqiqa
HOT_MIN_COUNT = int(os.getenv("HOT_MIN_COUNT", "2"))          # nechta turli kunda takrorlansa "issiq"
HOT_TIMES = [t.strip() for t in os.getenv("HOT_TIMES", "").split(",") if t.strip()]  # masalan 08:00,12:30
HOT_FILE = storage.DATA_DIR / "hot_times.json"
SNOOZE_FILE = storage.DATA_DIR / "snooze.json"

POPULAR = ["TOSHKENT", "SAMARQAND", "KATTAQO'RG'ON", "BUXORO", "NAVOIY",
           "QARSHI", "MARG'ILON", "ANDIJON", "NAMANGAN", "QO'QON", "TERMIZ", "XIVA"]

FROM, TO, DATE = range(3)

MAIN_KB = Kb([
    [Btn("➕ Yangi eslatma", callback_data="new")],
    [Btn("📋 Mening eslatmalarim", callback_data="list")],
])


# ───────────────────────── Yordamchi funksiyalar ─────────────────────────

def nice(name: str) -> str:
    """KATTAQO'RG'ON -> Kattaqo'rg'on"""
    return " ".join(w[:1].upper() + w[1:].lower() for w in (name or "").split())


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def fmt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%d.%m.%Y")


def sub_line(s: dict) -> str:
    return f"🚆 <b>{esc(s['from_name'])} → {esc(s['to_name'])}</b>, {fmt_date(s['date'])}"


def station_keyboard(prefix: str, exclude: str | None = None) -> Kb:
    names = [n for n in POPULAR if n != exclude]
    btns = [Btn(nice(n), callback_data=f"{prefix}:{n}") for n in names]
    return Kb([btns[i:i + 3] for i in range(0, len(btns), 3)])


def date_keyboard() -> Kb:
    today = datetime.now(TZ).date()
    btns = []
    for i in range(30):
        d = today + timedelta(days=i)
        btns.append(Btn(d.strftime("%d.%m"), callback_data=f"date:{d.isoformat()}"))
    rows = [btns[i:i + 5] for i in range(0, len(btns), 5)]
    rows.append([Btn("✅ Tayyor", callback_data="date_done")])
    return Kb(rows)


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path, data) -> None:
    try:
        storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        log.warning("Faylga yozib bo'lmadi %s: %s", path, e)


# ───────────────────────── Issiq vaqtlar va jadval ─────────────────────────

def is_quiet(now: datetime) -> bool:
    h = now.hour
    if QUIET_START > QUIET_END:
        return h >= QUIET_START or h < QUIET_END
    return QUIET_START <= h < QUIET_END


def record_hot_time(now: datetime) -> str:
    """Bilet chiqqan vaqtni 10 daqiqalik bo'lak sifatida eslab qoladi. Bir kunda bir marta hisoblanadi."""
    slot = f"{now.hour:02d}:{now.minute // 10 * 10:02d}"
    data = _read_json(HOT_FILE, {})
    days = data.setdefault(slot, [])
    day = now.date().isoformat()
    if day not in days:
        days.append(day)
        data[slot] = days[-30:]
        _write_json(HOT_FILE, data)
    return slot


def hot_slots() -> list[str]:
    learned = [k for k, v in _read_json(HOT_FILE, {}).items() if isinstance(v, list) and len(v) >= HOT_MIN_COUNT]
    return sorted(set(learned) | set(HOT_TIMES))


def in_hot_window(now: datetime) -> bool:
    cur = now.hour * 60 + now.minute
    for t in hot_slots():
        try:
            h, m = map(int, t.split(":"))
        except ValueError:
            continue
        diff = abs(cur - (h * 60 + m))
        if min(diff, 1440 - diff) <= HOT_WINDOW_MIN:
            return True
    return False


def interval_for(date_iso: str, now: datetime, hot: bool) -> timedelta:
    if hot:
        return timedelta(minutes=HOT_INTERVAL_MIN)
    days = (date.fromisoformat(date_iso) - now.date()).days
    for max_days, minutes in DISTANCE_TIERS:
        if days <= max_days:
            return timedelta(minutes=minutes)
    return timedelta(minutes=DISTANCE_TIERS[-1][1])


def is_due(s: dict, now: datetime, hot: bool) -> bool:
    last = s.get("last_reminded")
    if not last:
        return True
    elapsed = now - datetime.fromisoformat(last)
    return elapsed >= interval_for(s["date"], now, hot) - timedelta(seconds=30)


def snoozed_until(user_id: int) -> datetime | None:
    v = _read_json(SNOOZE_FILE, {}).get(str(user_id))
    return datetime.fromisoformat(v) if v else None


def set_snooze(user_id: int, until: datetime | None) -> None:
    data = _read_json(SNOOZE_FILE, {})
    if until:
        data[str(user_id)] = until.isoformat()
    else:
        data.pop(str(user_id), None)
    _write_json(SNOOZE_FILE, data)


# ───────────────────────── Buyruqlar ─────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "Assalomu alaykum! 👋\n\n"
        "Men tanlagan yo'nalish va sanalaringiz bo'yicha <b>bilet tekshirishni eslatib turaman</b>.\n"
        "Eslatma kelganda havolani bosib, saytda o'zingiz tekshirasiz.\n\n"
        "• Sana yaqin bo'lsa — tez-tez, uzoq bo'lsa — kamroq eslataman\n"
        f"• {QUIET_START:02d}:00–{QUIET_END:02d}:00 oralig'ida jim turaman\n"
        "• Bilet chiqqanda «🔥 Bilet chiqdi» ni bossangiz, o'sha vaqtni eslab qolaman "
        "va keyingi kunlari shu vaqt atrofida tez-tez eslataman",
        parse_mode=ParseMode.HTML, reply_markup=MAIN_KB,
    )
    return ConversationHandler.END


async def new_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    context.user_data.clear()
    await update.effective_message.reply_text(
        "🚉 <b>Qayerdan?</b>\nTanlang yoki bekat nomini yozing:",
        parse_mode=ParseMode.HTML, reply_markup=station_keyboard("from"))
    return FROM


async def _set_from(message, context, name: str) -> int:
    context.user_data["from_name"] = name.upper()
    await message.reply_text(
        f"Qayerdan: <b>{esc(name.upper())}</b>\n\n🏁 <b>Qayerga?</b>\nTanlang yoki yozing:",
        parse_mode=ParseMode.HTML, reply_markup=station_keyboard("to", exclude=name.upper()))
    return TO


async def from_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _set_from(update.message, context, update.message.text.strip())


async def from_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    return await _set_from(q.message, context, q.data.split(":", 1)[1])


async def _set_to(message, context, name: str) -> int:
    ud = context.user_data
    ud["to_name"] = name.upper()
    ud["dates"] = []
    await message.reply_text(
        f"<b>{esc(ud['from_name'])} → {esc(ud['to_name'])}</b>\n\n"
        "📅 <b>Sanalarni belgilang</b> — bir nechtasini tanlashingiz mumkin, keyin «✅ Tayyor».\n"
        "Yoki sanani yozing: <code>25.12.2026</code>",
        parse_mode=ParseMode.HTML, reply_markup=date_keyboard())
    return DATE


async def to_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _set_to(update.message, context, update.message.text.strip())


async def to_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    return await _set_to(q.message, context, q.data.split(":", 1)[1])


def _dates_text(ud: dict) -> str:
    ds = sorted(ud.get("dates") or [])
    picked = ", ".join(fmt_date(d)[:5] for d in ds) if ds else "—"
    return (f"<b>{esc(ud['from_name'])} → {esc(ud['to_name'])}</b>\n\n"
            f"📅 Tanlangan sanalar: <b>{picked}</b>\n"
            "Yana belgilang yoki «✅ Tayyor» ni bosing.")


async def date_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    ud = context.user_data
    d = q.data.split(":", 1)[1]
    dates = ud.setdefault("dates", [])
    if d in dates:
        dates.remove(d)
        await q.answer(f"{fmt_date(d)} olib tashlandi")
    else:
        dates.append(d)
        await q.answer(f"{fmt_date(d)} qo'shildi")
    await q.edit_message_text(_dates_text(ud), parse_mode=ParseMode.HTML, reply_markup=date_keyboard())
    return DATE


async def date_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    try:
        d = datetime.strptime(update.message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await update.message.reply_text("Sana formati: <code>25.12.2026</code>", parse_mode=ParseMode.HTML)
        return DATE
    if d < datetime.now(TZ).date():
        await update.message.reply_text("Bu sana o'tib ketgan.")
        return DATE
    if d.isoformat() not in ud.setdefault("dates", []):
        ud["dates"].append(d.isoformat())
    await update.message.reply_text(_dates_text(ud), parse_mode=ParseMode.HTML, reply_markup=date_keyboard())
    return DATE


async def date_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    ud = context.user_data
    dates = sorted(ud.get("dates") or [])
    if not dates:
        await q.answer("Avval kamida bitta sanani belgilang", show_alert=True)
        return DATE
    await q.answer()
    added = []
    for d in dates:
        sub = storage.add_sub({
            "user_id": q.from_user.id,
            "from_code": ud["from_name"], "from_name": ud["from_name"],
            "to_code": ud["to_name"], "to_name": ud["to_name"],
            "date": d, "train_key": f"any|{d}",
            "last_reminded": None,
        })
        if sub:
            added.append(sub)
    lines = ["✅ <b>Eslatmalar qo'shildi</b>\n"] + [sub_line(s) for s in added]
    if not added:
        lines = ["ℹ️ Bu sanalar allaqachon eslatmalarda bor."]
    lines.append("\nBirinchi eslatma bir necha daqiqada keladi 🔔")
    ud.clear()
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=MAIN_KB)
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text("Bekor qilindi.", reply_markup=MAIN_KB)
    return ConversationHandler.END


async def my_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.callback_query:
        await update.callback_query.answer()
    subs = sorted(storage.user_subs(update.effective_user.id), key=lambda s: (s["date"], s["from_name"]))
    if not subs:
        await update.effective_message.reply_text("Sizda eslatma yo'q.", reply_markup=MAIN_KB)
        return
    kb = [[Btn(f"🗑 {nice(s['from_name'])} → {nice(s['to_name'])}, {fmt_date(s['date'])[:5]}",
               callback_data=f"del:{s['id']}")] for s in subs]
    kb.append([Btn("➕ Yangi eslatma", callback_data="new")])
    await update.effective_message.reply_text(
        "📋 <b>Eslatmalaringiz</b> (o'chirish uchun bosing):\n\n" + "\n".join(sub_line(s) for s in subs),
        parse_mode=ParseMode.HTML, reply_markup=Kb(kb))


async def delete_sub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    sub_id = q.data.split(":", 1)[1]
    ok = storage.remove_sub(sub_id, q.from_user.id)
    await q.answer("O'chirildi ✅" if ok else "Allaqachon o'chirilgan")


async def got_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✅ Oldim — shu eslatmani to'xtatadi."""
    q = update.callback_query
    sub_id = q.data.split(":", 1)[1]
    storage.remove_sub(sub_id, q.from_user.id)
    await q.answer("Tabriklayman! 🎉 Bu eslatma to'xtatildi.", show_alert=True)


async def ticket_appeared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔥 Bilet chiqdi — vaqtni eslab qoladi."""
    q = update.callback_query
    slot = record_hot_time(datetime.now(TZ))
    await q.answer(f"Eslab qoldim: {slot} 🔥 Keyingi kunlari shu vaqt atrofida tez-tez eslataman.",
                   show_alert=True)


async def snooze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    until = datetime.now(TZ) + timedelta(hours=1)
    set_snooze(q.from_user.id, until)
    await q.answer(f"⏸ {until.strftime('%H:%M')} gacha eslatmayman.", show_alert=True)


async def hot_times_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = _read_json(HOT_FILE, {})
    lines = ["🕒 <b>Bilet chiqqan vaqtlar</b>\n"]
    items = sorted(((k, v) for k, v in data.items() if isinstance(v, list)), key=lambda x: (-len(x[1]), x[0]))
    for slot, days in items[:20]:
        mark = " 🔥" if len(days) >= HOT_MIN_COUNT else ""
        lines.append(f"{slot} — {len(days)} xil kunda{mark}")
    if not items:
        lines.append("Hali ma'lumot yo'q. Bilet chiqqanda eslatmadagi «🔥 Bilet chiqdi» ni bosing.")
    if HOT_TIMES:
        lines.append(f"\nQo'lda berilgan: {', '.join(HOT_TIMES)}")
    lines.append(f"\n🔥 vaqtlarda (±{HOT_WINDOW_MIN} daq.) har {HOT_INTERVAL_MIN} daqiqada eslataman.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    subs = storage.all_subs()
    await update.message.reply_text(
        f"Faol eslatmalar: {len(subs)}\nFoydalanuvchilar: {len({s['user_id'] for s in subs})}")


# ───────────────────────── Eslatma yuborish (fon jarayoni) ─────────────────────────

async def remind_all(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(TZ)
    subs = storage.all_subs()

    # O'tib ketgan sanalarni o'chirish
    for s in subs:
        if date.fromisoformat(s["date"]) < now.date():
            storage.remove_sub(s["id"])
            try:
                await context.bot.send_message(
                    s["user_id"], f"⌛ Sana o'tdi, eslatma yakunlandi:\n{sub_line(s)}", parse_mode=ParseMode.HTML)
            except Exception:
                pass

    if is_quiet(now):
        return
    hot = in_hot_window(now)

    by_user: dict[int, list[dict]] = defaultdict(list)
    for s in storage.all_subs():
        if is_due(s, now, hot):
            by_user[s["user_id"]].append(s)

    for user_id, due in by_user.items():
        until = snoozed_until(user_id)
        if until and now < until:
            continue
        due.sort(key=lambda s: s["date"])
        head = "🔥 <b>Issiq vaqt! Bilet ko'pincha shu paytda chiqadi</b>" if hot else "🔔 <b>Bilet tekshirish vaqti</b>"
        text = head + "\n\n" + "\n".join(sub_line(s) for s in due)
        kb = [[Btn("🌐 Saytni ochish", url=SITE_URL)]]
        for s in due[:8]:
            kb.append([Btn(f"✅ Oldim: {nice(s['from_name'])} → {nice(s['to_name'])}, "
                           f"{fmt_date(s['date'])[:5]}", callback_data=f"got:{s['id']}")])
        kb.append([Btn("🔥 Bilet chiqdi", callback_data="hot"), Btn("⏸ 1 soat jim", callback_data="snooze")])
        try:
            await context.bot.send_message(user_id, text, parse_mode=ParseMode.HTML,
                                           reply_markup=Kb(kb), disable_web_page_preview=True)
        except Exception as e:
            log.warning("Eslatma yuborilmadi %s: %s", user_id, e)
            continue
        for s in due:
            storage.update_sub(s["id"], last_reminded=now.isoformat())
        log.info("Eslatma yuborildi: user=%s, %s ta%s", user_id, len(due), " (issiq)" if hot else "")


# ───────────────────────── Ishga tushirish ─────────────────────────

def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(new_watch, pattern="^new$"),
            CommandHandler("new", new_watch),
        ],
        states={
            FROM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, from_text),
                CallbackQueryHandler(from_pick, pattern=r"^from:"),
            ],
            TO: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, to_text),
                CallbackQueryHandler(to_pick, pattern=r"^to:"),
            ],
            DATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, date_text),
                CallbackQueryHandler(date_pick, pattern=r"^date:"),
                CallbackQueryHandler(date_done, pattern=r"^date_done$"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CallbackQueryHandler(new_watch, pattern="^new$"),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    app.add_handler(CommandHandler("list", my_list))
    app.add_handler(CallbackQueryHandler(my_list, pattern="^list$"))
    app.add_handler(CallbackQueryHandler(delete_sub, pattern=r"^del:"))
    app.add_handler(CallbackQueryHandler(got_ticket, pattern=r"^got:"))
    app.add_handler(CallbackQueryHandler(ticket_appeared, pattern=r"^hot$"))
    app.add_handler(CallbackQueryHandler(snooze, pattern=r"^snooze$"))
    app.add_handler(CommandHandler("vaqtlar", hot_times_cmd))
    app.add_handler(CommandHandler("stats", stats))

    # Har daqiqada kimga eslatma vaqti kelganini tekshiradi (saytga so'rov yo'q)
    app.job_queue.run_repeating(remind_all, interval=60, first=15)
    log.info("Eslatuvchi bot ishga tushdi")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
