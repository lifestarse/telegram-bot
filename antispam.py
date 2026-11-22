"""Защита от спама: лимит сообщений на пользователя и временный бан за флуд.

Каждое сообщение — это платный запрос к модели, поэтому лимит считаем
по пользователю (а не по чату): в группе один флудер не должен съедать
квоту остальных. Владельцы из OWNER_IDS лимитов не имеют.

Состояние живёт в памяти: после перезапуска счётчики и баны обнуляются —
для защиты от флуда этого достаточно.
"""
import logging
import time
from collections import defaultdict, deque
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import Message

from config import (
    ANTISPAM_BAN_STEPS,
    ANTISPAM_BURST,
    ANTISPAM_BURST_WINDOW,
    ANTISPAM_HOURLY,
    ANTISPAM_STRIKE_RESET,
    OWNER_IDS,
)

log = logging.getLogger(__name__)

# user_id -> времена последних сообщений (за последний час)
_hits: dict[int, deque] = defaultdict(deque)
# user_id -> до какого момента забанен
_banned_until: dict[int, float] = {}
# user_id -> (сколько раз банили, время последнего бана)
_strikes: dict[int, tuple[int, float]] = {}
# user_id -> уже предупредили в текущем окне (чтобы не отвечать на каждый спам)
_warned: set[int] = set()


def _fmt(seconds: float) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600} ч"
    if seconds >= 60:
        return f"{seconds // 60} мин"
    return f"{seconds} с"


def check(user_id: int, now: float | None = None) -> tuple[bool, str | None]:
    """(пропустить ли сообщение, текст ответа нарушителю или None — молчать)."""
    now = now or time.time()

    until = _banned_until.get(user_id, 0)
    if until > now:
        return False, None  # в бане молчим, чтобы не кормить флудера ответами

    hits = _hits[user_id]
    while hits and hits[0] <= now - 3600:
        hits.popleft()
    recent = sum(1 for t in hits if t > now - ANTISPAM_BURST_WINDOW)

    if recent >= ANTISPAM_BURST:
        # Флуд: даём бан, каждый следующий — длиннее.
        count, last = _strikes.get(user_id, (0, 0))
        if now - last > ANTISPAM_STRIKE_RESET:
            count = 0
        duration = ANTISPAM_BAN_STEPS[min(count, len(ANTISPAM_BAN_STEPS) - 1)]
        _strikes[user_id] = (count + 1, now)
        _banned_until[user_id] = now + duration
        _warned.discard(user_id)
        log.warning("antispam: user %s забанен на %s (нарушение №%s)", user_id, _fmt(duration), count + 1)
        return False, f"Слишком много сообщений подряд. Бот не будет отвечать тебе {_fmt(duration)}."

    if len(hits) >= ANTISPAM_HOURLY:
        wait = hits[0] + 3600 - now
        if user_id in _warned:
            return False, None
        _warned.add(user_id)
        log.warning("antispam: user %s упёрся в часовой лимит", user_id)
        return False, f"Лимит {ANTISPAM_HOURLY} сообщений в час исчерпан. Попробуй через {_fmt(wait)}."

    _warned.discard(user_id)
    hits.append(now)
    return True, None


class AntiSpamMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        if user is None or user.id in OWNER_IDS:
            return await handler(event, data)

        allowed, reply = check(user.id)
        if allowed:
            return await handler(event, data)
        if reply:
            try:
                await event.answer(reply)
            except Exception:  # noqa: BLE001
                pass
        return None
