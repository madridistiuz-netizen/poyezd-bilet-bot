# Poyezd bilet kuzatuvchi bot 🚆

Telegram bot: tanlangan sana va reysni [eticket.uzrailpass.uz](https://eticket.uzrailpass.uz/uz/home) saytida kuzatib turadi. Kimdir biletini qaytarib, joy bo'shasa, darhol "🎫 BILET QO'SHILDI!" deb xabar yuboradi.

## Qanday ishlaydi

1. Foydalanuvchi **Qayerdan → Qayerga → Sana → Reys** ni tanlaydi.
2. Bot har `CHECK_INTERVAL` soniyada saytning ichki API'sini tekshiradi.
3. Reysdagi bo'sh joylar soni oshsa, xabar yuboradi (vagon turi, joylar soni, narx).
4. Poyezd jo'nab ketgach, kuzatuv avtomatik o'chiriladi.

Bitta yo'nalish va sanani bir nechta odam kuzatsa ham, saytga bitta so'rov ketadi.

## Fayllar

| Fayl | Vazifasi |
|---|---|
| `bot.py` | Telegram bot: menyu, tanlash jarayoni, fon tekshiruvi |
| `railway_api.py` | Sayt API'si bilan ishlash (bekatlar va poyezdlar) |
| `storage.py` | Obunalarni JSON faylda saqlash |

## Railway sozlamalari (Variables)

| O'zgaruvchi | Majburiy | Izoh |
|---|---|---|
| `BOT_TOKEN` | ✅ | @BotFather dan olingan token |
| `ADMIN_ID` | — | Sizning Telegram ID'ingiz (`/stats` uchun) |
| `CHECK_INTERVAL` | — | Tekshiruv oralig'i, soniyada (standart: 90) |
| `REQUEST_DELAY` | — | So'rovlar orasidagi pauza (standart: 3) |
| `DATA_DIR` | — | Ma'lumotlar papkasi. Railway Volume'ni `/app/data` ga ulang va `DATA_DIR=/app/data` qiling |

## Buyruqlar

- `/start` — bosh menyu
- `/new` — yangi kuzatuv
- `/list` — mening kuzatuvlarim
- `/cancel` — bekor qilish
- `/stats` — statistika (faqat admin)

## Lokal ishga tushirish

```bash
pip install -r requirements.txt
BOT_TOKEN=xxx python bot.py
```

## Eslatma

- Tekshiruv oralig'ini 60 soniyadan kam qilmang: sayt tez-tez kelgan so'rovlarni vaqtincha bloklaydi ("Temporarily blocked!").
- Bot chiptani sotib olmaydi, faqat xabar beradi.
