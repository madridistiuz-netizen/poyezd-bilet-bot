"""Poyezd bilet kuzatuvchi Telegram bot.

Foydalanuvchi yo'nalish, sana va reysni tanlaydi. Bot har CHECK_INTERVAL soniyada
eticket.uzrailpass.uz ni tekshiradi va reysda bo'sh joy paydo bo'lsa xabar yuboradi.
"""

import asyncio
import html
import logging
import os
import random
from collections import defaultdict
from datetime import datetime, timedelta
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
from railway_api import SITE_URL, ApiError, BlockedError, NetworkError, RailwayClient, Train

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "300"))      # soniya
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "3"))         # so'rovlar orasidagi pauza
MIN_GAP = float(os.getenv("MIN_GAP", "20"))                    # saytga so'rovlar orasidagi eng kam pauza
BLOCK_PAUSE = int(os.getenv("BLOCK_PAUSE", "1800"))            # birinchi blokda necha soniya kutish
MAX_BLOCK_PAUSE = int(os.getenv("MAX_BLOCK_PAUSE", "14400"))   # eng uzun pauza (4 soat)
NET_FAILS_AS_BLOCK = 3                                         # ketma-ket shuncha timeout = blok
blocked_until: datetime | None = None
block_count = 0          # ketma-ket bloklar soni (har safar pauza 2 barobar uzayadi)
check_lock = asyncio.Lock()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
TZ = ZoneInfo("Asia/Tashkent")

api = RailwayClient()

# Suhbat holatlari
FROM, TO, DATE, TRAIN = range(4)

MAIN_KB = Kb([
    [Btn("➕ Yangi kuzatuv", callback_data="new")],
    [Btn("📋 Mening kuzatuvlarim", callback_data="list")],
])


def fmt_price(p: int | None) -> str:
    return f"{p:,}".replace(",", " ") + " so'm" if p else "—"


def train_text(t: Train) -> str:
    lines = [
        f"🚆 <b>{html.escape(t.number, quote=False)} {html.escape(t.brand, quote=False)}</b>",
        f"🕒 {t.departure} → {t.arrival} ({t.time_on_way})",
    ]
    if t.cars:
        for c in t.cars:
            lines.append(f"   • {html.escape(c.type, quote=False)}: <b>{c.free_seats}</b> joy, {fmt_price(c.min_price)} dan")
    else:
        lines.append("   ❌ Joy yo'q")
    return "\n".join(lines)


def sub_title(s: dict) -> str:
    return f"{s['train_number']} {s['brand']} — {s['departure']}\n{s['from_name']} → {s['to_name']}"


# ───────────────────────── Buyruqlar ─────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "Assalomu alaykum! 👋\n\n"
        "Men tanlangan poyezd reysini kuzatib turaman. Kimdir biletini qaytarib, "
        "joy bo'shasa — darhol sizga xabar beraman.\n\n"
        "Boshlash uchun «Yangi kuzatuv» ni bosing.",
        reply_markup=MAIN_KB,
    )
    return ConversationHandler.END


async def new_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    context.user_data.clear()
    await update.effective_message.reply_text("🚉 <b>Qayerdan?</b>\nBekat nomini yozing (masalan: Toshkent)",
                                              parse_mode=ParseMode.HTML)
    return FROM


def is_blocked() -> bool:
    return bool(blocked_until and datetime.now(TZ) < blocked_until)


def blocked_text() -> str:
    return (f"⏸ Sayt botni vaqtincha bloklagan. Qidiruv {blocked_until.strftime('%H:%M')} dan keyin "
            f"ishlaydi. Kuzatuvlaringiz saqlanib turibdi.")


