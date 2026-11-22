"""Инлайн-режим: «@бот вопрос» в любом чате → ответ нейросети от имени написавшего.

Telegram шлёт инлайн-запрос на каждое нажатие клавиши, а модель думает секунды,
поэтому отвечать прямо в списке результатов нельзя. Схема такая:
  1. В списке показываем один пункт «Спросить: …». Если такой вопрос уже задавали —
     сразу готовый ответ из базы (inline.db), без запроса к модели.
  2. Человек выбирает пункт — в чат уходит сообщение «вопрос + ⏳ думаю…» с кнопкой.
  3. Бот получает уведомление о выборе (chosen_inline_result), спрашивает модель и
     правит то сообщение на готовый ответ. Если уведомления в BotFather выключены,
     то же самое делает нажатие кнопки под сообщением.

База: кэш ответов (один и тот же вопрос не тратит квоту дважды), ожидающие вопросы
и счётчик запросов на человека в сутки.
"""
import asyncio
import hashlib
import logging
import re
import sqlite3
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
)
from google.genai import types

import gemini_client
from config import MODELS, OWNER_IDS, WEAK_MODELS

log = logging.getLogger("inline")
router = Router(name="inline")

DB = str(Path(__file__).parent / "inline.db")
DAILY_LIMIT = 30          # запросов к модели в сутки на человека (владельцам без лимита)
CACHE_DAYS = 14           # сколько живёт готовый ответ
MIN_QUERY = 3             # короче — не вопрос
MAX_QUERY = 250           # предел Telegram на текст инлайн-запроса — 256 знаков
ANSWER_LIMIT = 3500       # с запасом до 4096 знаков сообщения

PROMPT = (
    "Ты отвечаешь на вопрос, который человек задал через инлайн-режим Telegram-бота; ответ будет "
    "отправлен в чат от его имени. Отвечай сразу по сути, на языке вопроса, коротко: обычно 1–5 "
    "предложений, максимум 900 знаков. Без приветствий, без «конечно» и без пересказа вопроса. "
    "Простой текст без markdown, заголовков и списков со звёздочками. Если вопрос требует свежих "
    "данных, которых у тебя нет (курс, погода, новости), скажи об этом одной фразой."
)

_inflight: dict[str, asyncio.Lock] = {}


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init() -> None:
    with _db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, query TEXT NOT NULL, "
                  "answer TEXT NOT NULL, model TEXT, ts REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS pending (key TEXT PRIMARY KEY, query TEXT NOT NULL, ts REAL NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS usage (user_id INTEGER NOT NULL, day TEXT NOT NULL, "
                  "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, day))")
        c.execute("DELETE FROM pending WHERE ts < ?", (time.time() - 86400,))
        c.execute("DELETE FROM cache WHERE ts < ?", (time.time() - CACHE_DAYS * 86400,))


def _norm(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip().lower()).rstrip("?!. ")


def _key(query: str) -> str:
    return hashlib.sha1(_norm(query).encode()).hexdigest()[:24]


def _cached(key: str) -> str | None:
    with _db() as c:
        row = c.execute("SELECT answer FROM cache WHERE key = ? AND ts > ?",
                        (key, time.time() - CACHE_DAYS * 86400)).fetchone()
        if row:
            c.execute("UPDATE cache SET hits = hits + 1 WHERE key = ?", (key,))
        return row[0] if row else None


def _remember_pending(key: str, query: str) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO pending (key, query, ts) VALUES (?, ?, ?)", (key, query, time.time()))


def _pending(key: str) -> str | None:
    with _db() as c:
        row = c.execute("SELECT query FROM pending WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def _store(key: str, query: str, answer: str, model: str) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO cache (key, query, answer, model, ts, hits) VALUES (?, ?, ?, ?, ?, 0)",
                  (key, query, answer, model, time.time()))


def _spend(user_id: int) -> bool:
    """Списывает один запрос к модели. False — суточный лимит исчерпан."""
    if user_id in OWNER_IDS:
        return True
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with _db() as c:
        row = c.execute("SELECT n FROM usage WHERE user_id = ? AND day = ?", (user_id, day)).fetchone()
        if row and row[0] >= DAILY_LIMIT:
            return False
        c.execute("INSERT INTO usage (user_id, day, n) VALUES (?, ?, 1) "
                  "ON CONFLICT(user_id, day) DO UPDATE SET n = n + 1", (user_id, day))
        return True


