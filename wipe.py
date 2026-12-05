"""Очистка аккаунта по просьбе из админки: свои и чужие сообщения, выход из групп и каналов и прочее.

Как это устроено:
1. Админка присылает служебный запрос wipe_start с выбранными пунктами и введённым @ником. Бот сверяет ник
   с аккаунтом и пишет в «Избранное» этого аккаунта, что именно будет удалено, и код.
2. Владелец аккаунта отвечает на это сообщение «УДАЛИТЬ <код>» из своего Telegram — только тогда работа
   начинается. Через 10 минут запрос истекает.
3. Работа идёт фоном внутри запущенного бота (второй раз сессию открыть нельзя). Ход пишется в DATA/wipe.json,
   админка его показывает. После перезапуска бота работа продолжается с того же места.
4. Остановить: кнопка в админке или «СТОП» в «Избранном».

Telegram не даёт удалить чужие сообщения в группах без прав админа, поэтому там их можно только скрыть у себя.
Секретные чаты живут только на устройствах, до них бот не дотягивается.
"""
import asyncio
import json
import logging
import random
import re
import secrets
import time
from pathlib import Path

from telethon import errors, functions, types, utils

log = logging.getLogger("userbot")

# Ключи пунктов — те же, что в админке (admin/botadmin/wipe.py). Здесь — как их назвать в «Избранном».
OPTIONS = {
    "out_private": "мои сообщения в личках — у обоих",
    "in_private": "сообщения собеседников в личках — у обоих",
    "out_groups": "мои сообщения в группах — у всех",
    "in_groups_self": "чужие сообщения в группах — только у меня",
    "in_groups_all": "ВСЯ переписка групп, где я админ, — у всех участников",
    "out_channels": "мои посты в каналах, где я админ",
    "leave_groups": "выйти из групп",
    "leave_channels": "отписаться от каналов",
    "leave_owned": "выходить и из своих групп и каналов",
    "bots": "переписки с ботами",
    "saved": "«Избранное»",
    "contacts": "контакты",
    "photos": "фото профиля",
    "stories": "истории",
    "drafts": "черновики",
    "stop_after": "после очистки выключить бота",
}
# Пункты-уточнения: сами по себе ничего не удаляют.
MODIFIERS = {"leave_owned", "stop_after"}
CODE_TTL = 600            # сколько ждать подтверждения в «Избранном»
SERVICE_IDS = {777000}    # служебный чат Telegram с кодами входа не трогаем
STATE_NAME = "wipe.json"
SERVED_FILE = "wipe_served.json"
LOG_KEEP = 40
FLOOD_CAP = 6 * 3600      # дольше ждать Telegram не будем: пауза в отчёте, работа продолжится после неё
PAUSE = 1.0               # множитель пауз между запросами (тесты ставят 0)

STATE: dict = {}
SERVED: set[int] = set()  # чаты, где бот работает: из них не выходим (иначе при старте он зайдёт обратно)
SERVED_NAMES: set[str] = set()   # они же по настройке USERBOT_GROUP (@ник или id) — на случай, если чат не запустился
_GROUPS: list[str] = []
READY = False             # бот закончил запуск чатов: только после этого очистка начинается или продолжается
_PATH: Path | None = None
_cancel = asyncio.Event()
_job: asyncio.Task | None = None


class Skip(Exception):
    """Этот шаг сделать нельзя (нет прав, чат закрыт) — идём дальше."""


class Cancelled(Exception):
    pass


def _errs(*names: str) -> tuple:
    """Классы ошибок Telethon по именам; тех, которых нет в этой версии, просто нет в списке."""
    return tuple(e for e in (getattr(errors, n, None) for n in names) if isinstance(e, type))


SKIP_ERRORS = _errs("MessageDeleteForbiddenError", "ChatAdminRequiredError", "ChannelPrivateError", "ChannelInvalidError",
                    "ChatIdInvalidError", "ChatForbiddenError", "ChannelPublicGroupNaError", "UserBannedInChannelError",
                    "UserNotParticipantError", "PeerIdInvalidError", "InputUserDeactivatedError",
                    "MessageIdInvalidError", "MessageIdsEmptyError", "UserCreatorError", "ChatWriteForbiddenError",
                    "StoryIdEmptyError", "BadRequestError", "ForbiddenError") + (TypeError,)
