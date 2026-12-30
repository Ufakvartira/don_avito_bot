import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
# Убираем лишний шум от регулярных GET-запросов опроса в логах Bothost
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("avito-bot")

AVITO_CLIENT_ID = os.getenv("AVITO_CLIENT_ID", "").strip()
AVITO_CLIENT_SECRET = os.getenv("AVITO_CLIENT_SECRET", "").strip()
AVITO_USER_ID = int(os.getenv("AVITO_USER_ID", "0"))
TARGET_ITEM_ID = int(os.getenv("AVITO_ITEM_ID", "8145200723"))

STUDIO_AVITO_URL = os.getenv(
    "STUDIO_AVITO_URL",
    "https://www.avito.ru/ufa/kvartiry/kvartira-studiya_20_m_1_krovat_3442635699",
).strip()

# Односторонняя отправка скриншотов в MAX (НЕ читает входящие сообщения, поэтому
# не конфликтует с вашим работающим «дэмо бот мах»)
MAX_API_BASE = os.getenv("MAX_API_BASE", "https://platform-api2.max.ru").rstrip("/")
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
MAX_ADMIN_USER_ID = os.getenv("MAX_ADMIN_USER_ID", "").strip()
MAX_ADMIN_CHAT_ID = os.getenv("MAX_ADMIN_CHAT_ID", "").strip()
MAX_SSL_VERIFY = os.getenv("MAX_SSL_VERIFY", "true").strip().lower() != "false"

POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "8"))
CHAIN_DELAY_SEC = float(os.getenv("CHAIN_DELAY_SEC", "0.8"))

# На Bothost автоматически задан DATA_DIR=/app/data — состояние сохраняется между перезапусками
DATA_DIR = Path(os.getenv("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / os.getenv("STATE_FILE", "bot_state.json")

WELCOME_FIRST_TAIL = "Это полноценная студия со своей ванной, туалетом и кухней."

WELCOME_TEMPLATES = [
    f"Здравствуйте! {WELCOME_FIRST_TAIL}",
    (
        "Цена 1 300 ₽/сутки — это тариф от 30 дней. На ваши даты мы сделаем приятную скидку 🙂\n\n"
        "Загляните, пожалуйста, в объявление ниже, выберите ваши даты и пришлите скриншот цены — "
        "оплачивать ничего не нужно, мы сразу посчитаем вам выгодную стоимость 👇"
    ),
    STUDIO_AVITO_URL,
]

NO_DATES_TEMPLATE = (
    "Чем больше дней арендуете, тем выгоднее выходит 🙂 "
    "Когда определитесь с датами — просто напишите, подберём для вас лучший вариант!"
)

NEED_SCREENSHOT_TEMPLATE = (
    "С удовольствием посчитаем вам скидку! Просто загляните в объявление выше, "
    "выберите ваши даты и пришлите скриншот цены — оплачивать ничего не нужно 🙂"
)

SCREENSHOT_RECEIVED_TAIL = (
    "Владелец только что получил ваш скриншот и уже пишет вам стоимость со скидкой 🙂"
)

SCREENSHOT_RECEIVED_TEMPLATE = f"Спасибо! {SCREENSHOT_RECEIVED_TAIL}"

# Список известных текстов бота — чтобы отличать сообщения бота от ваших ручных ответов
BOT_KNOWN_TEXTS = {
    t.strip()
    for t in (
        *WELCOME_TEMPLATES,
        NO_DATES_TEMPLATE,
        NEED_SCREENSHOT_TEMPLATE,
        SCREENSHOT_RECEIVED_TEMPLATE,
        "Здравствуйте! Это полноценная студия со своей ванной туалетом и кухней",
        "Спасибо! Получили скриншот 🙂 Скоро проверим и напишем, какую скидку сможем сделать.",
        "Приняли! Скриншот уже у нас, скоро вернёмся с расчётом стоимости и скидки 🙂",
    )
}

IGNORED_NAMES = {
    "пользователь",
    "авито",
    "гость",
    "администратор",
    "частное",
    "лицо",
    "клиент",
    "покупатель",
    "неизвестно",
    "удалённый",
    "удаленный",
}

_CYRILLIC_NAME_RE = re.compile(r"^[А-ЯЁа-яё-]{2,20}$")
_token_cache = {"access_token": None, "expires_at": 0.0}


def load_state() -> dict:
    empty = {
        "welcomed_chats": [],
        "muted_chats": [],
        "processed_msg_ids": [],
        "bot_sent_msg_ids": [],
        "initialized": False,
    }
    if not STATE_FILE.exists():
        return empty
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        muted = set(data.get("muted_chats", [])) | set(data.get("screenshot_chats", []))
        return {
            "welcomed_chats": list(data.get("welcomed_chats", [])),
            "muted_chats": list(muted),
            "processed_msg_ids": list(data.get("processed_msg_ids", [])),
            "bot_sent_msg_ids": list(data.get("bot_sent_msg_ids", [])),
            "initialized": bool(data.get("initialized", False)),
        }
    except Exception as exc:
        log.warning("Не удалось прочитать %s: %s", STATE_FILE, exc)
        return empty


def save_state(state: dict) -> None:
    try:
        payload = {
            "welcomed_chats": sorted(set(state["welcomed_chats"])),
            "muted_chats": sorted(set(state["muted_chats"])),
            "processed_msg_ids": state["processed_msg_ids"][-2000:],
            "bot_sent_msg_ids": state["bot_sent_msg_ids"][-2000:],
            "initialized": bool(state["initialized"]),
        }
        STATE_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning("Не удалось сохранить %s: %s", STATE_FILE, exc)


def max_enabled() -> bool:
    return bool(MAX_BOT_TOKEN and (MAX_ADMIN_USER_ID or MAX_ADMIN_CHAT_ID))


def _max_target_params() -> dict:
    if MAX_ADMIN_CHAT_ID:
        return {"chat_id": MAX_ADMIN_CHAT_ID}
    return {"user_id": MAX_ADMIN_USER_ID}


def extract_guest_name(chat: dict) -> str:
    """Достаёт первое имя собеседника из chat['users'], отсеивая «Пользователь» и ники."""
    users = chat.get("users") or []
    for u in users:
        try:
            uid = int(u.get("id", 0))
        except (TypeError, ValueError):
            uid = 0
        if uid == AVITO_USER_ID:
            continue
        raw = str(u.get("name", "")).strip()
        if not raw:
            continue
        first = raw.split()[0].strip(".,!?:;\"'()")
        if first.lower() in IGNORED_NAMES:
            return ""
        if _CYRILLIC_NAME_RE.match(first):
            return first[:1].upper() + first[1:].lower()
    return ""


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


async def send_avito_message(
    client: httpx.AsyncClient,
    token: str,
    chat_id: str,
    text: str,
    state: dict,
) -> None:
    url = f"https://api.avito.ru/messenger/v1/accounts/{AVITO_USER_ID}/chats/{chat_id}/messages"
    resp = await client.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"message": {"text": text}, "type": "text"},
    )
    resp.raise_for_status()
    sent_id = str(resp.json().get("id", "")).strip()
    if sent_id:
        state["bot_sent_msg_ids"].append(sent_id)
        if sent_id not in state["processed_msg_ids"]:
            state["processed_msg_ids"].append(sent_id)


