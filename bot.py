"""Poyezd bilet kuzatuvchi Telegram bot.

Foydalanuvchi yo'nalish, sana va reysni tanlaydi. Bot har CHECK_INTERVAL soniyada
eticket.uzrailpass.uz ni tekshiradi va reysda bo'sh joy paydo bo'lsa xabar yuboradi.
"""

import asyncio
import html
import json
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

# Tungi tanaffus: shu soatlar oralig'ida saytga so'rov yuborilmaydi
QUIET_START = int(os.getenv("QUIET_START", "23"))   # 23:00 dan
QUIET_END = int(os.getenv("QUIET_END", "7"))        # 07:00 gacha

# Sana qanchalik uzoq bo'lsa, shunchalik kam tekshiriladi: (kungacha, daqiqa)
DISTANCE_TIERS = [(1, 5), (3, 10), (7, 20), (10_000, 30)]

# "Issiq" vaqtlar — bilet/vagon qo'shiladigan payt. Shu oraliqda hamma reys tez tekshiriladi.
HOT_WINDOW_MIN = int(os.getenv("HOT_WINDOW_MIN", "20"))  # issiq vaqtdan ±20 daqiqa
HOT_MIN_COUNT = int(os.getenv("HOT_MIN_COUNT", "2"))     # vaqt nechta turli kunda takrorlansa "issiq" bo'ladi
# Qo'lda berilgan issiq vaqtlar, masalan: HOT_TIMES=08:00,12:30
HOT_TIMES = [t.strip() for t in os.getenv("HOT_TIMES", "").split(",") if t.strip()]
HOT_FILE = storage.DATA_DIR / "hot_times.json"

last_checked: dict[tuple, datetime] = {}   # (from, to, date) -> oxirgi tekshiruv vaqti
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


BLOCK_FILE = storage.DATA_DIR / "block_state.json"


def _save_block_state() -> None:
    try:
        storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
        BLOCK_FILE.write_text(json.dumps({
            "blocked_until": blocked_until.isoformat() if blocked_until else None,
            "block_count": block_count,
        }), encoding="utf-8")
    except OSError as e:
        log.warning("Blok holatini saqlab bo'lmadi: %s", e)


def _load_block_state() -> None:
    """Qayta ishga tushganda blok holatini tiklaydi — hisoblagich nolga qaytmasin."""
    global blocked_until, block_count
    try:
        data = json.loads(BLOCK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    block_count = int(data.get("block_count") or 0)
    if data.get("blocked_until"):
        blocked_until = datetime.fromisoformat(data["blocked_until"])
    if is_blocked():
        log.info("Oldingi blok davom etmoqda: %s gacha (%s-marta)",
                 blocked_until.strftime("%H:%M"), block_count)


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
    _save_block_state()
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
    ud["picked"] = []
    await wait.edit_text(trains_header(ud), parse_mode=ParseMode.HTML, reply_markup=trains_keyboard(ud))
    return TRAIN


def trains_header(ud: dict) -> str:
    d = datetime.fromisoformat(ud["date"]).strftime("%d.%m.%Y")
    n = len(ud.get("picked") or [])
    return (f"<b>{html.escape(ud['from']['name'], quote=False)} → {html.escape(ud['to']['name'], quote=False)}</b>, {d}\n\n"
            f"Qaysi reyslarni kuzatay? Bir nechtasini belgilashingiz mumkin — "
            f"qaysi birida joy chiqsa, xabar beraman.\n\nTanlangan: <b>{n}</b> ta")


def trains_keyboard(ud: dict) -> Kb:
    picked = set(ud.get("picked") or [])
    kb = []
    for i, t in enumerate(ud["trains"]):
        mark = "☑️" if i in picked else "⬜️"
        seats = f"{t.free_seats} joy" if t.free_seats else "joy yo'q"
        kb.append([Btn(f"{mark} {t.dep_time}  {t.number} {t.brand} — {seats}", callback_data=f"train:{i}")])
    all_on = len(picked) == len(ud["trains"])
    kb.append([Btn("◻️ Hammasini olib tashlash" if all_on else "✅ Hammasini belgilash", callback_data="tall")])
    if picked:
        kb.append([Btn(f"▶️ Kuzatishni boshlash ({len(picked)} ta)", callback_data="tdone")])
    return Kb(kb)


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
    """Reysni belgilash / belgini olib tashlash."""
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    if "trains" not in ud:
        await q.edit_message_text("Ro'yxat eskirgan, qaytadan boshlang.", reply_markup=MAIN_KB)
        return ConversationHandler.END
    picked = ud.setdefault("picked", [])
    if q.data == "tall":
        picked[:] = [] if len(picked) == len(ud["trains"]) else list(range(len(ud["trains"])))
    else:
        i = int(q.data.split(":")[1])
        if i in picked:
            picked.remove(i)
        else:
            picked.append(i)
    await q.edit_message_text(trains_header(ud), parse_mode=ParseMode.HTML, reply_markup=trains_keyboard(ud))
    return TRAIN


async def trains_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Belgilangan barcha reyslarni kuzatuvga qo'shadi."""
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    picked = sorted(ud.get("picked") or [])
    if "trains" not in ud or not picked:
        await q.edit_message_text("Hech qaysi reys tanlanmadi.", reply_markup=MAIN_KB)
        return ConversationHandler.END

    added, existed = [], 0
    for i in picked:
        t: Train = ud["trains"][i]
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
            existed += 1
        else:
            added.append(t)

    d = datetime.fromisoformat(ud["date"]).strftime("%d.%m.%Y")
    lines = [f"✅ <b>Kuzatuv boshlandi</b> — {d}\n"]
    for t in added:
        seats = f"hozir {t.free_seats} joy bor" if t.free_seats else "hozir joy yo'q"
        lines.append(f"🚆 {t.dep_time}  {html.escape(t.number, quote=False)} {html.escape(t.brand, quote=False)} — {seats}")
    if not added:
        lines = [f"ℹ️ Tanlangan reyslar ({d}) allaqachon kuzatuvda."]
    else:
        if existed:
            lines.append(f"\n({existed} ta reys oldindan kuzatuvda edi)")
        lines.append("\nQaysi birida joy chiqsa — darhol xabar beraman 🔔")

    # Shu yo'nalishda boshqa sanani tez qo'shish uchun yo'nalishni eslab qolamiz
    route = {"from": ud["from"], "to": ud["to"]}
    ud.clear()
    ud["last_route"] = route
    kb = Kb([[Btn("📅 Shu yo'nalishda boshqa sana qo'shish", callback_data="moredate")]]
            + list(MAIN_KB.inline_keyboard))
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)
    return ConversationHandler.END