FATAL_ERRORS = _errs("UserDeactivatedError", "UserDeactivatedBanError", "AuthKeyUnregisteredError", "AuthKeyError",
                     "SessionRevokedError", "SessionExpiredError", "UnauthorizedError")
FLOOD_ERRORS = _errs("FloodWaitError", "FloodPremiumWaitError", "SlowModeWaitError")
RETRY_ERRORS = _errs("ServerError", "TimedOutError", "RpcCallFailError") + (ConnectionError, asyncio.TimeoutError, OSError)


# ---------- состояние ----------

def setup(data_dir: Path, groups: list[str] | None = None) -> None:
    global _PATH, _cancel, _job, READY
    _PATH = Path(data_dir) / STATE_NAME
    _cancel = asyncio.Event()
    _job = None
    READY = False
    SERVED_NAMES.clear()
    _GROUPS[:] = [str(g).strip() for g in groups or [] if str(g).strip()]
    for g in _GROUPS:
        name = g.rsplit("/", 1)[-1].lstrip("@").lower()
        if name and "+" not in g and "joinchat" not in g:
            SERVED_NAMES.add(name)
    # id рабочих чатов с прошлых запусков: чат по ссылке-приглашению узнаётся только после входа в него
    known = _json(Path(data_dir) / SERVED_FILE, {})
    SERVED.update(int(v) for k, v in known.items() if k in _GROUPS and str(v).lstrip("-").isdigit())
    STATE.clear()
    try:
        STATE.update(json.loads(_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass


def _json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def add_served(group: str, peer_id: int) -> None:
    """Рабочий чат запущен: запоминаем его id (и на диске — для следующих запусков)."""
    SERVED.add(peer_id)
    if _PATH is None:
        return
    f = _PATH.with_name(SERVED_FILE)
    known = _json(f, {})
    if known.get(group) != peer_id:
        known[group] = peer_id
        try:
            f.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


def save() -> None:
    if _PATH is None:
        return
    STATE["ts"] = int(time.time())
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_PATH)


def busy() -> bool:
    """Идёт очистка — бот в это время сам ничего не пишет, чтобы не оставлять новых сообщений."""
    return STATE.get("status") == "running"


def note(text: str) -> None:
    log.info("очистка: %s", text)
    STATE.setdefault("log", []).append([int(time.time()), text[:300]])
    STATE["log"] = STATE["log"][-LOG_KEEP:]
    save()


def count(key: str, n: int = 1) -> None:
    if n:
        c = STATE.setdefault("counts", {})
        c[key] = c.get(key, 0) + n


def public() -> dict:
    """То, что видит админка: без кода подтверждения."""
    return {k: v for k, v in STATE.items() if k not in ("code", "prompt_id")}


def _norm_user(s: str) -> str:
    return str(s or "").strip().lstrip("@").lower()


def matches_account(typed: str, me: dict) -> bool:
    """Введённое совпадает с ником аккаунта (без @, без учёта регистра) или с его числовым id."""
    t = _norm_user(typed)
    return bool(t) and (t == _norm_user(me.get("username")) or t == str(me.get("id")))


def is_served(ent) -> bool:
    """Рабочий чат бота: запущен (SERVED) или указан в настройке, даже если сейчас не запустился."""
    if utils.get_peer_id(ent) in SERVED:
        return True
    names = {str(getattr(ent, "id", "")), str(utils.get_peer_id(ent)), _norm_user(getattr(ent, "username", ""))}
    names.update(_norm_user(u.username) for u in (getattr(ent, "usernames", None) or []) if getattr(u, "username", None))
    return bool(SERVED_NAMES & (names - {""}))


def _summary(opts: list[str]) -> str:
    return "\n".join("• " + OPTIONS[o] for o in opts if o in OPTIONS)


# ---------- запросы к Telegram с паузами, флудом и отменой ----------

async def _sleep(sec: float) -> None:
    """Пауза, которую прерывает отмена."""
    try:
        await asyncio.wait_for(_cancel.wait(), sec)
    except asyncio.TimeoutError:
        return
    raise Cancelled


async def call(fn, *, pause: float = 0.6):
    """Вызов с ожиданием флуд-лимита и повтором при сбоях сети. Ошибки «нельзя» → Skip."""
    tries = 0
    while True:
        if _cancel.is_set():
            raise Cancelled
        try:
            try:
                res = await fn()
            except errors.MultiError as multi:   # список запросов: Telethon складывает ошибки сюда
                first = next((e for e in multi.exceptions if e), None)
                if first is None:
                    res = multi.results
                else:
                    raise first from multi
        except FLOOD_ERRORS as exc:
            sec = int(getattr(exc, "seconds", 30) or 30) + 2
            until = int(time.time()) + min(sec, FLOOD_CAP)
            STATE["flood_until"] = until
            note(f"Telegram просит подождать {sec // 60} мин {sec % 60} с")
            await _sleep(min(sec, FLOOD_CAP))
            STATE.pop("flood_until", None)
            save()
            continue
        except FATAL_ERRORS:
            raise
        except RETRY_ERRORS as exc:
            # Сеть или сервер Telegram: ждём и повторяем, пока не наладится (пауза растёт до минуты). Пропускать
            # нельзя — иначе чат с неудалёнными сообщениями считался бы готовым.
            tries += 1
            if tries in (1, 10, 100):
                note(f"сбой связи ({type(exc).__name__}) — повторяю")
            await _sleep(min(60, 5 * tries) * PAUSE)
            continue
        except SKIP_ERRORS as exc:
            raise Skip(type(exc).__name__) from exc
        except errors.RPCError as exc:   # прочие отказы Telegram: этот шаг пропускаем, работа идёт дальше
            raise Skip(type(exc).__name__) from exc
        if pause and PAUSE:
            await _sleep(pause * PAUSE * random.uniform(0.8, 1.3))
        return res


async def _history_loop(c, req_factory) -> int:
    """messages.deleteHistory / deleteParticipantHistory удаляют порциями: повторяем, пока offset > 0."""
    total = 0
    for _ in range(10000):
        res = await call(lambda: c(req_factory()))
        total += int(getattr(res, "pts_count", 0) or 0)
        if not getattr(res, "offset", 0):
            break
    return total


async def _delete_ids(c, entity, ids: list[int], revoke: bool = True) -> int:
    """По 100 id за запрос. Запросы шлём сами: delete_messages Telethon отправляет списком, и тогда флуд-лимит и
    отказы приходят упакованными в MultiError."""
    done = 0
    for i in range(0, len(ids), 100):
        part = ids[i:i + 100]
        if isinstance(entity, types.Channel):
            req = functions.channels.DeleteMessagesRequest(channel=entity, id=part)
        else:
            req = functions.messages.DeleteMessagesRequest(id=part, revoke=revoke)
        res = await call(lambda: c(req))
        got = getattr(res, "pts_count", None)
        done += len(part) if got is None else int(got)
    return done


async def _delete_where(c, entity, pick, **search) -> int:
    """Листает историю страницами по 100 (каждая — через call(): флуд, сбои, отмена) и удаляет подходящие."""
    total, offset = 0, 0
    for _ in range(1_000_000):
        page = await call(lambda: c.get_messages(entity, limit=100, offset_id=offset, **search), pause=0.8)
        page = [m for m in (page or []) if getattr(m, "id", None)]
        if not page:
            break
        ids = [m.id for m in page if pick(m)]
        if ids:
            total += await _delete_ids(c, entity, ids)
        offset = min(m.id for m in page)
        if offset <= 1:
            break
    return total


async def _delete_scheduled(c, entity) -> int:
    try:
        res = await call(lambda: c(functions.messages.GetScheduledHistoryRequest(peer=entity, hash=0)), pause=0.3)
    except Skip:
        return 0
    ids = [m.id for m in getattr(res, "messages", []) if getattr(m, "id", None)]
    if ids:
        await call(lambda: c(functions.messages.DeleteScheduledMessagesRequest(peer=entity, id=ids)))
    return len(ids)


# ---------- что за чат ----------

def kind_of(ent) -> str:
    if isinstance(ent, types.User):
        if ent.is_self:
            return "self"
        if ent.id in SERVICE_IDS:
            return "service"
        return "bot" if ent.bot else "private"
    if isinstance(ent, (types.ChatForbidden, types.ChannelForbidden)):
        return "forbidden"
    if isinstance(ent, types.Chat):
        return "group" if not ent.deactivated else "old_group"
    if isinstance(ent, types.Channel):
        if getattr(ent, "monoforum", False):
            return "skip"
        return "group" if (ent.megagroup or ent.gigagroup) else "channel"
    return "skip"


def is_admin(ent, right: str = "delete_messages") -> bool:
    if getattr(ent, "creator", False):
        return True
    rights = getattr(ent, "admin_rights", None)
    return bool(rights and getattr(rights, right, False))


# ---------- шаги по одному чату ----------

async def wipe_private(c, ent, opts: set) -> None:
    out, inc = "out_private" in opts, "in_private" in opts
    if kind_of(ent) == "bot":   # чаты с ботами — только своей галочкой, личные пункты их не трогают
        if "bots" in opts:
            await _history_loop(c, lambda: functions.messages.DeleteHistoryRequest(peer=ent, max_id=0, revoke=True))
            count("bots")
        return
    if out and inc:   # вся переписка у обоих — одним запросом (по порциям), чат исчезает из списка
        count("msgs_private", await _history_loop(
            c, lambda: functions.messages.DeleteHistoryRequest(peer=ent, max_id=0, revoke=True)))
    elif out or inc:
        count("msgs_private", await _delete_where(c, ent, lambda m: bool(m.out) == out))
    if out:
        count("scheduled", await _delete_scheduled(c, ent))


async def _step(ent, what: str, coro) -> None:
    """Один шаг по чату: если он невозможен, остальные шаги по этому чату всё равно делаем."""
    try:
        await coro
    except Skip as exc:
        count("skipped")
        note(f"{_title(ent)}: {what} — не вышло ({exc})")


async def wipe_group(c, ent, opts: set, served: bool) -> None:
    channel = isinstance(ent, types.Channel)
    admin = is_admin(ent)
    everything = []

    async def all_for_everyone():
        if channel:
            await call(lambda: c(functions.channels.DeleteHistoryRequest(channel=ent, max_id=0, for_everyone=True)))
        else:
            await _delete_where(c, ent, lambda m: not m.action)
        count("groups_cleared_all")
        everything.append(1)

    async def own():
        n = 0
        if channel and admin:
            try:
                n = await _history_loop(c, lambda: functions.channels.DeleteParticipantHistoryRequest(
                    channel=ent, participant=types.InputPeerSelf()))
            except Skip:
                n = 0
        n += await _delete_where(c, ent, lambda m: bool(m.out), from_user="me")   # то, что осталось (или всё, если не админ)
        count("msgs_groups", n)
        count("scheduled", await _delete_scheduled(c, ent))

    async def hide():
        if channel:
            await call(lambda: c(functions.channels.DeleteHistoryRequest(channel=ent, max_id=0, for_everyone=False)))
        else:
            await _history_loop(c, lambda: functions.messages.DeleteHistoryRequest(
                peer=ent, max_id=0, just_clear=True, revoke=False))
        count("groups_hidden")

    if "in_groups_all" in opts and admin:
        await _step(ent, "стереть всю переписку у всех", all_for_everyone())
    if "out_groups" in opts and not everything:
        await _step(ent, "удалить мои сообщения", own())
    if "in_groups_self" in opts and not everything:
        await _step(ent, "скрыть историю у меня", hide())
    if "leave_groups" in opts:
        await _step(ent, "выйти", _leave(c, ent, opts, served, "left_groups"))


async def wipe_old_group(c, ent, opts: set) -> None:
    """Обычная группа, ставшая супергруппой: её старая история видна участникам отдельно."""
    erased = False
    if "in_groups_all" in opts and is_admin(ent):
        async def everyone():
            nonlocal erased
            await _delete_where(c, ent, lambda m: not m.action)
            erased = True
        await _step(ent, "стереть старую историю у всех", everyone())
    if "out_groups" in opts and not erased:   # у всех стереть не дали — убираем хотя бы свои, как в wipe_group
        async def own():
            count("msgs_groups", await _delete_where(c, ent, lambda m: bool(m.out), from_user="me"))
        await _step(ent, "удалить мои сообщения", own())
    if "in_groups_self" in opts or "leave_groups" in opts:
        await _step(ent, "убрать старую историю у меня", _history_loop(c, lambda: functions.messages.DeleteHistoryRequest(
            peer=ent, max_id=0, just_clear="leave_groups" not in opts, revoke=False)))


async def wipe_channel(c, ent, opts: set, served: bool) -> None:
    if "out_channels" in opts and is_admin(ent):
        async def posts():
            count("posts", await _delete_where(c, ent, lambda m: bool(m.out) and not m.action))
        await _step(ent, "удалить мои посты", posts())
    if "leave_channels" in opts:
        await _step(ent, "отписаться", _leave(c, ent, opts, served, "left_channels"))


async def _leave(c, ent, opts: set, served: bool, key: str) -> None:
    if served:
        note(f"{_title(ent)}: не выхожу — в этом чате работает бот (уберите его в разделе «Чаты»)")
        count("kept_served")
        return
    if getattr(ent, "creator", False) and "leave_owned" not in opts:
        count("kept_owned")
        return
    if isinstance(ent, types.Channel):
        await call(lambda: c(functions.channels.LeaveChannelRequest(channel=ent)), pause=3)
    else:
        await call(lambda: c.delete_dialog(ent), pause=2)
    count(key)


def _title(ent) -> str:
    return (getattr(ent, "title", None) or " ".join(filter(None, [getattr(ent, "first_name", ""),
                                                                    getattr(ent, "last_name", "")]))
            or str(getattr(ent, "id", "?")))[:60]


# ---------- остальное ----------

async def wipe_contacts(c) -> None:
    res = await call(lambda: c(functions.contacts.GetContactsRequest(hash=0)))
    users = [u for u in getattr(res, "users", []) if isinstance(u, types.User)]
    for i in range(0, len(users), 100):
        part = [utils.get_input_user(u) for u in users[i:i + 100]]
        await call(lambda: c(functions.contacts.DeleteContactsRequest(id=part)))
        count("contacts", len(part))


async def wipe_photos(c) -> None:
    photos = await call(lambda: c.get_profile_photos("me", limit=1000))
    ids = [utils.get_input_photo(p) for p in photos]
    for i in range(0, len(ids), 50):
        part = ids[i:i + 50]
        await call(lambda: c(functions.photos.DeletePhotosRequest(id=part)))
        count("photos", len(part))


async def wipe_stories(c) -> None:
    seen: set[int] = set()
    for req in (functions.stories.GetStoriesArchiveRequest, functions.stories.GetPinnedStoriesRequest):
        offset = 0
        for _ in range(200):
            res = await call(lambda: c(req(peer=types.InputPeerSelf(), offset_id=offset, limit=100)))
            got = [s.id for s in getattr(res, "stories", []) if getattr(s, "id", None) and s.id not in seen]
            if not got:
                break
            seen.update(got)
            offset = min(got)
    ids = sorted(seen)
    for i in range(0, len(ids), 100):
        part = ids[i:i + 100]
        await call(lambda: c(functions.stories.DeleteStoriesRequest(peer=types.InputPeerSelf(), id=part)))
        count("stories", len(part))


# ---------- сама работа ----------

async def _report(c, text: str) -> None:
    try:
        await c.send_message("me", text)
    except Exception as exc:  # noqa: BLE001
        log.warning("очистка: написать в «Избранное» не вышло: %s", str(exc)[:120] or type(exc).__name__)


def _counts_text() -> str:
    names = {"msgs_private": "сообщений в личках", "msgs_groups": "моих сообщений в группах", "posts": "постов",
             "scheduled": "отложенных", "groups_cleared_all": "групп очищено у всех",
             "groups_hidden": "групп скрыто у меня", "left_groups": "групп покинуто",
             "left_channels": "каналов покинуто", "bots": "чатов с ботами", "contacts": "контактов",
             "photos": "фото профиля", "stories": "историй", "kept_served": "рабочих чатов бота оставлено",
             "kept_owned": "своих групп и каналов оставлено", "skipped": "пропущено (нет прав или чат закрыт)"}
    cnt = STATE.get("counts", {})
    return "\n".join(f"• {names.get(k, k)}: {v}" for k, v in cnt.items() if v) or "• ничего не нашлось"


def _forbidden_option(ent) -> str:
    """Закрытый для нас чат: группа (обычная или супергруппа) — галочка групп, канал — галочка каналов."""
    if isinstance(ent, types.ChatForbidden) or getattr(ent, "megagroup", False):
        return "leave_groups"
    return "leave_channels"


async def run_job(c, stop) -> None:
    """Проход по всем чатам аккаунта, потом остальное. Готовые чаты помнит в STATE["done"] — после перезапуска
    продолжает со следующего."""
    opts = set(STATE.get("opts", []))
    done = set(STATE.setdefault("done", []))
    note("начинаю" if not done else f"продолжаю (готово чатов: {len(done)})")
    try:
        dialogs = await call(lambda: c.get_dialogs(limit=None, ignore_migrated=False), pause=1)
        ids = {d.id for d in dialogs}
        STATE["total"] = len(ids | done)   # ушедшие из списка (уже удалённые) чаты тоже считаются готовыми
        STATE["done_n"] = len(done)
        save()
        for d in dialogs:
            ent = d.entity
            pid = d.id
            if pid in done:
                continue
            kind = kind_of(ent)
            STATE["current"] = _title(ent)
            save()
            try:
                if kind in ("private", "bot"):
                    await wipe_private(c, ent, opts)
                elif kind == "group":
                    await wipe_group(c, ent, opts, is_served(ent))
                elif kind == "channel":
                    await wipe_channel(c, ent, opts, is_served(ent))
                elif kind == "old_group":
                    await wipe_old_group(c, ent, opts)
                elif kind == "forbidden" and _forbidden_option(ent) in opts:
                    await call(lambda: c.delete_dialog(ent), pause=1)   # закрытый для нас чат — только убрать из списка
                    count("left_groups" if _forbidden_option(ent) == "leave_groups" else "left_channels")
            except Skip as exc:
                count("skipped")
                note(f"{_title(ent)}: пропускаю ({exc})")
            done.add(pid)
            STATE["done"] = sorted(done)
            STATE["done_n"] = len(done)
            save()
        STATE["current"] = ""
        for key, fn, what in (("contacts", wipe_contacts, "контакты"), ("photos", wipe_photos, "фото профиля"),
                              ("stories", wipe_stories, "истории")):
            if key in opts and key not in STATE.setdefault("extra_done", []):
                STATE["current"] = what
                save()
                try:
                    await fn(c)
                except Skip as exc:
                    count("skipped")
                    note(f"{what}: не вышло ({exc})")
                STATE["extra_done"].append(key)
                save()
        if "drafts" in opts:
            try:
                await call(lambda: c(functions.messages.ClearAllDraftsRequest()))
            except Skip:
                pass
        if "saved" in opts:   # последним: здесь же лежит запрос на подтверждение
            STATE["current"] = "«Избранное»"
            save()
            try:
                await _history_loop(c, lambda: functions.messages.DeleteHistoryRequest(
                    peer=types.InputPeerSelf(), max_id=0, just_clear=True))
            except Skip as exc:
                note(f"«Избранное»: не вышло ({exc})")
        STATE.update(status="done", current="", finished=int(time.time()))
        note("готово")
        await _report(c, "✅ Очистка аккаунта закончена.\n" + _counts_text())
    except Cancelled:
        STATE.update(status="cancelled", current="", finished=int(time.time()))
        note("остановлено")
        await _report(c, "⏹ Очистка остановлена. Уже удалённое не вернуть. Если запустить её снова с теми же "
                         "пунктами, она продолжит с того же места.\n" + _counts_text())
        return
    except FATAL_ERRORS as exc:
        STATE.update(status="error", current="", finished=int(time.time()), error=type(exc).__name__)
        note(f"сессия больше не работает ({type(exc).__name__})")
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("очистка упала")
        STATE.update(status="error", current="", finished=int(time.time()), error=str(exc)[:200] or type(exc).__name__)
        note("ошибка: " + (str(exc)[:150] or type(exc).__name__))
        await _report(c, "⚠ Очистка прервалась из-за ошибки. Запустите её снова из админки с теми же пунктами — "
                         "готовые чаты она пропустит.")
        return
    if "stop_after" in opts and stop:
        note("выключаю бота, как просили")
        await stop()


def _start_job(c, stop) -> None:
    """Запускает работу, если бот уже закончил запуск чатов (иначе её запустит resume()). Флаг отмены здесь не
    сбрасываем: «СТОП», пришедший до старта, должен остановить работу."""
    global _job
    if not READY or (_job and not _job.done()):
        return
    _job = asyncio.get_running_loop().create_task(run_job(c, stop))


# ---------- запрос, подтверждение, отмена ----------

async def request(c, me: dict, arg: str) -> dict:
    """wipe_start из админки: проверяет ник и пишет в «Избранное» запрос на подтверждение."""
    try:
        d = json.loads(arg or "{}")
    except ValueError:
        return {"ok": False, "error": "Непонятный запрос"}
    opts = [o for o in OPTIONS if o in set(d.get("opts") or [])]
    if not [o for o in opts if o not in MODIFIERS]:
        return {"ok": False, "error": "Отметьте, что удалить"}
    if not matches_account(d.get("username", ""), me):
        return {"ok": False, "error": "Это не тот аккаунт: введите его @ник или числовой id"}
    if STATE.get("status") == "running":
        return {"ok": False, "error": "Очистка уже идёт"}
    code = f"{secrets.randbelow(9000) + 1000}"
    text = ("⚠ Из админки запрошена очистка этого аккаунта. Будет удалено:\n" + _summary(opts)
            + "\n\nЭто нельзя отменить. Чтобы подтвердить, ответьте на это сообщение текстом:\n"
            f"УДАЛИТЬ {code}\n\nЗапрос действует 10 минут. Если это не вы — ничего не отвечайте "
            "и смените ссылку на админку. Остановить уже начатую очистку: напишите здесь СТОП.")
    try:
        sent = await c.send_message("me", text)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "Не удалось написать в «Избранное»: " + (str(exc)[:100] or type(exc).__name__)}
    # Прерванная (ошибкой или «СТОП») очистка с теми же пунктами продолжается: готовые чаты не проходим заново.
    carry = progress()
    if STATE.get("status") == "done" or sorted(STATE.get("opts", [])) != sorted(opts):
        carry = {}
    STATE.clear()
    STATE.update(status="waiting", opts=opts, code=code, prompt_id=sent.id, requested=int(time.time()),
                 expires=int(time.time()) + CODE_TTL, by=str(d.get("by") or "админка")[:60], counts={}, log=[])
    if carry:
        STATE["carry"] = carry
    note("ждём подтверждения в «Избранном»" + (" (продолжит прерванную)" if carry else ""))
    return {"ok": True, "state": public()}


