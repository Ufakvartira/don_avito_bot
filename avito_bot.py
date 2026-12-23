import asyncio
import json
import os
import time
from collections import deque
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request

load_dotenv()

app = FastAPI(title="iGosti Avito Bot (Room 8145200723)")

AVITO_CLIENT_ID = os.getenv("AVITO_CLIENT_ID", "")
AVITO_CLIENT_SECRET = os.getenv("AVITO_CLIENT_SECRET", "")
AVITO_USER_ID = int(os.getenv("AVITO_USER_ID", "0"))
TARGET_ITEM_ID = int(os.getenv("AVITO_ITEM_ID", "8145200723"))

# Ссылка на объявление студии, куда бот переводит гостя для выбора дат и скриншота цены
STUDIO_AVITO_URL = os.getenv(
    "STUDIO_AVITO_URL",
    "https://www.avito.ru/ufa/kvartiry/kvartira-studiya_20_m_1_krovat_3442635699",
)

# Уведомления администратору в MAX (https://platform-api2.max.ru)
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_ADMIN_USER_ID = os.getenv("MAX_ADMIN_USER_ID", "")  # личный диалог с админом
MAX_ADMIN_CHAT_ID = os.getenv("MAX_ADMIN_CHAT_ID", "")  # или групповой чат админов

# Пауза между сообщениями цепочки (сек.), чтобы они пришли по порядку
CHAIN_DELAY_SEC = float(os.getenv("CHAIN_DELAY_SEC", "0.8"))

# Файл для сохранения ID чатов, которым уже отправлена цепочка (чтобы не дублировать после перезапуска)
STATE_FILE = Path(os.getenv("STATE_FILE", "bot_state.json"))

# Готовая цепочка шаблонов для первого сообщения гостя в объявлении «Комната»
WELCOME_TEMPLATES = [
    "Здравствуйте! Это полноценная студия со своей ванной туалетом и кухней",
    (
        "Данная цена в объявлении для гостей которые бронируют от 30 дней проживания. "
        "На ваш период проживания нужно зайти в объявление которое отправлено ниже, "
        "ввести свои даты если они свободны и далее прислать нам скриншот со стоимостью, "
        "а мы в свою очередь сделаем вам хорошую скидку за проживание 🙂 "
        "объявление ниже 👇👇👇"
    ),
    STUDIO_AVITO_URL,
    "Введите ваши даты сделайте скриншот с ценой и сделаем скидку 🙂",
]

NO_DATES_TEMPLATE = (
    "Чем больше дней арендуете тем выгодней выходит! 🙂 "
    "установлено динамическое ценообразование, поэтому когда будут известны даты "
    "напишите, подберем варианты для вас 👍"
)

SCREENSHOT_RECEIVED_TEMPLATE = (
    "Спасибо! Получили скриншот 🙂 Скоро проверим и напишем, какую скидку сможем сделать."
)

_token_cache = {"access_token": None, "expires_at": 0.0}
_processed_msg_ids: deque[str] = deque(maxlen=1000)


def _load_welcomed_chats() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("welcomed_chats", []))
    except Exception:
        return set()


