# Marufxon Speaking - random bot

Telegram bot: speaking mock test uchun ro'yxatga olish va izoh/bot orqali yozganlar orasidan tasodifiy ishtirokchi tanlash.

- Python 3.12, [aiogram 3](https://docs.aiogram.dev/)
- Baza: `DATABASE_URL` (Postgres/Neon) bo'lsa Postgres, bo'lmasa lokal SQLite
- Render'da webhook rejimida ishlaydi (`RENDER_EXTERNAL_URL`), lokalda polling

## Sozlamalar (environment)
| Nomi | Izoh |
|---|---|
| `BOT_TOKEN` | @BotFather tokeni |
| `ADMIN_IDS` | Superadmin Telegram ID (vergul bilan). Adminlarni botda `/addadmin` bilan qo'shadi |
| `CHANNEL_ID`, `CHANNEL_LINK` | Kanal (`@username`) va uning linki. Bot kanalda va muhokama guruhida admin bo'lishi kerak |
| `DATABASE_URL` | Postgres (Neon) manzili |

## Lokal ishga tushirish
```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # to'ldiring
.venv/bin/python bot.py
```
Token va `.env` repoga qo'yilmaydi.
