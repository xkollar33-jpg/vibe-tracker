import asyncio
import base64
import json
import logging
import os
import re
import time
from collections import deque
from datetime import datetime, timezone, timedelta

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from aiogram.utils.web_app import safe_parse_webapp_init_data
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("vibe-tracker")

# --- КОНФИГУРАЦИЯ ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))

raw_keys = os.getenv("GEMINI_KEYS", "")
keys_list = [k.strip() for k in raw_keys.split(",") if k.strip()]
for i in range(1, 10):
    k = os.getenv(f"GEMINI_KEY_{i}", "").strip()
    if k and k not in keys_list:
        keys_list.append(k)

MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemma-4-31b-it",
    "gemini-2.0-flash",
]
DATA_FILE = "user_data.json"
BACKUP_THROTTLE = 300
MSK = timezone(timedelta(hours=3))

PHOTO_CACHE_TTL = 3600
PHOTO_CACHE_MAX = 60
PHOTO_MAX_BYTES = 8 * 1024 * 1024
_photo_cache: dict[str, tuple[bytes, float]] = {}


def now_msk() -> datetime:
    return datetime.now(MSK)


def today_str() -> str:
    return now_msk().strftime("%Y-%m-%d")


def _parse_date(s: str | None) -> str:
    if not s:
        return today_str()
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except Exception:
        return today_str()


def compute_streak(snap: dict) -> int:
    goals = snap.get("goals", {"kcal": 2100, "protein": 135})
    tk = goals.get("kcal", 2100)
    tp = goals.get("protein", 135)
    food = snap.get("food", {})

    def met(day_key: str) -> bool:
        items = food.get(day_key, [])
        if not items:
            return False
        k = sum(i.get("kcal", 0) for i in items)
        p = sum(i.get("protein", 0) for i in items)
        return k >= tk and p >= tp

    today = now_msk()
    today_key = today.strftime("%Y-%m-%d")
    day = today if met(today_key) else today - timedelta(days=1)

    streak = 0
    for _ in range(3650):
        key = day.strftime("%Y-%m-%d")
        if met(key):
            streak += 1
            day = day - timedelta(days=1)
        else:
            break
    return streak


def _has_any_data(d: dict) -> bool:
    return bool(
        d.get("food") or d.get("food_photos") or d.get("tasks")
        or d.get("weight") or d.get("workouts")
    )