async def send_welcome_chain(
    client: httpx.AsyncClient,
    token: str,
    chat_id: str,
    state: dict,
    guest_name: str = "",
) -> None:
    greeting = f"Здравствуйте, {guest_name}! {WELCOME_FIRST_TAIL}" if guest_name else WELCOME_TEMPLATES[0]
    messages = [greeting, *WELCOME_TEMPLATES[1:]]
    for idx, msg in enumerate(messages):
        await send_avito_message(client, token, chat_id, msg, state)
        if idx < len(messages) - 1 and CHAIN_DELAY_SEC > 0:
            await asyncio.sleep(CHAIN_DELAY_SEC)


async def upload_image_to_max(
    max_client: httpx.AsyncClient,
    avito_client: httpx.AsyncClient,
    image_url: str,
) -> dict | None:
    """Скачивает скриншот с Авито и загружает его в MAX. Возвращает payload вложения или None."""
    try:
        img_resp = await avito_client.get(image_url)
        img_resp.raise_for_status()
        img_bytes = img_resp.content
        content_type = img_resp.headers.get("content-type", "image/jpeg").split(";")[0]
        ext = "png" if "png" in content_type else "jpg"

        up_info = await max_client.post(
            f"{MAX_API_BASE}/uploads",
            params={"type": "image"},
            headers={"Authorization": MAX_BOT_TOKEN},
        )
        up_info.raise_for_status()
        upload_url = up_info.json().get("url")
        if not upload_url:
            return None

        up_resp = await max_client.post(
            upload_url,
            files={"data": (f"screenshot.{ext}", img_bytes, content_type)},
        )
        up_resp.raise_for_status()
        up_data = up_resp.json()
        if "token" in up_data:
            return {"token": up_data["token"]}
        photos = up_data.get("photos")
        if isinstance(photos, dict) and photos:
            first_photo = next(iter(photos.values()))
            if isinstance(first_photo, dict) and first_photo.get("token"):
                return {"token": first_photo["token"]}
    except Exception as exc:
        log.warning("Не удалось загрузить картинку напрямую в MAX (%s), пробуем по URL", exc)
    return None


