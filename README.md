# Vibe Tracker

A **single-owner Telegram Mini App** for personal food tracking, morning weight, workouts, and a small "vibecode" tasks list — with AI food recognition (text and photo) powered by Gemini.

Built **solo from an Android phone**: no local IDE, no terminal, no bundler. GitHub web UI + Render dashboard only.

## Features

**Food tab**
- Free-text → Gemini → kcal / protein / fat / carbs per item
- Photo (from Telegram chat or from the Mini App) → Gemini Vision → same output; handles HEIC, extreme panoramas and `IMAGE_PROCESS_FAILED`
- Progress bars: calories (target 2100) and protein (target 135 g), configurable via `/goal` in the bot
- Day navigation (`‹ date ›`) + month calendar — green = both targets met, orange = partial, gray = empty
- Past days are read-only
- **Streak pill** (🔥 N) in the header — consecutive days where both targets were met
- **"↻ Как вчера" button** — copies yesterday's meals into today

**Vibecode tab**
- Tasks / bugs / ideas: add, toggle done, delete

**Gym tab**
- Morning weight: add today's kg, ▲/▼ trend, chips of the last 30 days
- Workouts: note + optional duration in minutes

**Bot (aiogram 3)**
- `/start`, `/goal K P`, `/backup`, `/restore`
- Photo and image-document in chat → auto-recognized
- Forwarding `user_data.json` in chat → restore
- Morning reminder at 08:30 MSK
- Auto-backup of `user_data.json` on every data change (throttled 300 s); a new backup deletes the previous one
- **Auto-pin** the latest backup + **auto-restore from pinned message** on startup if the local disk was wiped

## Architecture

The backend is **one file** — [bot.py](bot.py) — deliberately. No `main.py` / `config.py` / `storage.py` / `api.py` / `gemini_pool.py`. The constraint is: the whole app must deploy to Render Free and be editable via GitHub web UI from a phone.

Inside `bot.py`:
- `Storage` — `asyncio.Lock` around `user_data.json`, throttled auto-backup, delete old backup, auto-restore from pinned message
- `GeminiPool` — a `deque` of API keys, rotates on 429/403, rotates `MODELS` on 400/404
- `/api/*` aiohttp handlers
- `auth_middleware` — validates Telegram `initData` via `safe_parse_webapp_init_data` and compares `user.id` to `ADMIN_ID`
- `/healthz` — for Render health checks
- Startup: `MenuButtonWebApp` pointing to `{WEBAPP_URL}/app`

The frontend is **three flat files** in the repo root, served by the same aiohttp app:
- [index.html](index.html) — Tailwind CDN, telegram-web-app.js, heic2any CDN
- [app.js](app.js) — vanilla JS, `fetch /api/*`, `initData` from `tg?.initData`
- [styles.css](styles.css) — custom CSS on top of Tailwind

## Non-obvious problems solved

These bit me during development and are baked into the code:

1. **HEIC and extreme panoramas** → `sendPhoto` raises `IMAGE_PROCESS_FAILED`. Frontend converts HEIC via `heic2any`, resizes with canvas to JPEG ≤ 1600 px, clamps aspect ratio to 10:1. Backend verifies JPEG/PNG magic bytes and falls back to `sendDocument` if `sendPhoto` still fails.
2. **`<img src="/api/photo/...">` cannot send custom headers** → the auth middleware accepts `initData` from **either** the `X-Telegram-Init-Data` header **or** the `?initData=` query param.
3. **All dates and "today" are MSK (UTC+3), never UTC** — `now_msk()` everywhere: calendar, streak, backup timestamps.
4. **Render Free sleeps after 15 min of inactivity** → time-based cron jobs (e.g. at 23:00) do not fire. Backups run on every data change with a 300 s throttle instead.
5. **Render Free filesystem is ephemeral** → every deploy / restart wipes `user_data.json`. The only persistence is the last `user_data.json` in the Telegram chat. Fix: auto-pin the latest backup message and auto-restore from `chat.pinned_message` on startup.
6. **`TelegramConflictError` on overlapping deploys** — two bot instances poll `getUpdates` at the same time. aiogram retries after 1 s and recovers; workspace "Overlapping Deploy Policy" is set to **Wait**.
7. **Secrets live in env only** — `BOT_TOKEN`, `ADMIN_ID`, `GEMINI_KEYS` never in the repo. `.env` and `user_data*.json` are gitignored.

## Data schema (`user_data.json`)

```json
{
  "version": 1,
  "goals": {"kcal": 2100, "protein": 135},
  "food":        {"YYYY-MM-DD": [{"name","kcal","protein","fat","carbs","time"}]},
  "food_photos": {"YYYY-MM-DD": [{"file_id","caption","time"}]},
  "tasks":       [{"id","title","type":"task|bug|idea","done","created"}],
  "weight":      [{"date":"YYYY-MM-DD","kg"}],
  "workouts":    [{"date":"iso","note","duration_min"}]
}