# --- 1. ХРАНИЛИЩЕ ---
class Storage:
    def __init__(self, path: str):
        self.path = path
        self.lock = asyncio.Lock()
        self.bot: Bot | None = None
        self.last_backup_ts = 0.0
        self.last_backup_msg_id: int | None = None
        self.pending_backup = False
        self.data = self._default_data()

    def _default_data(self) -> dict:
        return {
            "version": 1,
            "goals": {"kcal": 2100, "protein": 135},
            "food": {},
            "food_photos": {},
            "tasks": [],
            "weight": [],
            "workouts": [],
        }

    async def load(self):
        async with self.lock:
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    base = self._default_data()
                    base.update(loaded)
                    if "goals" not in base or not isinstance(base["goals"], dict):
                        base["goals"] = {"kcal": 2100, "protein": 135}
                    if "food_photos" not in base:
                        base["food_photos"] = {}
                    self.data = base
                    logger.info("База загружена из %s", self.path)
                except Exception as e:
                    logger.error("Ошибка чтения %s: %s", self.path, e)

    async def try_restore_from_pin(self) -> bool:
        """Если на диске нет базы — поднимаем из запиненного сообщения в чате."""
        if not self.bot:
            return False

        try:
            chat = await self.bot.get_chat(ADMIN_ID)
            pinned = chat.pinned_message
        except Exception as e:
            logger.warning("auto-restore: get_chat failed: %s", e)
            return False

        if not pinned:
            logger.info("auto-restore: нет закреплённого сообщения")
            return False

        doc = pinned.document
        if not doc or "user_data" not in (doc.file_name or ""):
            logger.info("auto-restore: закреплённое сообщение — не бэкап")
            return False

        try:
            raw = await _download_file_bytes(self.bot, doc.file_id)
            new_data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            logger.error("auto-restore: download/parse failed: %s", e)
            return False

        async with self.lock:
            base = self._default_data()
            base.update(new_data)
            if "food_photos" not in base:
                base["food_photos"] = {}
            self.data = base
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)

        logger.info(
            "auto-restore: база восстановлена из закреплённого бэкапа (msg_id=%s)",
            pinned.message_id,
        )
        return True

    async def snapshot(self) -> dict:
        async with self.lock:
            return json.loads(json.dumps(self.data))

    async def update(self, mutator_fn, force_backup: bool = False):
        async with self.lock:
            mutator_fn(self.data)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8")
        asyncio.create_task(self._schedule_backup(payload, force=force_backup))

    async def replace(self, new_data: dict):
        async with self.lock:
            base = self._default_data()
            base.update(new_data)
            if "food_photos" not in base:
                base["food_photos"] = {}
            self.data = base
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8")
        asyncio.create_task(self._schedule_backup(payload, force=True))

    async def _schedule_backup(self, payload: bytes, force: bool = False):
        if not self.bot:
            return
        now = time.time()
        elapsed = now - self.last_backup_ts

        if not force and elapsed < BACKUP_THROTTLE:
            if self.pending_backup:
                return
            self.pending_backup = True
            await asyncio.sleep(BACKUP_THROTTLE - elapsed)
            self.pending_backup = False
            async with self.lock:
                payload = json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8")

        try:
            doc = BufferedInputFile(payload, filename="user_data.json")
            caption = f"Авто-бэкап ({now_msk().strftime('%d.%m %H:%M')} МСК)"
            sent = await self.bot.send_document(ADMIN_ID, doc, caption=caption)
            self.last_backup_ts = time.time()
            old_msg_id = self.last_backup_msg_id
            self.last_backup_msg_id = sent.message_id
            logger.info("Бэкап отправлен в Telegram (msg_id=%s)", sent.message_id)

            # Пинимаем новый бэкап — Telegram сам снимет пин со старого
            try:
                await self.bot.pin_chat_message(
                    chat_id=ADMIN_ID,
                    message_id=sent.message_id,
                    disable_notification=True,
                )
                logger.info("Бэкап запинен (msg_id=%s)", sent.message_id)
            except Exception as pe:
                logger.warning("Не удалось запинить бэкап: %s", pe)

            if old_msg_id and old_msg_id != sent.message_id:
                try:
                    await self.bot.delete_message(ADMIN_ID, old_msg_id)
                    logger.info("Удалён предыдущий бэкап (msg_id=%s)", old_msg_id)
                except Exception as de:
                    logger.debug("Не удалось удалить старый бэкап (msg_id=%s): %s", old_msg_id, de)
        except Exception as e:
            logger.error("Ошибка отправки бэкапа: %s", e)


storage = Storage(DATA_FILE)


# --- 2. GEMINI POOL ---
class ServiceUnavailableError(Exception):
    pass