async def send_max_notification(
    max_client: httpx.AsyncClient,
    text: str,
    attachments: list[dict] | None = None,
) -> None:
    """Односторонняя отправка уведомления админу в MAX (без чтения входящих событий)."""
    if not max_enabled():
        return

    body: dict = {"text": text}
    if attachments:
        body["attachments"] = attachments

    resp = await max_client.post(
        f"{MAX_API_BASE}/messages",
        params=_max_target_params(),
        headers={
            "Authorization": MAX_BOT_TOKEN,
            "Content-Type": "application/json",
        },
        json=body,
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


def _is_bot_message(msg: dict, bot_sent_ids: set[str]) -> bool:
    mid = str(msg.get("id", ""))
    if mid and mid in bot_sent_ids:
        return True
    text = str((msg.get("content") or {}).get("text", "")).strip()
    if not text:
        return False
    if text in BOT_KNOWN_TEXTS:
        return True
    if text.startswith("Здравствуйте") and "Это полноценная студия со своей ванной" in text:
        return True
    if text.startswith("Спасибо") and SCREENSHOT_RECEIVED_TAIL in text:
        return True
    return False


async def avito_poll_once(
    avito_client: httpx.AsyncClient,
    max_client: httpx.AsyncClient,
    state: dict,
) -> None:
    token = await get_avito_token(avito_client)
    chats = await fetch_chats(avito_client, token)

    welcomed = set(state["welcomed_chats"])
    muted = set(state["muted_chats"])
    processed = set(state["processed_msg_ids"])
    bot_sent = set(state["bot_sent_msg_ids"])
    changed = False

    # На самом первом запуске помечаем все старые сообщения как обработанные
    if not state["initialized"]:
        for chat in chats:
            chat_id = chat.get("id")
            if not chat_id:
                continue
            welcomed.add(chat_id)
            muted.add(chat_id)
            msgs = await fetch_messages(avito_client, token, chat_id)
            for m in msgs:
                mid = str(m.get("id", ""))
                if mid:
                    processed.add(mid)
                    state["processed_msg_ids"].append(mid)
        state["welcomed_chats"] = list(welcomed)
        state["muted_chats"] = list(muted)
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

        item_id = (chat.get("context") or {}).get("value", {}).get("id")
        if item_id is not None:
            try:
                if int(item_id) != TARGET_ITEM_ID:
                    continue
            except (TypeError, ValueError):
                continue

        guest_name = extract_guest_name(chat)
        guest_label = f"\nГость: {guest_name}" if guest_name else ""

        msgs = await fetch_messages(avito_client, token, chat_id)
        msgs_sorted = sorted(msgs, key=lambda m: m.get("created", 0))

        new_images: list[str] = []
        new_texts: list[str] = []
        has_other_incoming = False
        human_replied = False

        for m in msgs_sorted:
            mid = str(m.get("id", ""))
            if not mid:
                continue

            msg_type = m.get("type")
            author_id = m.get("author_id")
            direction = m.get("direction")
            is_outgoing = (author_id == AVITO_USER_ID) or (direction == "out")

            if is_outgoing and msg_type != "system" and mid not in processed:
                if not _is_bot_message(m, bot_sent):
                    human_replied = True

            if mid in processed:
                continue

            processed.add(mid)
            state["processed_msg_ids"].append(mid)
            changed = True

            if msg_type == "system" or is_outgoing:
                continue

            content = m.get("content") or {}
            if msg_type == "image":
                new_images.append(_extract_image_url(content))
            else:
                text = str(content.get("text", "")).strip()
                if text:
                    new_texts.append(text)
                else:
                    has_other_incoming = True

        # Если вы написали гостю вручную — бот навсегда замолкает в этом чате
        if human_replied and chat_id not in muted:
            muted.add(chat_id)
            welcomed.add(chat_id)
            changed = True
            log.info("Админ вступил в диалог (чат %s) — автоответы бота отключены", chat_id)

        if not new_images and not new_texts and not has_other_incoming:
            continue

        # Если чат уже на ручном сопровождении — не перебиваем вас, но новые скриншоты всё равно шлём в MAX
        if chat_id in muted:
            if new_images and max_enabled():
                for image_url in new_images:
                    attachments = None
                    if image_url:
                        uploaded_payload = await upload_image_to_max(max_client, avito_client, image_url)
                        if uploaded_payload:
                            attachments = [{"type": "image", "payload": uploaded_payload}]
                            await asyncio.sleep(0.5)
                        else:
                            attachments = [{"type": "image", "payload": {"url": image_url}}]
                    caption = (
                        f"📸 Гость прислал новый скриншот!{guest_label}\n"
                        f"Объявление: Комната ({TARGET_ITEM_ID})\n"
                        f"Бот в этом чате уже отключён (идёт живой диалог)."
                    )
                    try:
                        await send_max_notification(max_client, caption, attachments=attachments)
                        log.info("Повторный скриншот отправлен в MAX (чат %s)", chat_id)
                    except Exception as exc:
                        log.warning("Не удалось отправить повторный скриншот в MAX: %s", exc)
            continue

        # 1. Пришёл скриншот — шлём его в MAX, сообщаем гостю что владелец уже пишет стоимость, и замолкаем
        if new_images:
            muted.add(chat_id)
            welcomed.add(chat_id)
            changed = True

            ack_text = (
                f"Спасибо, {guest_name}! {SCREENSHOT_RECEIVED_TAIL}"
                if guest_name
                else SCREENSHOT_RECEIVED_TEMPLATE
            )
            await send_avito_message(avito_client, token, chat_id, ack_text, state)
            log.info("Обработан скриншот (%d шт.) в чате %s — бот переведён в режим тишины", len(new_images), chat_id)

            if max_enabled():
                for image_url in new_images:
                    attachments = None
                    if image_url:
                        uploaded_payload = await upload_image_to_max(max_client, avito_client, image_url)
                        if uploaded_payload:
                            attachments = [{"type": "image", "payload": uploaded_payload}]
                            await asyncio.sleep(0.5)
                        else:
                            attachments = [{"type": "image", "payload": {"url": image_url}}]

                    caption = (
                        f"📸 Гость прислал скриншот с ценой!{guest_label}\n"
                        f"Объявление: Комната ({TARGET_ITEM_ID})\n"
                        f"Бот написал гостю, что вы уже получили скриншот и готовите стоимость — можно отвечать."
                    )
                    if image_url and not attachments:
                        caption += f"\n\nФото: {image_url}"

                    try:
                        await send_max_notification(max_client, caption, attachments=attachments)
                        log.info("Скриншот отправлен в MAX (чат Авито %s)", chat_id)
                    except Exception as exc:
                        msg = str(exc)
                        if "SSL" in msg or "CERTIFICATE" in msg.upper():
                            log.error(
                                "Ошибка SSL при отправке в %s. Добавьте переменную MAX_SSL_VERIFY=false на Bothost.",
                                MAX_API_BASE,
                            )
                        else:
                            log.warning("Не удалось отправить фото в MAX (%s), пробуем текстом", exc)
                            try:
                                fallback = caption + (f"\n\nСсылка на скриншот: {image_url}" if image_url else "")
                                await send_max_notification(max_client, fallback)
                            except Exception as exc2:
                                log.error("Не удалось отправить даже текст в MAX: %s", exc2)
            continue

        # 2. Первое сообщение гостя — короткая и тёплая цепочка из 3 сообщений
        if chat_id not in welcomed:
            welcomed.add(chat_id)
            changed = True
            await send_welcome_chain(avito_client, token, chat_id, state, guest_name=guest_name)
            log.info(
                "Отправлена цепочка из %d шаблонов в новый чат %s (имя: %s)",
                len(WELCOME_TEMPLATES),
                chat_id,
                guest_name or "не определено",
            )
            continue

        # 3. Если гость пишет, что пока без дат / узнаёт на будущее
        if any(_is_no_dates_message(t) for t in new_texts):
            await send_avito_message(avito_client, token, chat_id, NO_DATES_TEMPLATE, state)
            log.info("Отправлен шаблон 'нет дат' в чат %s", chat_id)
            continue

        # 4. Повторное сообщение без скриншота и без вашего участия — мягко напоминаем
        await send_avito_message(avito_client, token, chat_id, NEED_SCREENSHOT_TEMPLATE, state)
        preview = new_texts[-1][:80] if new_texts else "[без текста]"
        log.info("Отправлено напоминание про скриншот в чат %s (на: %s)", chat_id, preview)

    if changed:
        state["welcomed_chats"] = list(welcomed)
        state["muted_chats"] = list(muted)
        save_state(state)


async def main() -> None:
    if not AVITO_CLIENT_ID or not AVITO_CLIENT_SECRET or not AVITO_USER_ID:
        log.error(
            "Не заданы AVITO_CLIENT_ID, AVITO_CLIENT_SECRET или AVITO_USER_ID в переменных окружения!"
        )
        raise SystemExit(1)

    state = load_state()
    log.info(
        "Запуск Авито-бота. Объявление: %s, уведомления в MAX: %s, файл состояния: %s",
        TARGET_ITEM_ID,
        "включены (только отправка скриншотов)" if max_enabled() else "выключены (нет MAX_BOT_TOKEN/ID)",
        STATE_FILE,
    )

    async with (
        httpx.AsyncClient(timeout=20.0) as avito_client,
        httpx.AsyncClient(timeout=30.0, verify=MAX_SSL_VERIFY) as max_client,
    ):
        while True:
            try:
                await avito_poll_once(avito_client, max_client, state)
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
                log.exception("Ошибка в цикле опроса Авито: %s", exc)
            await asyncio.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    asyncio.run(main())