def _save_welcomed_chats(chats: set[str]) -> None:
    try:
        STATE_FILE.write_text(
            json.dumps({"welcomed_chats": sorted(chats)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


_welcomed_chats: set[str] = _load_welcomed_chats()


async def get_avito_token() -> str:
    now = time.time()
    if _token_cache["access_token"] and now < _token_cache["expires_at"] - 60:
        return _token_cache["access_token"]

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            "https://api.avito.ru/token",
            data={
                "grant_type": "client_credentials",
                "client_id": AVITO_CLIENT_ID,
                "client_secret": AVITO_CLIENT_SECRET,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        _token_cache["access_token"] = data["access_token"]
        _token_cache["expires_at"] = now + data.get("expires_in", 86400)
        return _token_cache["access_token"]


async def send_avito_message(chat_id: str, text: str) -> None:
    token = await get_avito_token()
    url = f"https://api.avito.ru/messenger/v1/accounts/{AVITO_USER_ID}/chats/{chat_id}/messages"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json={"message": {"text": text}, "type": "text"},
        )
        resp.raise_for_status()


async def send_welcome_chain(chat_id: str) -> None:
    for idx, msg in enumerate(WELCOME_TEMPLATES):
        await send_avito_message(chat_id, msg)
        if idx < len(WELCOME_TEMPLATES) - 1 and CHAIN_DELAY_SEC > 0:
            await asyncio.sleep(CHAIN_DELAY_SEC)


async def notify_admin_max(text: str) -> None:
    """Отправляет уведомление администратору через MAX Bot API (platform-api2.max.ru)."""
    if not MAX_BOT_TOKEN or (not MAX_ADMIN_USER_ID and not MAX_ADMIN_CHAT_ID):
        return

    params = {"chat_id": MAX_ADMIN_CHAT_ID} if MAX_ADMIN_CHAT_ID else {"user_id": MAX_ADMIN_USER_ID}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://platform-api2.max.ru/messages",
            params=params,
            headers={
                "Authorization": MAX_BOT_TOKEN,
                "Content-Type": "application/json",
            },
            json={"text": text},
        )
        resp.raise_for_status()


def _extract_image_url(content: dict) -> str:
    sizes = (content.get("image") or {}).get("sizes") or {}
    if not isinstance(sizes, dict) or not sizes:
        return ""
    for key in ("1280x960", "640x480", "140x105"):
        if key in sizes:
            return str(sizes[key])
    return str(next(iter(sizes.values())))


def _is_no_dates_message(text: str) -> bool:
    t = text.lower()
    return any(
        phrase in t
        for phrase in (
            "на будущее",
            "нет дат",
            "пока без дат",
            "конкретных дат нет",
            "не определился",
            "не определились",
            "просто узнать",
            "просто спросил",
        )
    )


@app.post("/avito/webhook")
async def avito_webhook(request: Request):
    body = await request.json()
    payload = body.get("payload", {}).get("value", {})

    msg_id = str(payload.get("id", ""))
    msg_type = payload.get("type")
    author_id = payload.get("author_id")
    chat_id = payload.get("chat_id")
    raw_item_id = payload.get("item_id")
    content = payload.get("content") or {}
    text = str(content.get("text", "")).strip()

    try:
        item_id = int(raw_item_id)
    except (TypeError, ValueError):
        return {"ok": True}

    # Обрабатываем только объявление «Комната» (8145200723)
    if item_id != TARGET_ITEM_ID:
        return {"ok": True}

    if not chat_id or msg_type == "system" or author_id == AVITO_USER_ID:
        return {"ok": True}

    if msg_id and msg_id in _processed_msg_ids:
        return {"ok": True}
    if msg_id:
        _processed_msg_ids.append(msg_id)

    # 1. Гость прислал скриншот (изображение) — фиксируем и уведомляем админа в MAX
    if msg_type == "image":
        image_url = _extract_image_url(content)
        await send_avito_message(chat_id, SCREENSHOT_RECEIVED_TEMPLATE)
        extra = f"\nСсылка на фото: {image_url}" if image_url else ""
        await notify_admin_max(
            f"📸 Гость прислал скриншот с ценой!\n"
            f"Объявление: Комната ({TARGET_ITEM_ID})\n"
            f"Чат: {chat_id}{extra}"
        )
        return {"ok": True}

    if not text:
        return {"ok": True}

    # 2. Первое сообщение гостя в этом чате — отправляем цепочку из 4 шаблонов
    if chat_id not in _welcomed_chats:
        _welcomed_chats.add(chat_id)
        _save_welcomed_chats(_welcomed_chats)
        await send_welcome_chain(chat_id)
        await notify_admin_max(
            f"💬 Новый гость в объявлении «Комната» ({TARGET_ITEM_ID})\n"
            f"Чат: {chat_id}\n"
            f"Сообщение: {text}\n"
            f"Бот отправил шаблон со ссылкой на студию и запросил скриншот с ценой."
        )
        return {"ok": True}

    # 3. Если гость пишет, что пока нет конкретных дат / узнаёт на будущее
    if _is_no_dates_message(text):
        await send_avito_message(chat_id, NO_DATES_TEMPLATE)
        await notify_admin_max(
            f"ℹ️ Гость пока без дат (чат {chat_id}, объявление {TARGET_ITEM_ID}):\n{text}"
        )
        return {"ok": True}

    # 4. Любое другое повторное сообщение от гостя — пересылаем админу в MAX без спама шаблонами
    await notify_admin_max(
        f"💬 Повторное сообщение от гостя (Комната {TARGET_ITEM_ID}, чат {chat_id}):\n{text}"
    )
    return {"ok": True}


@app.post("/setup-webhook")
async def setup_webhook(webhook_url: str):
    """Однократная регистрация вашего HTTPS URL в Avito Messenger API."""
    token = await get_avito_token()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            "https://api.avito.ru/messenger/v3/webhook",
            headers={"Authorization": f"Bearer {token}"},
            json={"url": webhook_url},
        )
        resp.raise_for_status()
        return {"status": "registered", "response": resp.json()}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "item_id": TARGET_ITEM_ID,
        "welcomed_chats_count": len(_welcomed_chats),
    }