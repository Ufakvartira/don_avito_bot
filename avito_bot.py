import asyncio
import json
import logging
import os
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("avito-bot")

AVITO_CLIENT_ID = os.getenv("AVITO_CLIENT_ID", "").strip()
AVITO_CLIENT_SECRET = os.getenv("AVITO_CLIENT_SECRET", "").strip()
AVITO_USER_ID = int(os.getenv("AVITO_USER_ID", "0"))
TARGET_ITEM_ID = int(os.getenv("AVITO_ITEM_ID", "8145200723"))

STUDIO_AVITO_URL = os.getenv(
    "STUDIO_AVITO_URL",
    "https://www.avito.ru/ufa/kvartiry/kvartira-studiya_20_m_1_krovat_3442635699",
).strip()

# Опционально: уведомления администратору в MAX (если не заданы — пропускаются)
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
MAX_ADMIN_USER_ID = os.getenv("MAX_ADMIN_USER_ID", "").strip()
MAX_ADMIN_CHAT_ID = os.getenv("MAX_ADMIN_CHAT_ID", "").strip()

POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "8"))
CHAIN_DELAY_SEC = float(os.getenv("CHAIN_DELAY_SEC", "0.8"))

# На Bothost автоматически задан DATA_DIR=/app/data — состояние сохраняется между перезапусками
DATA_DIR = Path(os.getenv("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / os.getenv("STATE_FILE", "bot_state.json")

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


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"welcomed_chats": [], "processed_msg_ids": [], "initialized": False}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "welcomed_chats": list(data.get("welcomed_chats", [])),
            "processed_msg_ids": list(data.get("processed_msg_ids", [])),
            "initialized": bool(data.get("initialized", False)),
        }
    except Exception as exc:
        log.warning("Не удалось прочитать %s: %s", STATE_FILE, exc)
        return {"welcomed_chats": [], "processed_msg_ids": [], "initialized": False}


def save_state(state: dict) -> None:
    try:
        payload = {
            "welcomed_chats": sorted(set(state["welcomed_chats"])),
            "processed_msg_ids": state["processed_msg_ids"][-2000:],
            "initialized": bool(state["initialized"]),
        }
        STATE_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning("Не удалось сохранить %s: %s", STATE_FILE, exc)


async def get_avito_token(client: httpx.AsyncClient) -> str:
    now = time.time()
    if _token_cache["access_token"] and now < _token_cache["expires_at"] - 60:
        return _token_cache["access_token"]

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
    log.info("Токен Avito API успешно получен")
    return _token_cache["access_token"]


async def fetch_chats(client: httpx.AsyncClient, token: str) -> list[dict]:
    url = f"https://api.avito.ru/messenger/v2/accounts/{AVITO_USER_ID}/chats"
    resp = await client.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params={"item_ids": str(TARGET_ITEM_ID), "limit": 50},
    )
    resp.raise_for_status()
    return resp.json().get("chats", [])


async def fetch_messages(client: httpx.AsyncClient, token: str, chat_id: str) -> list[dict]:
    url = f"https://api.avito.ru/messenger/v3/accounts/{AVITO_USER_ID}/chats/{chat_id}/messages/"
    resp = await client.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params={"limit": 20},
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    return data.get("messages", [])


async def send_avito_message(client: httpx.AsyncClient, token: str, chat_id: str, text: str) -> None:
    url = f"https://api.avito.ru/messenger/v1/accounts/{AVITO_USER_ID}/chats/{chat_id}/messages"
    resp = await client.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"message": {"text": text}, "type": "text"},
    )
    resp.raise_for_status()


async def send_welcome_chain(client: httpx.AsyncClient, token: str, chat_id: str) -> None:
    for idx, msg in enumerate(WELCOME_TEMPLATES):
        await send_avito_message(client, token, chat_id, msg)
        if idx < len(WELCOME_TEMPLATES) - 1 and CHAIN_DELAY_SEC > 0:
            await asyncio.sleep(CHAIN_DELAY_SEC)


async def notify_admin_max(client: httpx.AsyncClient, text: str) -> None:
    if not MAX_BOT_TOKEN or (not MAX_ADMIN_USER_ID and not MAX_ADMIN_CHAT_ID):
        return
    params = {"chat_id": MAX_ADMIN_CHAT_ID} if MAX_ADMIN_CHAT_ID else {"user_id": MAX_ADMIN_USER_ID}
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