def progress() -> dict:
    """Сделанное прерванной очисткой: лежит наверху или (пока ждём подтверждения) в carry."""
    got = STATE.get("carry") or {k: STATE[k] for k in ("done", "extra_done", "counts") if k in STATE}
    return got if (got.get("done") or got.get("extra_done")) else {}


def _restore_progress() -> None:
    """Запрос не подтвердили — сделанное раньше возвращается наверх, чтобы следующий запуск его учёл."""
    STATE.update(STATE.pop("carry", None) or {})


def expire() -> None:
    if STATE.get("status") == "waiting" and time.time() > STATE.get("expires", 0):
        _restore_progress()
        STATE.update(status="expired")
        note("подтверждения не было — запрос истёк")


async def on_saved(c, msg, stop) -> None:
    """Сообщение в «Избранном» (их пишет только сам владелец аккаунта): подтверждение или СТОП."""
    text = re.sub(r"\s+", " ", (msg.raw_text or "")).strip().upper()
    if STATE.get("status") == "running" and text in ("СТОП", "STOP", "ОТМЕНА"):
        cancel()
        return
    if STATE.get("status") != "waiting":
        return
    expire()
    if STATE.get("status") != "waiting" or msg.reply_to_msg_id != STATE.get("prompt_id"):
        return
    if text != f"УДАЛИТЬ {STATE.get('code')}":
        await _report(c, "Не то. Ответьте на запрос ровно так: УДАЛИТЬ и код из него.")
        return
    carry = STATE.pop("carry", {}) or {}
    _cancel.clear()   # новое подтверждение: прежний «СТОП» уже отработал
    STATE.update(status="running", started=int(time.time()), done=carry.get("done", []),
                 extra_done=carry.get("extra_done", []), counts=carry.get("counts", {}))
    note("подтверждено в «Избранном»")
    _start_job(c, stop)
    await _report(c, "Начинаю очистку. Ход виден в админке. Остановить — напишите здесь СТОП."
                  + ("" if READY else " Бот ещё подключается к чатам — начну, как только закончит."))


def cancel() -> dict:
    st = STATE.get("status")
    if st == "waiting":
        _restore_progress()
        STATE.update(status="cancelled")
        note("запрос отменён")
        return {"ok": True, "state": public()}
    if st == "running":
        _cancel.set()
        if _job is None or _job.done():   # работа ещё не началась (бот запускается) — останавливаем сразу
            STATE.update(status="cancelled", current="", finished=int(time.time()))
            note("остановлено до начала работы")
        else:
            note("останавливаю…")
        return {"ok": True, "state": public()}
    return {"ok": False, "error": "Очистка не идёт"}


def resume(c, stop) -> None:
    """Бот закончил запуск чатов: прерванная перезапуском работа продолжается (если её не остановили)."""
    global READY
    READY = True
    expire()
    if STATE.get("status") == "running" and not _cancel.is_set():
        _start_job(c, stop)
