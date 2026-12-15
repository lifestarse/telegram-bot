"""Режим секретаря (Telegram Business → Chat Automation).

Бот подключён к личному аккаунту владельца и отвечает в его личных чатах,
если владелец сам не ответил за SECRETARY_DELAY секунд. Правила поведения —
в secretary_prompt.md (перечитывается на каждый ответ).

Отвечает от лица владельца, без представления (стиль — по его сообщениям).

Безопасность:
- работаем только с подключениями от владельцев из OWNER_IDS — иначе любой
  Premium-пользователь мог бы подключить бота к себе и жечь наши ключи;
- модель здесь без инструментов: собеседники — посторонние люди;
- на собеседников действует тот же антиспам, но молча — в чужих чатах
  бот предупреждений не пишет.
"""
import asyncio
import logging
import re
from typing import Callable

from aiogram import Bot, Router
from aiogram.types import BusinessConnection, Message
from google.genai import types

import antispam
import gemini_client
import msgctx
import storage
from config import OWNER_IDS, SECRETARY_DELAY, TG_MESSAGE_LIMIT

log = logging.getLogger(__name__)
router = Router(name="secretary")

# Чтобы история секретаря не смешалась с обычным чатом того же человека
# с ботом (у лички chat_id == user_id), сдвигаем ключ в свой диапазон.
KEY_OFFSET = 10**15

# Общий с bot.py словарь истории и его обрезка — передаются в setup().
_history: dict[int, list] = {}  # storage.Msg; в модель — через storage.as_contents
_trim: Callable[[list[types.Content]], None] = lambda h: None

# business_connection_id -> подключение (кэш, чтобы не дёргать API на каждое сообщение)
_connections: dict[str, BusinessConnection] = {}
# chat_id -> отложенный ответ, который отменяется, если владелец ответил сам
_pending: dict[int, asyncio.Task] = {}


# Быстрый первый фильтр: слова, которыми модель может себя выдать.
# Второй слой — классификатор gemini_client.guard_secretary.
_REVEAL = re.compile(
    r"\bбот(а|у|ом|е|ы|ов|ам|ами|ах|ик)?\b|\bробот\w*|нейросет\w*|искусственн\w* интеллект|"
    r"\bии\b|ассистент\w*|автоответ\w*|автоматическ\w* (ответ|сообщ)|языков\w* модел|"
    r"\bbots?\b|\brobots?\b|\bai\b|artificial intelligence|assistant|auto-?repl\w*|"
    r"automated (reply|response|message)|language model|\bllm\b|chatgpt|"
    r"штучн\w* інтелект|автовідпов\w*|sztuczn\w* inteligencj|\bki\b|künstliche intelligenz|"
    r"ربات|هوش مصنوعی|yapay zeka",
    re.IGNORECASE,
)


def reveals_bot(text: str) -> bool:
    return bool(_REVEAL.search(text))


OWNER_FIRST = "[владелец написал первым]"


def _last_incoming(chat_id: int) -> str:
    """Все сообщения собеседника после последнего ответа, а не одно последнее: «ты бот что ли?» и следом
    «ау» раньше доходили до проверки только как «ау», и сомнение собеседника проходило мимо."""
    lines = []
    for content in reversed(_history.get(key(chat_id), [])):
        text = (content.parts[0].text or "") if content.parts else ""
        if content.role != "user" or text.startswith(OWNER_FIRST):
            if lines:
                break
            continue
        lines.append(text)
    return "\n".join(reversed(lines))