class GeminiPool:
    def __init__(self, keys: list[str]):
        self.keys = deque(keys)
        self.lock = asyncio.Lock()

    async def analyze_food(
        self,
        text: str = "",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        hint: str = "",
    ) -> list[dict]:
        if not self.keys:
            raise ServiceUnavailableError("Не заданы ключи GEMINI_KEYS в настройках Render.")

        if image_bytes:
            extra = f" Подсказка пользователя: {hint.strip()}." if hint and hint.strip() else ""
            prompt = (
                "Ты нутрициолог. Внимательно рассмотри фото еды/блюда. "
                "Определи все продукты на фото, оцени примерную порцию/вес и КБЖУ. "
                f"{extra} "
                "Верни СТРОГО валидный JSON без пояснений и без markdown в формате: "
                '{"items": [{"name": "Название и порция", "kcal": 250, '
                '"protein": 20.5, "fat": 10.0, "carbs": 15.0}]}. '
                "Если на фото не еда — верни {\"items\": []}."
            )
        else:
            prompt = (
                "Ты нутрициолог. Оцени калорийность и БЖУ блюд из текста пользователя. "
                "Верни СТРОГО валидный JSON без пояснений в формате: "
                '{"items": [{"name": "Название", "kcal": 250, "protein": 20.5, '
                '"fat": 10.0, "carbs": 15.0}]}. '
                f"Текст: {text}"
            )

        parts = [{"text": prompt}]
        if image_bytes:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            parts.append({
                "inlineData": {
                    "mimeType": mime_type or "image/jpeg",
                    "data": b64,
                }
            })

        async with self.lock:
            attempts = len(self.keys) * len(MODELS)
            last_err = "Все ключи исчерпали лимит"

            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60)
            ) as session:
                for _ in range(attempts):
                    key = self.keys[0]
                    model = MODELS[0]
                    url = (
                        f"https://generativelanguage.googleapis.com/v1beta/"
                        f"models/{model}:generateContent?key={key}"
                    )
                    body = {
                        "contents": [{"parts": parts}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.2,
                        },
                    }

                    try:
                        async with session.post(url, json=body) as resp:
                            if resp.status in (429, 403):
                                last_err = f"HTTP {resp.status} на ключе ...{key[-4:]}"
                                self.keys.rotate(-1)
                                continue
                            if resp.status in (400, 404):
                                last_err = f"Модель {model} не подошла (HTTP {resp.status})"
                                MODELS.append(MODELS.pop(0))
                                continue
                            if resp.status != 200:
                                last_err = f"Ошибка API {resp.status}"
                                self.keys.rotate(-1)
                                continue

                            res_json = await resp.json()
                            raw_text = res_json["candidates"][0]["content"]["parts"][0]["text"]
                            cleaned = re.sub(
                                r"^```(?::json)?\s*|\s*```$",
                                "",
                                raw_text.strip(),
                                flags=re.IGNORECASE,
                            )
                            parsed = json.loads(cleaned)

                            if (
                                not isinstance(parsed, dict)
                                or "items" not in parsed
                                or not isinstance(parsed["items"], list)
                            ):
                                raise ValueError("Неверная структура JSON от модели")

                            items = []
                            for it in parsed["items"]:
                                items.append({
                                    "name": str(it.get("name", "Блюдо")),
                                    "kcal": round(float(it.get("kcal", 0))),
                                    "protein": round(float(it.get("protein", 0)), 1),
                                    "fat": round(float(it.get("fat", 0)), 1),
                                    "carbs": round(float(it.get("carbs", 0)), 1),
                                    "time": now_msk().strftime("%H:%M"),
                                })
                            return items
                    except Exception as e:
                        last_err = str(e)
                        self.keys.rotate(-1)

            raise ServiceUnavailableError(
                f"ИИ временно недоступен ({last_err}). Попробуй через минуту."
            )


gemini_pool = GeminiPool(keys_list)


# --- 3. БОТ ---
router = Router()


@router.message(Command("start"))
async def cmd_start(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("🚫 Доступ запрещён.")
        return

    app_url = f"{WEBAPP_URL}/app" if WEBAPP_URL else ""
    kb = None
    if app_url.startswith("https://"):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(
                    text="🚀 Открыть Vibe Tracker",
                    web_app=WebAppInfo(url=app_url),
                )
            ]]
        )

    await message.answer(
        "👋 *Vibe Tracker готов к работе!*\n\n"
        "• Жми кнопку ниже или синюю кнопку *«Трекер»* слева от поля ввода.\n"
        "• Отправь *фото еды* (можно с подписью) — ИИ распознает КБЖУ.\n"
        "• `/backup` — принудительно сохранить базу в чат.\n"
        "• `/restore` — инструкция по восстановлению.\n"
        "• `/goal 2200 140` — изменить цель по калориям и белку.",
        reply_markup=kb,
        parse_mode="Markdown",
    )