async def register_block(context, reason: str) -> None:
    """Blokni qayd qiladi: pauza har safar 2 barobar uzayadi, adminga xabar beradi."""
    global blocked_until, block_count
    block_count += 1
    pause = min(BLOCK_PAUSE * 2 ** (block_count - 1), MAX_BLOCK_PAUSE)
    blocked_until = datetime.now(TZ) + timedelta(seconds=pause)
    log.warning("Sayt blokladi (%s). %s-marta. %s gacha to'xtatildi",
                reason, block_count, blocked_until.strftime("%H:%M"))
    if ADMIN_ID:
        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"⚠️ Sayt botni blokladi ({reason}).\n"
                f"Saytga so'rov yuborish {pause // 60} daqiqaga to'xtatildi "
                f"({blocked_until.strftime('%H:%M')} gacha).",
            )
        except Exception:
            pass


async def _ask_station(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str) -> bool:
    query = update.message.text.strip()
    if is_blocked():
        await update.message.reply_text(blocked_text())
        return False
    try:
        stations = await api.search_stations(query)
    except BlockedError as e:
        await register_block(context, str(e))
        await update.message.reply_text(blocked_text())
        return False
    except Exception as e:
        log.warning("Bekat qidirishda xato: %s", e)
        await update.message.reply_text("⚠️ Sayt javob bermadi. Birozdan keyin qayta yozing.")
        return False
    if not stations:
        await update.message.reply_text("Bunday bekat topilmadi. Boshqacha yozib ko'ring.")
        return False
    stations = stations[:12]
    context.user_data[f"{key}_options"] = stations
    kb = [[Btn(s["name"], callback_data=f"{key}:{i}")] for i, s in enumerate(stations)]
    await update.message.reply_text("Bekatni tanlang:", reply_markup=Kb(kb))
    return True


async def from_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ask_station(update, context, "from")
    return FROM


async def from_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    idx = int(q.data.split(":")[1])
    context.user_data["from"] = context.user_data["from_options"][idx]
    await q.edit_message_text(f"Qayerdan: <b>{context.user_data['from']['name']}</b>", parse_mode=ParseMode.HTML)
    await q.message.reply_text("🏁 <b>Qayerga?</b>\nBekat nomini yozing (masalan: Samarqand)",
                               parse_mode=ParseMode.HTML)
    return TO


async def to_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ask_station(update, context, "to")
    return TO


def date_keyboard() -> Kb:
    today = datetime.now(TZ).date()
    btns = []
    for i in range(14):
        d = today + timedelta(days=i)
        btns.append(Btn(d.strftime("%d.%m"), callback_data=f"date:{d.isoformat()}"))
    rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    return Kb(rows)


async def to_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    idx = int(q.data.split(":")[1])
    context.user_data["to"] = context.user_data["to_options"][idx]
    await q.edit_message_text(f"Qayerga: <b>{context.user_data['to']['name']}</b>", parse_mode=ParseMode.HTML)
    await q.message.reply_text(
        "📅 <b>Sanani tanlang</b>\nYoki o'zingiz yozing: <code>25.12.2026</code>",
        parse_mode=ParseMode.HTML, reply_markup=date_keyboard(),
    )
    return DATE


async def _show_trains(message, context: ContextTypes.DEFAULT_TYPE, date_iso: str) -> int:
    ud = context.user_data
    ud["date"] = date_iso
    if is_blocked():
        await message.reply_text(blocked_text(), reply_markup=date_keyboard())
        return DATE
    wait = await message.reply_text("🔎 Poyezdlar qidirilmoqda...")
    try:
        trains = await api.get_trains(ud["from"]["code"], ud["to"]["code"], date_iso)
    except BlockedError as e:
        await register_block(context, str(e))
        await wait.edit_text(blocked_text(), reply_markup=date_keyboard())
        return DATE
    except Exception as e:
        log.warning("Poyezd qidirishda xato: %s", e)
        await wait.edit_text("⚠️ Sayt javob bermadi. Sanani qayta tanlang.", reply_markup=date_keyboard())
        return DATE
    if not trains:
        await wait.edit_text("Bu sanada poyezd topilmadi. Boshqa sanani tanlang.", reply_markup=date_keyboard())
        return DATE

    ud["trains"] = trains
    kb = []
    for i, t in enumerate(trains):
        seats = f"✅ {t.free_seats} joy" if t.free_seats else "❌ joy yo'q"
        kb.append([Btn(f"{t.dep_time}  {t.number} {t.brand} — {seats}", callback_data=f"train:{i}")])
    d = datetime.fromisoformat(date_iso).strftime("%d.%m.%Y")
    await wait.edit_text(
        f"<b>{ud['from']['name']} → {ud['to']['name']}</b>, {d}\n\nQaysi reysni kuzatay?",
        parse_mode=ParseMode.HTML, reply_markup=Kb(kb),
    )
    return TRAIN