async def poll_once(client: httpx.AsyncClient, state: dict) -> None:
    token = await get_avito_token(client)
    chats = await fetch_chats(client, token)

    welcomed = set(state["welcomed_chats"])
    processed = set(state["processed_msg_ids"])
    changed = False

    # На самом первом запуске помечаем все старые сообщения прочитанными,
    # чтобы бот не разослал шаблоны старым гостям
    if not state["initialized"]:
        for chat in chats:
            chat_id = chat.get("id")
            if not chat_id:
                continue
            welcomed.add(chat_id)
            msgs = await fetch_messages(client, token, chat_id)
            for m in msgs:
                mid = str(m.get("id", ""))
                if mid:
                    processed.add(mid)
                    state["processed_msg_ids"].append(mid)
        state["welcomed_chats"] = list(welcomed)
        state["initialized"] = True
        save_state(state)
        log.info(
            "Первичная инициализация завершена: пропущено %d старых чатов по объявлению %s",
            len(welcomed),
            TARGET_ITEM_ID,
        )
        return

    for chat in chats:
        chat_id = chat.get("id")
        if not chat_id:
            continue

        # Проверяем, что чат относится к нужному объявлению
        item_id = (chat.get("context") or {}).get("value", {}).get("id")
        if item_id is not None:
            try:
                if int(item_id) != TARGET_ITEM_ID:
                    continue
            except (TypeError, ValueError):
                continue

        msgs = await fetch_messages(client, token, chat_id)
        # Сортируем от старых к новым
        msgs_sorted = sorted(msgs, key=lambda m: m.get("created", 0))

        # Если мы уже отвечали в этом чате вручную — не шлём приветственную цепочку повторно
        if chat_id not in welcomed:
            if any(m.get("author_id") == AVITO_USER_ID for m in msgs_sorted):
                welcomed.add(chat_id)
                changed = True

        for m in msgs_sorted:
            mid = str(m.get("id", ""))
            if not mid or mid in processed:
                continue

            msg_type = m.get("type")
            author_id = m.get("author_id")
            direction = m.get("direction")

            processed.add(mid)
            state["processed_msg_ids"].append(mid)
            changed = True

            # Игнорируем системные и свои исходящие сообщения
            if msg_type == "system" or author_id == AVITO_USER_ID or direction == "out":
                continue

            content = m.get("content") or {}
            text = str(content.get("text", "")).strip()

            # 1. Гость прислал скриншот с ценой
            if msg_type == "image":
                image_url = _extract_image_url(content)
                await send_avito_message(client, token, chat_id, SCREENSHOT_RECEIVED_TEMPLATE)
                extra = f"\nСсылка на фото: {image_url}" if image_url else ""
                await notify_admin_max(
                    client,
                    f"📸 Гость прислал скриншот с ценой!\n"
                    f"Объявление: Комната ({TARGET_ITEM_ID})\n"
                    f"Чат: {chat_id}{extra}",
                )
                log.info("Обработан скриншот в чате %s", chat_id)
                continue

            if not text:
                continue

            # 2. Первое сообщение гостя — отправляем цепочку из 4 шаблонов
            if chat_id not in welcomed:
                welcomed.add(chat_id)
                await send_welcome_chain(client, token, chat_id)
                await notify_admin_max(
                    client,
                    f"💬 Новый гость в объявлении «Комната» ({TARGET_ITEM_ID})\n"
                    f"Чат: {chat_id}\n"
                    f"Сообщение: {text}\n"
                    f"Бот отправил шаблон со ссылкой на студию и запросил скриншот.",
                )
                log.info("Отправлена цепочка из 4 шаблонов в новый чат %s", chat_id)
                continue

            # 3. Если гость пишет, что пока без дат / узнаёт на будущее
            if _is_no_dates_message(text):
                await send_avito_message(client, token, chat_id, NO_DATES_TEMPLATE)
                await notify_admin_max(
                    client,
                    f"ℹ️ Гость пока без дат (чат {chat_id}, объявление {TARGET_ITEM_ID}):\n{text}",
                )
                log.info("Отправлен шаблон 'нет дат' в чат %s", chat_id)
                continue

            # 4. Прочие повторные сообщения — не спамим шаблонами
            await notify_admin_max(
                client,
                f"💬 Повторное сообщение от гостя (Комната {TARGET_ITEM_ID}, чат {chat_id}):\n{text}",
            )
            log.info("Новое повторное сообщение в чате %s: %s", chat_id, text[:80])

    if changed:
        state["welcomed_chats"] = list(welcomed)
        save_state(state)


async def main() -> None:
    if not AVITO_CLIENT_ID or not AVITO_CLIENT_SECRET or not AVITO_USER_ID:
        log.error(
            "Не заданы AVITO_CLIENT_ID, AVITO_CLIENT_SECRET или AVITO_USER_ID в переменных окружения!"
        )
        raise SystemExit(1)

    log.info(
        "Запуск Авито-бота в режиме опроса (polling). Объявление: %s, интервал: %s сек., файл состояния: %s",
        TARGET_ITEM_ID,
        POLL_INTERVAL_SEC,
        STATE_FILE,
    )
    state = load_state()

    async with httpx.AsyncClient(timeout=20.0) as client:
        while True:
            try:
                await poll_once(client, state)
            except httpx.HTTPStatusError as exc:
                log.error(
                    "Ошибка Avito API (%s): %s",
                    exc.response.status_code,
                    exc.response.text[:300],
                )
                if exc.response.status_code == 401:
                    _token_cache["access_token"] = None
                    _token_cache["expires_at"] = 0.0
            except Exception as exc:
                log.exception("Ошибка в цикле опроса: %s", exc)
            await asyncio.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    asyncio.run(main())