async def more_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Oxirgi yo'nalish uchun yangi sana tanlash."""
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    route = ud.get("last_route")
    if not route:
        await q.edit_message_text("Yo'nalish topilmadi, qaytadan boshlang.", reply_markup=MAIN_KB)
        return ConversationHandler.END
    ud["from"], ud["to"] = route["from"], route["to"]
    await q.edit_message_text(
        f"<b>{html.escape(route['from']['name'], quote=False)} → {html.escape(route['to']['name'], quote=False)}</b>\n\n"
        f"Qaysi sana? (yoki o'zingiz yozing: 25.12.2026)",
        parse_mode=ParseMode.HTML, reply_markup=date_keyboard(),
    )
    return DATE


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


async def hot_times_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bilet qo'shilgan vaqtlar statistikasi (faqat admin)."""
    if update.effective_user.id != ADMIN_ID:
        return
    data = _load_hot()
    lines = ["🕒 <b>Bilet qo'shilgan vaqtlar</b> (10 daqiqalik bo'laklar)\n"]
    if data:
        for slot, days in sorted(data.items(), key=lambda x: (-len(x[1]), x[0]))[:20]:
            mark = " 🔥" if len(days) >= HOT_MIN_COUNT else ""
            lines.append(f"{slot} — {len(days)} xil kunda{mark}")
    else:
        lines.append("Hali ma'lumot yo'q.")
    if HOT_TIMES:
        lines.append(f"\nQo'lda berilgan: {', '.join(HOT_TIMES)}")
    lines.append(f"\n🔥 belgili vaqtlarda (±{HOT_WINDOW_MIN} daqiqa) barcha reyslar har "
                 f"{CHECK_INTERVAL // 60} daqiqada tekshiriladi.")
    lines.append(f"🌙 {QUIET_START:02d}:00–{QUIET_END:02d}:00 oralig'ida tekshiruv yo'q.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ───────────────────────── Kuzatuv (fon jarayoni) ─────────────────────────

def _departure_dt(s: dict) -> datetime | None:
    try:
        return datetime.strptime(s["departure"], "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
    except (ValueError, KeyError):
        return None


# ───────────────────────── Tekshiruv jadvali ─────────────────────────

def is_quiet(now: datetime) -> bool:
    h = now.hour
    if QUIET_START > QUIET_END:          # 23 → 7 (yarim tundan o'tadi)
        return h >= QUIET_START or h < QUIET_END
    return QUIET_START <= h < QUIET_END


def _load_hot() -> dict[str, list[str]]:
    """{"08:10": ["2026-12-16", "2026-12-17"], ...} — qaysi kunlarda shu vaqtda bilet qo'shilgan."""
    try:
        data = json.loads(HOT_FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, list)}
    except (OSError, ValueError, AttributeError):
        return {}


def record_hot_time(now: datetime) -> None:
    """Bilet qo'shilgan vaqtni 10 daqiqalik bo'lak sifatida eslab qoladi (masalan 08:10).
    Bir kunda bir bo'lak bir marta hisoblanadi — "issiq" bo'lishi uchun turli kunlarda takrorlanishi kerak."""
    slot = f"{now.hour:02d}:{now.minute // 10 * 10:02d}"
    day = now.date().isoformat()
    data = _load_hot()
    days = data.setdefault(slot, [])
    if day in days:
        return
    days.append(day)
    data[slot] = days[-30:]  # oxirgi 30 kun yetarli
    try:
        storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
        HOT_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        log.warning("Issiq vaqtni saqlab bo'lmadi: %s", e)
    log.info("Bilet qo'shilgan vaqt eslab qolindi: %s (%s xil kunda)", slot, len(data[slot]))


def hot_slots() -> list[str]:
    learned = [k for k, v in _load_hot().items() if len(v) >= HOT_MIN_COUNT]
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
    """Reys sanasigacha qancha qolganiga qarab tekshiruv oralig'i."""
    base = timedelta(seconds=CHECK_INTERVAL)
    if hot:
        return base
    try:
        days = (datetime.fromisoformat(date_iso).date() - now.date()).days
    except ValueError:
        return base
    for max_days, minutes in DISTANCE_TIERS:
        if days <= max_days:
            return max(base, timedelta(minutes=minutes))
    return base


def is_due(key: tuple, now: datetime, hot: bool) -> bool:
    last = last_checked.get(key)
    if last is None:
        return True
    # 30 soniya zaxira: job har CHECK_INTERVAL da ishlaydi, kichik kechikish tekshiruvni o'tkazib yubormasin
    return now - last >= interval_for(key[2], now, hot) - timedelta(seconds=30)


async def check_all(context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_blocked():
        return  # sayt bloklagan, kutyapmiz
    if is_quiet(datetime.now(TZ)):
        return  # tungi tanaffus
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

    # Faqat vaqti kelgan guruhlar (uzoq sanalar kamroq, issiq vaqtda hammasi)
    hot = in_hot_window(now)
    groups = {k: v for k, v in groups.items() if is_due(k, now, hot)}
    for k in list(last_checked):
        if k not in {(x["from_code"], x["to_code"], x["date"]) for x in subs}:
            last_checked.pop(k, None)
    if not groups:
        return
    log.info("Tekshiruv: %s ta yo'nalish%s", len(groups), " (issiq vaqt)" if hot else "")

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
        last_checked[(frm, to, date)] = datetime.now(TZ)
        if not ok_any:
            ok_any = True
            if block_count:
                log.info("Sayt yana javob beryapti, blok hisoblagichi nolga qaytarildi")
                block_count = 0
                _save_block_state()

        by_key = {t.key: t for t in trains}
        seats_added = False
        for s in group:
            t = by_key.get(s["train_key"])
            if t is None:
                continue
            seats = t.free_seats
            prev = int(s.get("last_seats") or 0)
            if seats > prev:
                seats_added = True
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

        if seats_added:
            record_hot_time(datetime.now(TZ))


async def on_shutdown(app: Application) -> None:
    await api.close()


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_shutdown(on_shutdown).build()

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(new_watch, pattern="^new$"),
            CommandHandler("new", new_watch),
            CallbackQueryHandler(more_date, pattern="^moredate$"),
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
            TRAIN: [
                CallbackQueryHandler(train_pick, pattern=r"^(train:\d+|tall)$"),
                CallbackQueryHandler(trains_done, pattern=r"^tdone$"),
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
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("vaqtlar", hot_times_cmd))

    _load_block_state()
    app.job_queue.run_repeating(check_all, interval=CHECK_INTERVAL, first=10)
    log.info("Bot ishga tushdi. Tekshiruv oralig'i: %s s", CHECK_INTERVAL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