async def date_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    return await _show_trains(q.message, context, q.data.split(":")[1])


async def date_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        d = datetime.strptime(update.message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await update.message.reply_text("Sana formati: <code>25.12.2026</code>", parse_mode=ParseMode.HTML)
        return DATE
    if d < datetime.now(TZ).date():
        await update.message.reply_text("Bu sana o'tib ketgan. Boshqa sana kiriting.")
        return DATE
    return await _show_trains(update.message, context, d.isoformat())


async def train_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    t: Train = ud["trains"][int(q.data.split(":")[1])]
    sub = storage.add_sub({
        "user_id": q.from_user.id,
        "from_code": ud["from"]["code"], "from_name": ud["from"]["name"],
        "to_code": ud["to"]["code"], "to_name": ud["to"]["name"],
        "date": ud["date"],
        "train_key": t.key, "train_number": t.number, "brand": t.brand,
        "departure": t.departure,
        "last_seats": t.free_seats,
    })
    if sub is None:
        await q.edit_message_text("Bu reys allaqachon kuzatuvda ✅", reply_markup=MAIN_KB)
        return ConversationHandler.END

    note = ("Hozir joy yo'q. Kimdir biletini qaytarsa — darhol xabar beraman 🔔"
            if not t.free_seats else
            "Hozir joy bor, lekin kuzatib turaman: yangi joy qo'shilsa xabar beraman 🔔")
    await q.edit_message_text(f"✅ <b>Kuzatuv boshlandi</b>\n\n{train_text(t)}\n\n{note}",
                              parse_mode=ParseMode.HTML, reply_markup=MAIN_KB)
    ud.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text("Bekor qilindi.", reply_markup=MAIN_KB)
    return ConversationHandler.END


async def my_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.callback_query:
        await update.callback_query.answer()
    subs = storage.user_subs(update.effective_user.id)
    if not subs:
        await update.effective_message.reply_text("Sizda faol kuzatuv yo'q.", reply_markup=MAIN_KB)
        return
    for s in subs:
        await update.effective_message.reply_text(
            f"🔔 {sub_title(s)}",
            reply_markup=Kb([[Btn("🗑 O'chirish", callback_data=f"del:{s['id']}")]]),
        )


async def delete_sub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    ok = storage.remove_sub(q.data.split(":")[1], q.from_user.id)
    await q.answer("O'chirildi" if ok else "Topilmadi")
    await q.edit_message_text("🗑 Kuzatuv o'chirildi." if ok else "Bu kuzatuv allaqachon yo'q.")


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    subs = storage.all_subs()
    users = len({s["user_id"] for s in subs})
    await update.message.reply_text(f"Faol kuzatuvlar: {len(subs)}\nFoydalanuvchilar: {users}")


# ───────────────────────── Kuzatuv (fon jarayoni) ─────────────────────────

def _departure_dt(s: dict) -> datetime | None:
    try:
        return datetime.strptime(s["departure"], "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
    except (ValueError, KeyError):
        return None


async def check_all(context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_blocked():
        return  # sayt bloklagan, kutyapmiz
    if check_lock.locked():
        return  # oldingi tekshiruv hali tugamagan
    async with check_lock:
        await _check_all(context)


async def _check_all(context: ContextTypes.DEFAULT_TYPE) -> None:
    global block_count
    subs = storage.all_subs()
    if not subs:
        return
    now = datetime.now(TZ)

    # Jo'nab ketgan reyslarni o'chirish
    for s in subs:
        dep = _departure_dt(s)
        if dep and dep < now:
            storage.remove_sub(s["id"])
            try:
                await context.bot.send_message(s["user_id"], f"⌛ Reys jo'nab ketdi, kuzatuv yakunlandi:\n{sub_title(s)}")
            except Exception:
                pass
    subs = storage.all_subs()

    # Bir xil yo'nalish+sana uchun saytga BITTA so'rov
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in subs:
        groups[(s["from_code"], s["to_code"], s["date"])].append(s)

    # So'rovlarni CHECK_INTERVAL davomida teng taqsimlash (lekin MIN_GAP dan tez emas)
    gap = max(MIN_GAP, REQUEST_DELAY, CHECK_INTERVAL * 0.8 / max(len(groups), 1))

    net_fails = 0
    ok_any = False
    for n, ((frm, to, date), group) in enumerate(groups.items()):
        if n > 0:
            # Bir xil ritmda emas — tasodifiy farq bilan
            await asyncio.sleep(gap * random.uniform(0.8, 1.4))
        if is_blocked():
            return
        try:
            trains = await api.get_trains(frm, to, date)
        except BlockedError as e:
            await register_block(context, str(e))
            return
        except NetworkError as e:
            net_fails += 1
            log.warning("Sayt javob bermadi %s→%s %s: %s (%s-marta)", frm, to, date, e, net_fails)
            if net_fails >= NET_FAILS_AS_BLOCK:
                await register_block(context, f"{net_fails} ta so'rov javobsiz qoldi")
                return
            continue
        except Exception as e:
            log.warning("Tekshirishda xato %s→%s %s: %s", frm, to, date, e)
            continue

        net_fails = 0
        if not ok_any:
            ok_any = True
            if block_count:
                log.info("Sayt yana javob beryapti, blok hisoblagichi nolga qaytarildi")
                block_count = 0

        by_key = {t.key: t for t in trains}
        for s in group:
            t = by_key.get(s["train_key"])
            if t is None:
                continue
            seats = t.free_seats
            prev = int(s.get("last_seats") or 0)
            if seats > prev:
                text = (
                    f"🎫 <b>BILET QO'SHILDI!</b>\n\n"
                    f"{html.escape(s['from_name'], quote=False)} → {html.escape(s['to_name'], quote=False)}\n{train_text(t)}\n\n"
                    f"Tezroq oling — boshqalar ham kutyapti!"
                )
                try:
                    await context.bot.send_message(
                        s["user_id"], text, parse_mode=ParseMode.HTML,
                        reply_markup=Kb([
                            [Btn("👉 Saytda sotib olish", url=SITE_URL)],
                            [Btn("🗑 Kuzatuvni to'xtatish", callback_data=f"del:{s['id']}")],
                        ]),
                    )
                    log.info("Xabar yuborildi: user=%s train=%s seats %s→%s",
                             s["user_id"], s["train_key"], prev, seats)
                except Exception as e:
                    log.warning("Xabar yuborilmadi %s: %s", s["user_id"], e)
            if seats != prev:
                storage.update_seats(s["id"], seats)


async def on_shutdown(app: Application) -> None:
    await api.close()


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_shutdown(on_shutdown).build()

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(new_watch, pattern="^new$"),
            CommandHandler("new", new_watch),
        ],
        states={
            FROM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, from_text),
                CallbackQueryHandler(from_pick, pattern=r"^from:\d+$"),
            ],
            TO: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, to_text),
                CallbackQueryHandler(to_pick, pattern=r"^to:\d+$"),
            ],
            DATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, date_text),
                CallbackQueryHandler(date_pick, pattern=r"^date:"),
            ],
            TRAIN: [CallbackQueryHandler(train_pick, pattern=r"^train:\d+$")],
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
    app.add_handler(CommandHandler("stats", stats))

    app.job_queue.run_repeating(check_all, interval=CHECK_INTERVAL, first=10)
    log.info("Bot ishga tushdi. Tekshiruv oralig'i: %s s", CHECK_INTERVAL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