def _message(query: str, answer: str) -> str:
    return f"❓ {query}\n\n{answer}"[:4090]


async def _generate(query: str) -> tuple[str, str]:
    cfg = types.GenerateContentConfig(system_instruction=PROMPT,
                                      thinking_config=types.ThinkingConfig(thinking_level="LOW"))
    models = list(dict.fromkeys(WEAK_MODELS + MODELS))
    response, model = await asyncio.wait_for(
        gemini_client._request(models, "secretary", [gemini_client.user_part(query)], cfg=cfg), 60)
    return (response.text or "").strip()[:ANSWER_LIMIT], model


async def _fulfil(bot: Bot, inline_message_id: str, key: str, query: str, user_id: int) -> None:
    """Получает ответ (из базы или от модели) и правит отправленное сообщение."""
    lock = _inflight.setdefault(inline_message_id, asyncio.Lock())
    if lock.locked():
        return  # уже отвечаем на это сообщение (уведомление и кнопка пришли одновременно)
    async with lock:
        try:
            answer = await asyncio.to_thread(_cached, key)
            if answer is None:
                if not await asyncio.to_thread(_spend, user_id):
                    answer = f"На сегодня лимит инлайн-запросов исчерпан ({DAILY_LIMIT} в сутки)."
                else:
                    try:
                        answer, model = await _generate(query)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("инлайн: модель не ответила на %r: %s", query[:80], str(exc)[:120] or type(exc).__name__)
                        answer, model = "", ""
                    if answer:
                        await asyncio.to_thread(_store, key, query, answer, model)
                        log.info("инлайн: %s ответила на %r", model, query[:80])
                    else:
                        answer = "Не получилось ответить, попробуй ещё раз чуть позже."
            await bot.edit_message_text(text=_message(query, answer), inline_message_id=inline_message_id,
                                        reply_markup=None)
        except Exception as exc:  # noqa: BLE001
            log.warning("инлайн: не удалось обновить сообщение: %s", str(exc)[:150])
        finally:
            _inflight.pop(inline_message_id, None)


@router.inline_query()
async def on_inline_query(q: InlineQuery) -> None:
    query = q.query.strip()[:MAX_QUERY]
    if len(query) < MIN_QUERY:
        await q.answer([], cache_time=5, is_personal=True,
                       switch_pm_text="Напиши вопрос после имени бота", switch_pm_parameter="inline")
        return
    key = _key(query)
    answer = await asyncio.to_thread(_cached, key)
    if answer is not None:
        # Готовый ответ — отправляется сразу, без ожидания и без запроса к модели.
        result = InlineQueryResultArticle(
            id="c" + key, title="Ответ готов", description=answer[:120],
            input_message_content=InputTextMessageContent(message_text=_message(query, answer)))
    else:
        await asyncio.to_thread(_remember_pending, key, query)
        result = InlineQueryResultArticle(
            id="a" + key, title="Спросить нейросеть", description=query[:120],
            input_message_content=InputTextMessageContent(message_text=_message(query, "⏳ думаю…")),
            # Кнопка нужна по двум причинам: только с ней Telegram отдаёт боту id
            # отправленного сообщения, и ею же можно запросить ответ вручную.
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔄 Получить ответ", callback_data="inl:" + key)]]))
    await q.answer([result], cache_time=0, is_personal=True)


@router.chosen_inline_result()
async def on_chosen(chosen: ChosenInlineResult, bot: Bot) -> None:
    if not chosen.result_id.startswith("a") or not chosen.inline_message_id:
        return
    query = chosen.query.strip()[:MAX_QUERY]
    await _fulfil(bot, chosen.inline_message_id, chosen.result_id[1:], query, chosen.from_user.id)


@router.callback_query(F.data.startswith("inl:"))
async def on_button(cb: CallbackQuery, bot: Bot) -> None:
    key = cb.data[4:]
    query = await asyncio.to_thread(_pending, key)
    if not cb.inline_message_id or not query:
        await cb.answer("Вопрос устарел, задай его заново", show_alert=False)
        return
    await cb.answer("Думаю…")
    await _fulfil(bot, cb.inline_message_id, key, query, cb.from_user.id)