async def _notify_owner(bot: Bot, chat_id: int, reason: str, incoming: str, draft: str) -> None:
    """Сообщает владельцу в чат с ботом, что секретарь промолчал."""
    text = (
        f"🤫 Секретарь не ответил в чате {chat_id}: {reason}.\n\n"
        f"Собеседник: {incoming[:500]}\n\nЧерновик (не отправлен): {draft[:500]}\n\n"
        "Ответь сам."
    )
    for owner in OWNER_IDS:
        try:
            await bot.send_message(owner, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("secretary: не удалось уведомить владельца %s: %s", owner, exc)


def setup(history: dict, trim: Callable[[list[types.Content]], None]) -> None:
    global _history, _trim
    _history, _trim = history, trim


def key(chat_id: int) -> int:
    return KEY_OFFSET + chat_id


async def _connection(bot: Bot, conn_id: str) -> BusinessConnection | None:
    conn = _connections.get(conn_id)
    if conn is None:
        try:
            conn = await bot.get_business_connection(conn_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("secretary: не удалось получить подключение %s: %s", conn_id, exc)
            return None
        _connections[conn_id] = conn
    return conn


@router.business_connection()
async def on_connection(conn: BusinessConnection) -> None:
    _connections[conn.id] = conn
    who = f"{conn.user.full_name} (@{conn.user.username}, id {conn.user.id})"
    if conn.user.id not in OWNER_IDS:
        log.warning("secretary: чужое подключение от %s — игнорирую", who)
        return
    state = "включён" if conn.is_enabled else "выключен"
    log.info("secretary: режим секретаря %s для %s", state, who)


def _describe(message: Message) -> str:
    """Текст сообщения для модели; у медиа без подписи — пометка о типе.

    Впереди — на что собеседник ответил и что переслал: «твоё сообщение» здесь —
    сообщение владельца (секретарь пишет от его имени), а пересланный чужой текст
    помечается, чтобы модель не принимала его за слова собеседника."""
    ctx = msgctx.context_lines(message, set(OWNER_IDS))
    body = _describe_body(message)
    return f"{ctx}\n{body}" if ctx else body


def _describe_body(message: Message) -> str:
    text = message.text or message.caption or ""
    kinds = {
        "photo": "фото", "video": "видео", "voice": "голосовое", "audio": "аудио",
        "document": "файл", "sticker": "стикер", "video_note": "кружок",
        "animation": "гифка", "location": "геопозиция", "contact": "контакт",
    }
    for attr, label in kinds.items():
        if getattr(message, attr, None):
            if attr == "sticker" and message.sticker.emoji:
                label += f" {message.sticker.emoji}"
            return f"[{label}] {text}".strip()
    return text


async def _append(chat_id: int, role: str, text: str) -> None:
    # Компактная реплика вместо types.Content — экономия памяти (см. storage.Msg).
    hist = _history.setdefault(key(chat_id), [])
    hist.append(storage.Msg(role, text))
    _trim(hist)
    await storage.append(key(chat_id), role, text)


@router.business_message()
async def on_business_message(message: Message, bot: Bot) -> None:
    if message.chat.type != "private" or message.sender_business_bot:
        return  # не личка или это наш же ответ

    conn = await _connection(bot, message.business_connection_id)
    if conn is None or not conn.is_enabled or conn.user.id not in OWNER_IDS:
        return

    chat_id = message.chat.id
    text = _describe(message)

    # Владелец написал сам: отменяем ожидающий ответ бота. Проверка стоит до «пустого текста»:
    # ответ опросом, кубиком или местом встречи — тоже ответ.
    if message.from_user and message.from_user.id == conn.user.id:
        task = _pending.pop(chat_id, None)
        if task:
            task.cancel()
            log.info("secretary: chat %s — владелец ответил сам, бот молчит", chat_id)
        text = text or "[сообщение]"
        if _history.get(key(chat_id)):
            await _append(chat_id, "model", f"[владелец] {text}")
        else:
            # Разговор начал владелец. Реплику модели в начале истории обрезка выбрасывает (история обязана
            # начинаться с пользователя), и секретарь потом не знал, о чём его спросили в ответ.
            await _append(chat_id, "user", f"{OWNER_FIRST} {text}")
        return
    if not text:
        return

    user_id = message.from_user.id if message.from_user else chat_id
    allowed, _ = antispam.check(user_id)
    if not allowed:
        return

    await _append(chat_id, "user", text)

    # Несколько сообщений подряд — один ответ на все: перезапускаем таймер.
    old = _pending.pop(chat_id, None)
    if old:
        old.cancel()
    _pending[chat_id] = asyncio.create_task(
        _reply_later(bot, chat_id, message.business_connection_id)
    )


async def _reply_later(bot: Bot, chat_id: int, conn_id: str) -> None:
    # Задача остаётся в _pending до самой отправки: владелец может ответить сам, пока модель думает
    # (это до минуты), и тогда ответ бота надо отменить, а не слать следом.
    try:
        await asyncio.sleep(SECRETARY_DELAY)
        await _reply(bot, chat_id, conn_id)
    except asyncio.CancelledError:
        return
    finally:
        if _pending.get(chat_id) is asyncio.current_task():
            _pending.pop(chat_id, None)


async def _reply(bot: Bot, chat_id: int, conn_id: str) -> None:
    try:
        await bot.send_chat_action(chat_id, "typing", business_connection_id=conn_id)
    except Exception:  # noqa: BLE001
        pass

    try:
        answer, model = await gemini_client.ask_secretary(
            storage.as_contents(_history.get(key(chat_id), []))
        )
    except Exception as exc:  # noqa: BLE001 — молчим: ошибку собеседнику не показываем
        log.warning("secretary: chat %s — модель не ответила: %s", chat_id, exc)
        return
    # Модель иногда копирует служебную пометку из истории — срезаем.
    answer = answer.removeprefix("[владелец]").strip()
    if not answer:
        return

    # Проверка перед отправкой: ответ не должен выдать бота и не должен
    # уверять, что пишет человек. Сомнения собеседника «это бот?» — тоже
    # стоп: на такое отвечает сам владелец. Если классификатор упал —
    # не отправляем (fail-closed).
    incoming = _last_incoming(chat_id)
    reason = None
    if reveals_bot(answer):
        reason = "ответ выдавал бота (стоп-слова)"
    else:
        try:
            verdict = await gemini_client.guard_secretary(incoming, answer)
        except Exception as exc:  # noqa: BLE001
            verdict = None
            reason = f"классификатор недоступен ({str(exc)[:80]})"
        if verdict:
            if verdict["asks_if_bot"]:
                reason = "собеседник спрашивает, не бот ли это"
            elif verdict["reveals_bot"]:
                reason = "ответ выдавал бота (классификатор)"
            elif verdict["claims_human"]:
                reason = "ответ уверял, что пишет человек"
    if reason:
        log.warning("secretary: chat %s — ответ заблокирован: %s | %r", chat_id, reason, answer[:200])
        await _notify_owner(bot, chat_id, reason, incoming, answer)
        return

    try:
        for i in range(0, len(answer), TG_MESSAGE_LIMIT):
            await bot.send_message(
                chat_id, answer[i : i + TG_MESSAGE_LIMIT], business_connection_id=conn_id
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("secretary: chat %s — не удалось отправить ответ: %s", chat_id, exc)
        return

    # Отправленное обязано попасть в историю, даже если задачу как раз отменяют.
    await asyncio.shield(_append(chat_id, "model", answer))
    log.info("secretary: chat %s — ответила %s", chat_id, model)