@router.message(Command("goal"))
async def cmd_goal(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Формат: `/goal 2100 135`", parse_mode="Markdown")
        return
    kcal, protein = int(parts[1]), int(parts[2])
    await storage.update(lambda d: d.update({"goals": {"kcal": kcal, "protein": protein}}))
    await message.answer(
        f"✅ Новая цель: *{kcal} ккал* / *{protein} г белка*",
        parse_mode="Markdown",
    )


@router.message(Command("backup"))
async def cmd_backup(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await storage.update(lambda d: None, force_backup=True)


@router.message(Command("restore"))
async def cmd_restore(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "📌 Просто перешли сюда файл `user_data.json` из прошлых бэкапов.\n"
        "Последний бэкап всегда закреплён в чате — просто перешли его.",
        parse_mode="Markdown",
    )


def _detect_mime(raw: bytes, default: str = "image/jpeg") -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b"ftypheic" in raw[:32] or b"ftypheix" in raw[:32] or b"ftypmif1" in raw[:32]:
        return "image/heic"
    return default


async def _download_file_bytes(bot: Bot, file_id: str) -> bytes:
    tg_file = await bot.get_file(file_id)
    bio = await bot.download_file(tg_file.file_path)
    return bio.getvalue() if hasattr(bio, "getvalue") else bio.read()


def _format_recognized(items: list[dict]) -> str:
    lines = ["📸 Распознано по фото:"]
    for it in items:
        lines.append(
            f"• {it['name']}: {it['kcal']} ккал "
            f"(Б {it['protein']} / Ж {it['fat']} / У {it['carbs']})"
        )
    tk = round(sum(i["kcal"] for i in items))
    tp = round(sum(i["protein"] for i in items), 1)
    lines.append(f"\nДобавлено: {tk} ккал, Б {tp} г")
    return "\n".join(lines)


async def _handle_photo_file(message, bot, file_id, raw, mime_type, hint):
    t = today_str()
    entry = {
        "file_id": file_id,
        "caption": hint,
        "time": now_msk().strftime("%H:%M"),
    }
    await storage.update(
        lambda d: d.setdefault("food_photos", {}).setdefault(t, []).append(entry)
    )

    try:
        items = await gemini_pool.analyze_food(
            image_bytes=raw, mime_type=mime_type, hint=hint
        )
    except Exception as e:
        logger.warning("recognize photo failed: %s", e)
        await message.answer(
            "📸 Фото сохранено, но ИИ не смог распознать. "
            "Отправь фото ещё раз с подписью (что это/вес) "
            "или уточни через кнопку ✎ в приложении."
        )
        return

    if not items:
        await message.answer(
            "📸 Фото сохранено, но еда на фото не распознана. "
            "Отправь с подписью или уточни через ✎ в приложении."
        )
        return

    await storage.update(lambda d: d["food"].setdefault(t, []).extend(items))
    await message.answer(_format_recognized(items))


@router.message(F.photo)
async def on_photo(message: Message, bot: Bot):
    if message.from_user.id != ADMIN_ID:
        return
    file_id = message.photo[-1].file_id
    hint = (message.caption or "").strip()[:300]
    try:
        raw = await _download_file_bytes(bot, file_id)
    except Exception as e:
        await message.answer(f"❌ Не удалось скачать фото: {e}")
        return
    mime = _detect_mime(raw, "image/jpeg")
    await _handle_photo_file(message, bot, file_id, raw, mime, hint)


@router.message(F.document)
async def handle_restore_doc(message: Message, bot: Bot):
    if message.from_user.id != ADMIN_ID:
        return
    doc = message.document
    if not doc:
        return

    if doc.file_name and "user_data" in doc.file_name:
        try:
            raw = await _download_file_bytes(bot, doc.file_id)
            new_data = json.loads(raw.decode("utf-8"))
            await storage.replace(new_data)
            await message.answer("✅ Данные успешно восстановлены из файла!")
        except Exception as e:
            await message.answer(f"❌ Ошибка восстановления: {e}")
        return

    mime = doc.mime_type or ""
    name = (doc.file_name or "").lower()
    is_image = (
        mime.startswith("image/")
        or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"))
    )
    if is_image:
        hint = (message.caption or "").strip()[:300]
        try:
            raw = await _download_file_bytes(bot, doc.file_id)
        except Exception as e:
            await message.answer(f"❌ Не удалось скачать файл: {e}")
            return
        detected = _detect_mime(raw, mime or "image/jpeg")
        await _handle_photo_file(message, bot, doc.file_id, raw, detected, hint)


# --- 4. MIDDLEWARE + API ---
@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)

    init_data = (
        request.headers.get("X-Telegram-Init-Data")
        or request.query.get("initData", "")
    )
    if not init_data:
        return web.json_response({"error": "Missing initData"}, status=401)

    try:
        parsed = safe_parse_webapp_init_data(token=BOT_TOKEN, init_data=init_data)
    except Exception:
        return web.json_response({"error": "Invalid initData signature"}, status=401)

    if not parsed.user or parsed.user.id != ADMIN_ID:
        return web.json_response({"error": "Forbidden"}, status=403)

    return await handler(request)


async def build_meals_payload(date_str: str | None = None) -> dict:
    snap = await storage.snapshot()
    t = _parse_date(date_str)
    meals = snap["food"].get(t, [])
    goals = snap.get("goals", {"kcal": 2100, "protein": 135})
    total_kcal = round(sum(m.get("kcal", 0) for m in meals))
    total_protein = round(sum(m.get("protein", 0) for m in meals), 1)
    return {
        "date": t,
        "today": today_str(),
        "meals": meals,
        "total_kcal": total_kcal,
        "total_protein": total_protein,
        "target_kcal": goals["kcal"],
        "target_protein": goals["protein"],
        "streak": compute_streak(snap),
    }


async def api_get_meals(request: web.Request):
    date = request.query.get("date")
    return web.json_response(await build_meals_payload(date))


async def api_post_meals(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad JSON"}, status=400)

    text = str(body.get("text", "")).strip()
    if not text:
        return web.json_response({"error": "Пустой запрос"}, status=400)

    try:
        items = await gemini_pool.analyze_food(text=text)
    except ServiceUnavailableError as e:
        return web.json_response({"error": str(e)}, status=503)

    t = today_str()

    def mutator(d):
        d["food"].setdefault(t, []).extend(items)

    await storage.update(mutator)
    return web.json_response(await build_meals_payload(t))


async def api_copy_yesterday(request: web.Request):
    today = today_str()
    yesterday = (now_msk() - timedelta(days=1)).strftime("%Y-%m-%d")
    snap = await storage.snapshot()
    y_meals = snap.get("food", {}).get(yesterday, [])
    if not y_meals:
        return web.json_response({"error": "Вчера не было приёмов пищи"}, status=404)

    now_time = now_msk().strftime("%H:%M")

    def mutator(d):
        target = d["food"].setdefault(today, [])
        for m in y_meals:
            target.append({
                "name": m.get("name", ""),
                "kcal": m.get("kcal", 0),
                "protein": m.get("protein", 0),
                "fat": m.get("fat", 0),
                "carbs": m.get("carbs", 0),
                "time": now_time,
            })

    await storage.update(mutator)
    return web.json_response(await build_meals_payload(today))


async def api_delete_meal(request: web.Request):
    idx = int(request.match_info["idx"])
    t = _parse_date(request.query.get("date"))

    def mutator(d):
        lst = d["food"].get(t, [])
        if 0 <= idx < len(lst):
            lst.pop(idx)

    await storage.update(mutator)
    return web.json_response(await build_meals_payload(t))


# --- ФОТО ---
async def api_get_photos(request: web.Request):
    snap = await storage.snapshot()
    date = _parse_date(request.query.get("date"))
    return web.json_response({
        "date": date,
        "photos": snap.get("food_photos", {}).get(date, []),
    })


async def api_delete_photo(request: web.Request):
    idx = int(request.match_info["idx"])
    t = _parse_date(request.query.get("date"))

    def mutator(d):
        lst = d.setdefault("food_photos", {}).get(t, [])
        if 0 <= idx < len(lst):
            lst.pop(idx)

    await storage.update(mutator)
    snap = await storage.snapshot()
    return web.json_response({"photos": snap.get("food_photos", {}).get(t, [])})


async def api_photo_proxy(request: web.Request):
    file_id = request.match_info["file_id"]
    now = time.time()
    cached = _photo_cache.get(file_id)

    if cached and now - cached[1] < PHOTO_CACHE_TTL:
        data = cached[0]
    else:
        if storage.bot is None:
            raise web.HTTPServiceUnavailable()
        try:
            data = await _download_file_bytes(storage.bot, file_id)
        except Exception as e:
            logger.warning("photo proxy failed for %s: %s", file_id, e)
            raise web.HTTPNotFound()

        _photo_cache[file_id] = (data, now)
        if len(_photo_cache) > PHOTO_CACHE_MAX:
            oldest = min(_photo_cache.items(), key=lambda kv: kv[1][1])[0]
            _photo_cache.pop(oldest, None)

    mime = _detect_mime(data, "image/jpeg")
    return web.Response(
        body=data,
        content_type=mime,
        headers={"Cache-Control": "private, max-age=3600"},
    )


async def api_photo_upload(request: web.Request):
    if storage.bot is None:
        return web.json_response({"error": "bot not ready"}, status=503)

    try:
        post = await request.post()
    except Exception:
        return web.json_response({"error": "Bad form data"}, status=400)

    field = post.get("file")
    if field is None:
        return web.json_response({"error": "file required"}, status=400)

    hint_raw = post.get("hint", "")
    hint = str(hint_raw).strip()[:300] if hint_raw else ""

    try:
        raw = field.file.read()
    except Exception:
        return web.json_response({"error": "cannot read file"}, status=400)

    if not raw:
        return web.json_response({"error": "empty file"}, status=400)
    if len(raw) > PHOTO_MAX_BYTES:
        return web.json_response({"error": "file too large"}, status=413)

    is_jpeg = raw.startswith(b"\xff\xd8\xff")
    is_png = raw.startswith(b"\x89PNG\r\n\x1a\n")
    if not (is_jpeg or is_png):
        return web.json_response(
            {"error": "Формат не поддерживается (нужен JPEG/PNG)."},
            status=400,
        )

    mime = "image/png" if is_png else "image/jpeg"
    caption = "📷 Фото из Mini App" + (f"\n{hint}" if hint else "")

    file_id = None
    try:
        sent = await storage.bot.send_photo(
            ADMIN_ID,
            BufferedInputFile(raw, filename="food.jpg"),
            caption=caption[:1024],
        )
        file_id = sent.photo[-1].file_id
    except Exception as e:
        if "IMAGE_PROCESS_FAILED" in str(e):
            try:
                sent_doc = await storage.bot.send_document(
                    ADMIN_ID,
                    BufferedInputFile(raw, filename="food.jpg"),
                    caption=(caption + " (документом)")[:1024],
                )
                file_id = sent_doc.document.file_id
            except Exception as e2:
                logger.exception("send_document fallback failed")
                return web.json_response({"error": f"Telegram error: {e2}"}, status=500)
        else:
            logger.exception("send_photo failed")
            return web.json_response({"error": f"Telegram error: {e}"}, status=500)

    t = today_str()
    entry = {
        "file_id": file_id,
        "caption": hint,
        "time": now_msk().strftime("%H:%M"),
    }
    await storage.update(
        lambda d: d.setdefault("food_photos", {}).setdefault(t, []).append(entry)
    )

    recognized_items = []
    recognize_error = None
    try:
        recognized_items = await gemini_pool.analyze_food(
            image_bytes=raw, mime_type=mime, hint=hint
        )
    except Exception as e:
        logger.warning("photo upload recognize failed: %s", e)
        recognize_error = str(e)

    if recognized_items:
        await storage.update(
            lambda d: d["food"].setdefault(t, []).extend(recognized_items)
        )
    elif not recognize_error:
        recognize_error = "ИИ не нашёл еду на фото — уточни описание ✎"

    return web.json_response({
        "ok": True,
        "file_id": file_id,
        "recognized": bool(recognized_items),
        "items": recognized_items,
        "error": recognize_error,
        "meals": await build_meals_payload(t),
        "photos": {"date": t, "photos": (await storage.snapshot()).get("food_photos", {}).get(t, [])},
    })


async def api_photo_retry(request: web.Request):
    if storage.bot is None:
        return web.json_response({"error": "bot not ready"}, status=503)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad JSON"}, status=400)

    file_id = str(body.get("file_id", "")).strip()
    hint = str(body.get("hint", "")).strip()[:300]
    date = _parse_date(body.get("date"))
    if not file_id:
        return web.json_response({"error": "file_id required"}, status=400)
    if not hint:
        return web.json_response({"error": "Напиши, что на фото"}, status=400)

    snap = await storage.snapshot()
    photos = snap.get("food_photos", {}).get(date, [])
    if not any(p.get("file_id") == file_id for p in photos):
        return web.json_response({"error": "Фото не найдено"}, status=404)

    now = time.time()
    cached = _photo_cache.get(file_id)
    if cached and now - cached[1] < PHOTO_CACHE_TTL:
        raw = cached[0]
    else:
        try:
            raw = await _download_file_bytes(storage.bot, file_id)
        except Exception as e:
            return web.json_response({"error": f"Не удалось скачать фото: {e}"}, status=500)
        _photo_cache[file_id] = (raw, now)

    mime = _detect_mime(raw, "image/jpeg")

    try:
        items = await gemini_pool.analyze_food(
            image_bytes=raw, mime_type=mime, hint=hint
        )
    except ServiceUnavailableError as e:
        return web.json_response({"error": str(e)}, status=503)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

    if not items:
        return web.json_response(
            {"error": "ИИ не нашёл еду. Опиши подробнее (вес, состав)."},
            status=422,
        )

    def mutator(d):
        d["food"].setdefault(date, []).extend(items)
        for p in d.get("food_photos", {}).get(date, []):
            if p.get("file_id") == file_id:
                p["caption"] = hint
                break

    await storage.update(mutator)

    return web.json_response({
        "ok": True,
        "items": items,
        "meals": await build_meals_payload(date),
    })


# --- КАЛЕНДАРЬ ---
async def api_calendar(request: web.Request):
    snap = await storage.snapshot()
    month = request.query.get("month") or now_msk().strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", month):
        month = now_msk().strftime("%Y-%m")

    goals = snap.get("goals", {"kcal": 2100, "protein": 135})
    tk = goals.get("kcal", 2100)
    tp = goals.get("protein", 135)
    days: dict[str, dict] = {}

    for d, items in snap.get("food", {}).items():
        if not d.startswith(month + "-"):
            continue
        days.setdefault(d, {})
        days[d]["kcal"] = round(sum(i.get("kcal", 0) for i in items))
        days[d]["protein"] = round(sum(i.get("protein", 0) for i in items), 1)
        days[d]["meals"] = len(items)

    for d, ph in snap.get("food_photos", {}).items():
        if not d.startswith(month + "-"):
            continue
        if ph:
            days.setdefault(d, {})["photos"] = len(ph)

    for w in snap.get("weight", []):
        dd = str(w.get("date", ""))
        if dd.startswith(month + "-"):
            days.setdefault(dd, {})["weight"] = w.get("kg")

    for w in snap.get("workouts", []):
        dd = str(w.get("date", ""))[:10]
        if dd.startswith(month + "-"):
            days.setdefault(dd, {})["workouts"] = days.get(dd, {}).get("workouts", 0) + 1

    return web.json_response({
        "month": month,
        "today": today_str(),
        "target_kcal": tk,
        "target_protein": tp,
        "days": days,
    })


# --- ЗАДАЧИ ---
async def api_get_tasks(request: web.Request):
    snap = await storage.snapshot()
    return web.json_response({"tasks": snap.get("tasks", [])})


async def api_post_task(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad JSON"}, status=400)

    title = str(body.get("title", "")).strip()
    ttype = body.get("type", "task")
    if ttype not in ("task", "bug", "idea"):
        ttype = "task"
    if not title:
        return web.json_response({"error": "Пустая задача"}, status=400)

    new_task = {
        "id": int(time.time() * 1000),
        "title": title,
        "type": ttype,
        "done": False,
        "created": now_msk().isoformat(),
    }

    await storage.update(lambda d: d["tasks"].insert(0, new_task))
    snap = await storage.snapshot()
    return web.json_response({"tasks": snap["tasks"]})


async def api_toggle_task(request: web.Request):
    tid = int(request.match_info["id"])

    def mutator(d):
        for t in d["tasks"]:
            if t["id"] == tid:
                t["done"] = not t["done"]
                break

    await storage.update(mutator)
    snap = await storage.snapshot()
    return web.json_response({"tasks": snap["tasks"]})


async def api_delete_task(request: web.Request):
    tid = int(request.match_info["id"])
    await storage.update(
        lambda d: d.update({"tasks": [t for t in d["tasks"] if t["id"] != tid]})
    )
    snap = await storage.snapshot()
    return web.json_response({"tasks": snap["tasks"]})


# --- ВЕС ---
async def api_get_weight(request: web.Request):
    snap = await storage.snapshot()
    return web.json_response({"weights": snap.get("weight", [])[-30:]})


async def api_post_weight(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad JSON"}, status=400)

    try:
        kg = round(float(body.get("kg") or 0), 1)
    except (TypeError, ValueError):
        return web.json_response({"error": "Некорректный вес"}, status=400)

    if kg <= 0:
        return web.json_response({"error": "Некорректный вес"}, status=400)

    t = today_str()

    def mutator(d):
        w_list = d.setdefault("weight", [])
        for entry in w_list:
            if entry["date"] == t:
                entry["kg"] = kg
                return
        w_list.append({"date": t, "kg": kg})

    await storage.update(mutator)
    snap = await storage.snapshot()
    return web.json_response({"weights": snap["weight"][-30:]})


# --- ТРЕНИРОВКИ ---
async def api_get_workouts(request: web.Request):
    snap = await storage.snapshot()
    return web.json_response({"workouts": snap.get("workouts", [])[-10:]})


async def api_post_workout(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad JSON"}, status=400)

    note = str(body.get("note", "")).strip()
    try:
        duration = int(body.get("duration_min") or 0)
    except (TypeError, ValueError):
        duration = 0
    if not note:
        return web.json_response({"error": "Опиши тренировку"}, status=400)

    entry = {
        "date": now_msk().isoformat(),
        "note": note,
        "duration_min": duration,
    }
    await storage.update(lambda d: d.setdefault("workouts", []).append(entry))
    snap = await storage.snapshot()
    return web.json_response({"workouts": snap["workouts"][-10:]})


# --- СТАТИКА / HEALTH ---
async def serve_index(request: web.Request):
    return web.FileResponse("index.html")


async def serve_asset(request: web.Request):
    filename = request.match_info["filename"]
    if filename not in ("app.js", "styles.css"):
        raise web.HTTPNotFound()
    return web.FileResponse(filename)


async def healthz(request: web.Request):
    return web.json_response({"ok": True})


# --- 5. УТРЕННЕЕ НАПОМИНАНИЕ ---
async def morning_reminder_loop(bot: Bot):
    last_sent_date = ""
    while True:
        now = now_msk()
        d_str = now.strftime("%Y-%m-%d")
        if now.hour == 8 and now.minute == 30 and last_sent_date != d_str:
            last_sent_date = d_str
            try:
                snap = await storage.snapshot()
                last_w = snap["weight"][-1]["kg"] if snap.get("weight") else "—"
                streak = compute_streak(snap)
                streak_line = f"\n🔥 Стрик: *{streak}*" if streak > 0 else ""
                await bot.send_message(
                    ADMIN_ID,
                    f"Доброе утро! Пора взвеситься и записать данные в *Vibe Tracker*.\n"
                    f"Прошлый вес: *{last_w} кг*.{streak_line}",
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.error("Ошибка утреннего напоминания: %s", e)
        await asyncio.sleep(25)


# --- 6. ЗАПУСК ---
async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN!")
    if ADMIN_ID <= 0:
        raise RuntimeError(
            "ADMIN_ID не задан в env. "
            "Установите ADMIN_ID (ваш числовой Telegram user id, см. @userinfobot)."
        )

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    storage.bot = bot
    await storage.load()

    # Если на диске пусто (Render стёр данные при деплое) — поднимаем из pin
    if not _has_any_data(storage.data):
        restored = await storage.try_restore_from_pin()
        if restored:
            logger.info("Автовосстановление из pin успешно")
        else:
            logger.info("Автовосстановление из pin не сработало — стартуем с пустой базой")

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        logger.warning("delete_webhook: %s", e)

    if WEBAPP_URL.startswith("https://"):
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Трекер",
                    web_app=WebAppInfo(url=f"{WEBAPP_URL}/app"),
                )
            )
            logger.info("MenuButtonWebApp установлен на %s/app", WEBAPP_URL)
        except Exception as e:
            logger.warning("Не удалось установить MenuButtonWebApp: %s", e)

    app = web.Application(
        middlewares=[auth_middleware],
        client_max_size=12 * 1024 * 1024,
    )
    app.router.add_get("/", serve_index)
    app.router.add_get("/app", serve_index)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/static/{filename}", serve_asset)
    app.router.add_get(r"/{filename:(app\.js|styles\.css)}", serve_asset)

    app.router.add_get("/api/meals", api_get_meals)
    app.router.add_post("/api/meals", api_post_meals)
    app.router.add_post("/api/meals/copy-yesterday", api_copy_yesterday)
    app.router.add_delete("/api/meals/{idx}", api_delete_meal)

    app.router.add_get("/api/photos", api_get_photos)
    app.router.add_delete("/api/photos/{idx}", api_delete_photo)
    app.router.add_get("/api/photo/{file_id}", api_photo_proxy)
    app.router.add_post("/api/photo-upload", api_photo_upload)
    app.router.add_post("/api/photo-retry", api_photo_retry)

    app.router.add_get("/api/calendar", api_calendar)

    app.router.add_get("/api/tasks", api_get_tasks)
    app.router.add_post("/api/tasks", api_post_task)
    app.router.add_post("/api/tasks/{id}/toggle", api_toggle_task)
    app.router.add_delete("/api/tasks/{id}", api_delete_task)

    app.router.add_get("/api/weight", api_get_weight)
    app.router.add_post("/api/weight", api_post_weight)

    app.router.add_get("/api/workouts", api_get_workouts)
    app.router.add_post("/api/workouts", api_post_workout)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("HTTP сервер запущен на порту %s", PORT)

    polling_task = asyncio.create_task(dp.start_polling(bot))
    reminder_task = asyncio.create_task(morning_reminder_loop(bot))

    try:
        await asyncio.Event().wait()
    finally:
        polling_task.cancel()
        reminder_task.cancel()
        await bot.session.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
