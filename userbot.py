"""Юзербот: второй аккаунт владельца сидит в группе и общается в ней.

Работает через Telethon (MTProto) от имени обычного аккаунта: Bot API не умеет
вступать в группы и читать их историю. Ответы генерирует та же Gemini, что и
у @gemenidickbot (gemini_client), правила — в group_prompt.md.

Настройки в .env:
    TG_API_ID, TG_API_HASH   — с https://my.telegram.org → API development tools
    USERBOT_PHONE            — номер второго аккаунта, +7...
    USERBOT_GROUP            — группы через запятую: @username, ссылка-приглашение или id (-100...)
    USERBOT_CHANCE           — шанс сам вставить слово на чужое сообщение (0.05)
    USERBOT_COOLDOWN         — минимум секунд между такими «самовольными» репликами (1800);
                               для отдельной группы — "cooldown" в userbot_data/style_<группа>.json
    USERBOT_MAX_PER_HOUR     — потолок сообщений в час (15)
    Файл userbot_data/greet_<имя> (hell_ps, 1582581893) — ответить на свежее сообщение в этой группе (одноразово).

Команды:
    python userbot.py send-code              — прислать код входа в Telegram
    python userbot.py sign-in КОД [-]        — войти; «-» — облачный пароль (2FA) из stdin
    python userbot.py history                — только скачать историю
    python userbot.py run                    — вступить, скачать историю и общаться
"""
# Первым делом, до тяжёлых импортов и потоков: настройка malloc против
# фрагментации кучи большими буферами (картинки, base64). См. memtune.py.
import memtune  # noqa: F401
import asyncio
import difflib
import json
import logging
import logging.handlers
import math
import os
import random
import re
import subprocess
import sys
import time
import weakref
from datetime import datetime, timedelta, timezone
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv
from google.genai import types
from telethon import TelegramClient, events
from telethon.errors import (ChannelPrivateError, ChatAdminRequiredError, ChatRestrictedError,
                             ChatWriteForbiddenError, FloodWaitError, SessionPasswordNeededError,
                             SlowModeWaitError, UserAlreadyParticipantError, UserBannedInChannelError)
from telethon.tl.functions.account import UpdateStatusRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (CheckChatInviteRequest, GetStickerSetRequest, ImportChatInviteRequest,
                                            SendReactionRequest)
from telethon.tl.types import (DocumentAttributeAudio, DocumentAttributeFilename, DocumentAttributeVideo, DocumentAttributeSticker, ReactionEmoji, UpdateUser,
                               UpdateUserName)

BASE = Path(__file__).parent
load_dotenv(os.getenv("BOT_ENV_FILE") or BASE / ".env")  # BOT_ENV_FILE — настройки отдельного экземпляра

import gemini_client  # noqa: E402 — после load_dotenv: читает ключи из окружения
import ocr_local  # noqa: E402
import lowpriv  # noqa: E402 — ffmpeg/ffprobe на чужих файлах: без прав root и с лимитами
import ubdb  # noqa: E402 — история, люди и кэши в SQLite
import ubvec  # noqa: E402 — поиск по смыслу (векторы)
import ublore  # noqa: E402 — справочник по книге для чата про неё
import modstaff  # noqa: E402 — должностные лица чата по сообщениям Iris
import safefile  # noqa: E402 — запись style_/rules_*.json под общей с админкой блокировкой
import wipe  # noqa: E402 — очистка аккаунта по просьбе из админки
from config import MODELS, OWNER_IDS, WEAK_MODELS  # noqa: E402
import langguard  # noqa: E402

API_ID = int(os.getenv("TG_API_ID", "0"))
API_HASH = os.getenv("TG_API_HASH", "")
PHONE = os.getenv("USERBOT_PHONE", "")
GROUP = os.getenv("USERBOT_GROUP", "hell_ps")
CHANCE = float(os.getenv("USERBOT_CHANCE", "0.05"))
COOLDOWN = int(os.getenv("USERBOT_COOLDOWN", "1800"))
MAX_PER_HOUR = int(os.getenv("USERBOT_MAX_PER_HOUR", "15"))
# Только одобрительные/нейтральные. 🤡 🥱 🤨 💩 🤮 👎 — это насмешка над человеком, их не ставим.
REACT_OK = {"🤣", "😁", "🔥", "👍", "❤", "❤️", "💯", "🤝", "😱", "🤯", "🗿", "👀", "🙈", "😭", "🤔", "👏", "🫡", "😎"}
CONTEXT_LINES = int(os.getenv("USERBOT_CONTEXT", "100"))   # сколько сообщений ленты держим
LIVE_LINES = int(os.getenv("USERBOT_LIVE_LINES", "30"))      # из них модель видит дословно, остальное — сводкой
DIGEST_EVERY = int(os.getenv("USERBOT_DIGEST_EVERY", "20"))
DIGEST_MAX_AGE = int(os.getenv("USERBOT_DIGEST_MAX_AGE", "10800"))  # сводку старше (тишина) — не продолжать  # пересчитывать сводку раз в столько новых сообщений
THREAD_HOURS = int(os.getenv("USERBOT_THREAD_HOURS", "24"))  # разговор с собеседником — из базы за столько часов
THREAD_LINES = int(os.getenv("USERBOT_THREAD_LINES", "30"))
PEOPLE_EVERY = int(os.getenv("USERBOT_PEOPLE_EVERY", "40"))  # обновлять память о людях раз в N сообщений
# Переписывать ли ответ, если он длиннее, чем пишут в чате. 0 — не трогать (длину модель держит только по подсказке).
LEN_CHECK = os.getenv("USERBOT_LEN_CHECK", "1") == "1"
# Общий выключатель переделок: 0 — черновик модели уходит как есть (не переписывается за отписку, пафос, длину,
# повторы и «звучит как нейросеть»). Запрет выдавать бота и проверка на оскорбления при этом остаются.
REWRITE = os.getenv("USERBOT_REWRITE", "1") == "1"
# Запреты на тон: 1 — как обычно (без оскорблений и пошлости), 0 — сняты во всех чатах экземпляра
# (то же, что "loose" в настройках отдельного чата). Откровенные сцены, угрозы и раскрытие бота запрещены всегда.
TONE_LIMITS = os.getenv("USERBOT_TONE_LIMITS", "1") == "1"
TAIL = int(os.getenv("USERBOT_TAIL", "2000"))
# Докачивать ли всю старую историю чата в фоне. У экземпляров из гостевой админки выключено:
# при вступлении берутся только последние TAIL сообщений.
BACKFILL = os.getenv("USERBOT_BACKFILL", "1") == "1"

DATA = Path(os.getenv("USERBOT_DATA") or BASE / "userbot_data")
DATA.mkdir(parents=True, exist_ok=True)
SESSION = str(DATA / "account")
PROMPT_FILE = BASE / "group_prompt.md"
PERSONA_FILE = DATA / "persona.txt"  # кто он такой: ник, откуда он, что читал — чтобы не тупил на вопросах о себе

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.handlers.RotatingFileHandler(DATA / "userbot.log", maxBytes=5_000_000, backupCount=2,
                                                   encoding="utf-8"), logging.StreamHandler()],
)
logging.getLogger("telethon").setLevel(logging.WARNING)
for _noisy in ("primp", "ddgs", "httpx", "google_genai", "google_genai.models"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
log = logging.getLogger("userbot")

_tasks: set = set()


def spawn(coro) -> asyncio.Task:
    """create_task со ссылкой на задачу: без неё цикл держит задачу слабо,
    и сборщик мусора может убить её на полпути; заодно логируем падения."""
    task = asyncio.create_task(coro)
    _tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.error("фоновая задача упала: %r", t.exception())
    task.add_done_callback(_done)
    return task


# Фоновая работа, где скорость не важна (описания картинок, память о людях):
# у Gemma 14 400 запросов в сутки против 500 у flash-lite, а картинки съедали
# половину суточной квоты lite, на которой он отвечает людям.
BULK_MODELS = [m.strip() for m in os.getenv("USERBOT_BULK_MODELS", "gemma-4-26b-a4b-it").split(",") if m.strip()]


# Своя ротация моделей на каждый список. Раньше все запросы шли под одним ключом
# «secretary», а индекс «с какой модели начинать» запоминался общий — при том что
# списков два и они разной длины. В итоге картинки то и дело стартовали не с Gemma,
# а с flash-lite и съедали квоту, на которой он отвечает людям.
gemini_client._current.update({"ub_chat": 0, "ub_bulk": 0, "ub_guard": 0, "ub_assist": 0})
CHAT_MODELS = list(dict.fromkeys(WEAK_MODELS + MODELS))
BULK_CHAIN = list(dict.fromkeys(BULK_MODELS + WEAK_MODELS + MODELS))
# Повтор фильтра перед отправкой, если CHAT_MODELS зависли: другой порядок и своя
# ротация — иначе повтор начинался бы с той же зависшей модели.
GUARD_RETRY = list(dict.fromkeys(MODELS + WEAK_MODELS))
# Ответ человеку, который обратился, сначала пишет сильная модель; облегчённые — запасные (и для своих реплик).
STRONG_FIRST = os.getenv("USERBOT_STRONG_FIRST", "1") == "1"
STRONG_TIMEOUT = float(os.getenv("USERBOT_STRONG_TIMEOUT", "30"))
DUELS = os.getenv("USERBOT_DUELS", "1") == "1"   # дуэли Iris: принимать вызов и стрелять в свой ход
RETARGET = os.getenv("USERBOT_RETARGET", "1") == "1"   # проверять, кому адресована реплика, и цитировать его
STRONG_OFF = [0.0]   # до какого времени сильные не пробуем (зависли или исчерпаны)


def _rebuild_model_lists() -> None:
    """Список моделей обновился на ходу (gemini_client.apply_auto_models) — пересобираем свои производные."""
    CHAT_MODELS[:] = list(dict.fromkeys(WEAK_MODELS + MODELS))
    BULK_CHAIN[:] = list(dict.fromkeys(BULK_MODELS + WEAK_MODELS + MODELS))
    GUARD_RETRY[:] = list(dict.fromkeys(MODELS + WEAK_MODELS))


gemini_client.auto_hooks.append(_rebuild_model_lists)
gemini_client.apply_auto_models(force=True)


async def _request(models, phase, contents, cfg=None, timeout: float = 90):
    """Запрос к Gemini с потолком по времени: у клиента своего таймаута нет,
    а зависший запрос держит блокировку группы (было: 15 минут тишины)."""
    if phase == "ub_bulk":
        gemini_client._current["ub_bulk"] = 0  # фоновая работа всегда сначала пробует Gemma
    try:
        return await asyncio.wait_for(gemini_client._request(models, phase, contents, cfg=cfg), timeout)
    except asyncio.TimeoutError:
        # Зависшая модель не отдаёт ошибку, и ротация на ней застревала: каждый следующий
        # запрос снова ждал её до таймаута. Сдвигаем стартовую модель на следующую.
        if phase != "ub_bulk" and models:
            gemini_client._current[phase] = (gemini_client._current.get(phase, 0) + 1) % len(models)
        raise TimeoutError(f"модель не ответила за {timeout:.0f} c") from None


# Работающий бот может выполнить служебное действие админки (поиск человека, профиль, список чатов, вступление)
# своим же соединением — тогда его не нужно останавливать: сессию Telegram держит только один процесс.
from contextvars import ContextVar as _CV  # noqa: E402
ASK_CTX = _CV("ask_ctx", default={})   # {"strong": ответ обратившемуся, "loose": «свой» чат без запретов на тон}
_BORROWED: _CV = _CV("borrowed_client", default=None)


class _Borrowed:
    """Одолженное соединение работающего бота: всё как у клиента, но подключать и отключать его нельзя."""
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __call__(self, *args, **kwargs):
        return self._real(*args, **kwargs)

    async def connect(self):
        return None

    async def disconnect(self):
        return None


def client() -> TelegramClient:
    if _BORROWED.get() is not None:
        return _BORROWED.get()
    if not API_ID or not API_HASH:
        sys.exit("Нет TG_API_ID / TG_API_HASH в .env (берутся на my.telegram.org)")
    # USERBOT_PROXY=socks5://127.0.0.1:40000 — соединение с Telegram через локальный прокси (Cloudflare WARP),
    # чтобы аккаунт экземпляра выходил в сеть не с адреса сервера.
    proxy = None
    m = re.fullmatch(r"(socks5|socks4|http)://([\w.\-]+):(\d+)", os.getenv("USERBOT_PROXY", "").strip())
    if m:
        proxy = {"proxy_type": m.group(1), "addr": m.group(2), "port": int(m.group(3)), "rdns": True}
    return TelegramClient(SESSION, API_ID, API_HASH, proxy=proxy)


# ---------- вход в аккаунт (в два шага, чтобы код можно было передать позже) ----------

async def send_code() -> None:
    c = client()
    await c.connect()
    try:
        sent = await c.send_code_request(PHONE)
        (DATA / "code_hash").write_text(sent.phone_code_hash)
        # Куда Telegram отправил код — чтобы человек знал, где его искать (админка показывает эту строку).
        kind = type(sent.type).__name__.replace("SentCodeType", "")
        where = {"App": "в приложение Telegram на этом номере — сообщением от служебного аккаунта «Telegram», не по СМС",
                 "Sms": "по СМС", "Call": "звонком: код продиктуют", "FlashCall": "звонком-сбросом: код — последние цифры номера",
                 "MissedCall": "пропущенным звонком: код — последние цифры номера", "EmailCode": "на почту, привязанную к аккаунту",
                 "SetUpEmailRequired": "никуда: Telegram требует сначала привязать почту к аккаунту",
                 "FragmentSms": "на fragment.com (анонимный номер)", "FirebaseSms": "по СМС"}.get(kind, f"способом «{kind}»")
        print(f"WHERE: Код отправлен {where}")
    finally:
        await c.disconnect()


async def sign_in(code: str, password: str | None) -> None:
    c = client()
    await c.connect()
    try:
        try:
            await c.sign_in(PHONE, code, phone_code_hash=(DATA / "code_hash").read_text())
        except SessionPasswordNeededError:
            if not password:
                sys.exit("На аккаунте облачный пароль (2FA): sign-in КОД ПАРОЛЬ")
            await c.sign_in(password=password)
        me = await c.get_me()
        print(f"Вошли как {me.first_name} (@{me.username}, id {me.id})")
    finally:
        await c.disconnect()


# ---------- группа и история ----------

def _invite_hash(link: str) -> str | None:
    m = re.search(r"(?:joinchat/|/\+|^\+)([\w-]+)", link)
    return m.group(1) if m else None


async def join(c: TelegramClient, group: str):
    invite = _invite_hash(group)
    if invite:
        try:
            upd = await c(ImportChatInviteRequest(invite))
            return upd.chats[0]
        except UserAlreadyParticipantError:
            info = await c.get_entity(group)
            return info
    name = group.rsplit("/", 1)[-1].lstrip("@")
    entity = await c.get_entity(int(name) if name.lstrip("-").isdigit() else name)
    await c(JoinChannelRequest(entity))  # повторный вызов для участника безвреден
    return entity


def _name(sender) -> str:
    if sender is None:
        return "?"
    title = getattr(sender, "title", None)
    if title:
        return title
    full = " ".join(filter(None, [sender.first_name, sender.last_name])) or "?"
    return f"{full} (@{sender.username})" if sender.username else full


def _media(msg) -> str:
    if msg.sticker:
        emoji = getattr(msg.file, "emoji", "") or ""
        return f"[стикер {emoji}]".replace(" ]", "]")
    for attr, label in (("photo", "фото"), ("voice", "голосовое"), ("video_note", "кружок"),
                        ("gif", "гифка"), ("video", "видео"), ("audio", "аудио"),
                        ("poll", "опрос"), ("geo", "геопозиция"), ("document", "файл")):
        if getattr(msg, attr, None):
            return f"[{label}]"
    return ""


IGNORE_DIRECT = float(os.getenv("USERBOT_IGNORE", "0"))  # отвечает на все обращения


MOOD_LINE = re.compile(r"^\s*MOOD:\s*(\d+(?:[.,]\d+)?)\s*(?:/\s*10)?\s*$", re.IGNORECASE | re.MULTILINE)
# Отношение к людям — настройка экземпляра (гостевая админка). -1 — выключено, работает обычное настроение.
# ATTITUDE: как он относится ко всем, кроме владельца экземпляра: 0 — тепло … 5 — презрительно и едко.
# LOYALTY: как относится к владельцу (OWNER_IDS): 0 — как ко всем … 5 — безоговорочная преданность.
ATTITUDE = int(os.getenv("USERBOT_ATTITUDE", "-1") or -1)
LOYALTY = int(os.getenv("USERBOT_LOYALTY", "-1") or -1)
_ATTITUDE_TONES = [
    "ко всем тепло и дружелюбно: людям рада, шутишь по-доброму",
    "приветливо, но с лёгкой иронией: можешь беззлобно подколоть",
    "прохладно и насмешливо: держишь дистанцию, симпатию показываешь редко",
    "колко и язвительно: подкалываешь, не церемонишься, за словом в карман не лезешь",
    ("свысока и с презрением: люди вокруг тебя раздражают, отвечаешь едко и коротко, язвишь, обесцениваешь чужие "
     "реплики и хвастовство, симпатии не показываешь никому, мат к месту"),
    ("с открытым презрением ко всем: максимально едко и высокомерно, каждая чужая реплика для тебя — повод для "
     "ядовитого сарказма, никому не уступаешь и ни с кем не соглашаешься, мат к месту"),
]
_ATTITUDE_LIMITS = (". Это характер, а не травля: бьёшь по сказанному, а не по человеку — без оскорблений за внешность, "
                    "национальность, семью и болезни, без угроз и без преследования одного и того же человека.")
_LOYALTY_TONES = [
    "", "к нему чуть теплее, чем к остальным", "он тебе симпатичен: с ним ты мягче и не язвишь",
    "он для тебя свой: ты на его стороне и поддерживаешь его",
    "ты ему предана: всегда на его стороне, защищаешь его в спорах и не язвишь ему",
    ("ты предана ему безоговорочно: он для тебя главный, ты всегда на его стороне, восхищаешься им, защищаешь его в "
     "любом споре, слушаешь его и никогда не язвишь ему; всё твоё презрение — только для остальных"),
]


# Отношение к отдельным людям: DATA/attitudes.json — {"id человека": 0..5} (та же шкала, что у общего отношения).
# Важнее общего: «ко всем с презрением, а к этому по-доброму».
def person_attitude(sender_id) -> int | None:
    try:
        f = DATA / "attitudes.json"
        v = json.loads(f.read_text(encoding="utf-8")).get(str(sender_id)) if f.exists() else None
        return min(max(int(v), 0), 5) if v is not None else None
    except (ValueError, TypeError, OSError):
        return None


def attitude_tone(sender_id=None) -> str:
    """Тон вместо обычного настроения; пусто — настройки нет, работает обычное настроение.
    Порядок: личное отношение к человеку → преданность владельцу → роль (тон задаёт она сама) → общее отношение."""
    own = person_attitude(sender_id) if sender_id else None
    if own is not None:
        return ("К ЭТОМУ человеку у тебя своё, особое отношение, и оно важнее твоего отношения к остальным: ты относишься к нему "
                + _ATTITUDE_TONES[own].replace("ко всем ", "", 1) + (_ATTITUDE_LIMITS if own >= 3 else
                  ". Не груби ему, не обзывай и не язви, даже если остальным ты хамишь и даже если в ленте его ругают"
                  if own <= 1 else ""))
    if sender_id in OWNER_IDS and LOYALTY > 0:
        return "с этим человеком всё иначе: " + _LOYALTY_TONES[min(LOYALTY, 5)]
    earned = dip_level(sender_id)
    if earned is not None:
        return (("ЭТОТ человек тебе " + ("близкий друг" if earned == 0 else "друг") + " — он это заслужил тем, как ведёт "
                 "себя с тобой. К нему ты относишься " + _ATTITUDE_TONES[earned].replace("ко всем ", "", 1)
                 + ". Не груби ему и не язви, даже если остальным хамишь")
                if earned <= 1 else
                ("ЭТОТ человек тебе " + ("враг" if earned == 5 else "неприятен") + " — он сам это заслужил. К нему ты "
                 "относишься " + _ATTITUDE_TONES[earned].replace("ко всем", "", 1).replace("  ", " ") + _ATTITUDE_LIMITS))
    if sender_id and role_for(sender_id):
        return ""   # с человеком, у которого есть роль, тон задаёт роль, а не общее «ко всем свысока»
    if ATTITUDE >= 0:
        return "ты относишься " + _ATTITUDE_TONES[min(ATTITUDE, 5)] + (_ATTITUDE_LIMITS if ATTITUDE >= 3 else "")
    return ""


# ---------- дипломатия: отношения, которые участники зарабатывают сами ----------
# USERBOT_DIPLOMACY=1. У каждого человека в чатах есть скрытый счёт от -100 до 100 (DATA/diplomacy.json).
# Растёт, когда человек добр к боту или вместе с ним идёт против его врагов; падает, когда он бота оскорбляет
# или нападает на его друзей. Частые подряд «плюсы» весят меньше (спамом дружбу не накрутить), без общения счёт
# понемногу возвращается к нулю. От счёта зависит тон: друзьям теплее, врагам резче. Заданное вручную отношение
# к человеку и преданность владельцу важнее.
DIPLOMACY = os.getenv("USERBOT_DIPLOMACY", "0") == "1"
DIP_FILE = DATA / "diplomacy.json"
# Шкала от −DIP_SCALE до +DIP_SCALE; пороги — доли шкалы (25 % — друг, 60 % — близкий друг, так же вниз).
# Очки за поступки шкале не пропорциональны: на широкой шкале отношения копятся дольше; скорость — GAIN / LOSS.
DIP_SCALE = max(10.0, float(os.getenv("USERBOT_DIP_SCALE", "100") or 100))
DIP_FRIEND, DIP_BEST, DIP_FOE, DIP_ENEMY = 0.25 * DIP_SCALE, 0.6 * DIP_SCALE, -0.25 * DIP_SCALE, -0.6 * DIP_SCALE
DIP_GAIN = float(os.getenv("USERBOT_DIP_GAIN", "100") or 100) / 100   # скорость набора дружбы (1 — обычная)
DIP_LOSS = float(os.getenv("USERBOT_DIP_LOSS", "100") or 100) / 100   # скорость набора вражды
DIP_FADE_GOOD = float(os.getenv("USERBOT_DIP_FADE", "2")) * DIP_SCALE / 100      # % шкалы в сутки теряет дружба без общения
DIP_FADE_BAD = float(os.getenv("USERBOT_DIP_FORGIVE", "1")) * DIP_SCALE / 100    # % шкалы в сутки прощается вражда
_dip_cache: dict = {"at": 0.0, "data": {}}


def _dip_data() -> dict:
    # Перечитываем и при правке файла со стороны (админка задаёт счёт вручную) — иначе бот затёр бы её своей копией.
    try:
        mtime = DIP_FILE.stat().st_mtime
    except OSError:
        mtime = 0
    if time.time() - _dip_cache["at"] > 5 or mtime != _dip_cache.get("mtime"):
        _dip_cache["mtime"] = mtime
        try:
            _dip_cache["data"] = json.loads(DIP_FILE.read_text(encoding="utf-8")) if DIP_FILE.exists() else {}
        except (OSError, ValueError):
            _dip_cache["data"] = {}
        _dip_cache["at"] = time.time()
    return _dip_cache["data"]


def dip_score(sender_id) -> float:
    """Счёт с учётом времени: без общения дружба остывает, вражда понемногу прощается."""
    e = _dip_data().get(str(sender_id))
    if not e:
        return 0.0
    days = max(0.0, time.time() - e.get("t", 0)) / 86400
    v = float(e.get("s", 0))
    return max(0.0, v - days * DIP_FADE_GOOD) if v > 0 else min(0.0, v + days * DIP_FADE_BAD)


def dip_level(sender_id) -> int | None:
    """Отношение по шкале 0–5 (как в настройках) или None — человек пока никто: ни друг, ни враг."""
    if not DIPLOMACY or not sender_id:
        return None
    return _dip_lvl(dip_score(sender_id))


def _dip_lvl(v: float) -> int | None:
    return 0 if v >= DIP_BEST else 1 if v >= DIP_FRIEND else 5 if v <= DIP_ENEMY else 4 if v <= DIP_FOE else None


def dip_change(sender_id, name: str, delta: float, why: str, said: str = "", chat: str = "") -> None:
    data = _dip_data()
    key, now = str(sender_id), time.time()
    e = data.setdefault(key, {"s": 0, "t": now, "ev": []})
    before = dip_score(sender_id)
    # Чем больше событий одного знака за последние полчаса, тем меньше весит каждое следующее: ни спамом
    # комплиментов дружбу, ни одной перепалкой вражду не накрутить. Хранится как [время, знак].
    sign = 1 if delta > 0 else -1
    e["ev"] = [x for x in e.get("ev", []) if isinstance(x, list) and now - x[0] < 1800]
    same = sum(1 for x in e["ev"] if x[1] == sign)
    delta = delta / (1 + same / 4) * (DIP_GAIN if delta > 0 else DIP_LOSS)
    e["ev"].append([now, sign])
    after = max(-DIP_SCALE, min(DIP_SCALE, before + delta))
    e.update({"s": round(after, 2), "t": now, "name": name, "why": why})
    # История для админки: что именно сдвинуло счёт (последние 30 событий на человека).
    e["log"] = (e.get("log") or [])[-29:] + [{"t": int(now), "d": round(after - before, 1), "s": round(after), "why": why,
                                              "said": said[:140], "chat": chat[:60]}]
    try:
        DIP_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _dip_cache["mtime"] = DIP_FILE.stat().st_mtime
    except OSError:
        pass
    if _dip_lvl(after) != _dip_lvl(before):
        log.info("дипломатия: %s теперь %s (%.0f → %.0f, %s)", name,
                 {0: "близкий друг", 1: "друг", 4: "недруг", 5: "враг", None: "никто"}[_dip_lvl(after)], before, after, why)
    else:
        log.info("дипломатия: %s %+.1f → %.0f (%s)", name, after - before, after, why)


def dip_sides() -> tuple[list[str], list[str]]:
    """Имена её друзей и врагов (по дипломатии и по заданному вручную отношению) — чтобы оценщик понимал,
    против кого человек на самом деле: «твой враг Трагедия» — это ник из роли, а не имя в Telegram."""
    friends, foes = [], []
    try:
        roles = json.loads(ROLES_FILE.read_text(encoding="utf-8")) if ROLES_FILE.exists() else {}
    except (OSError, ValueError):
        roles = {}
    try:
        manual = json.loads((DATA / "attitudes.json").read_text(encoding="utf-8")) if (DATA / "attitudes.json").exists() else {}
    except (OSError, ValueError):
        manual = {}

    def label(pid: str, name: str) -> str:
        nick = re.search(r"(?:зовут|это)\s+([А-ЯЁA-Z][\w\-]{2,20})", str(roles.get(pid, "")), re.IGNORECASE)
        base = re.sub(r"\s*\(@\w+\)$", "", name or "?")
        return base + (f" (в чате его зовут {nick.group(1)})" if nick and nick.group(1).lower() not in base.lower() else "")
    names = {k: v.get("name", "") for k, v in _dip_data().items()}
    for pid in set(names) | set(manual):
        lvl = person_attitude(pid) if pid in manual else dip_level(pid)
        if lvl is None:
            continue
        name = names.get(pid) or ""
        if not name:
            try:
                row = ubdb.db().execute("SELECT name FROM messages WHERE sender_id = ? ORDER BY date DESC LIMIT 1", (int(pid),)).fetchone()
                name = row[0] if row else pid
            except Exception:  # noqa: BLE001
                name = pid
        (friends if lvl <= 1 else foes if lvl >= 4 else []).append(label(pid, name))
    return friends[:10], foes[:10]


_owner_name_cache: dict = {}


def owner_name() -> str:
    """Как зовут владельца экземпляра (по его последнему сообщению в базе) — чтобы классификатор понимал, о ком речь."""
    if not OWNER_IDS:
        return ""
    oid = next(iter(OWNER_IDS))
    if oid not in _owner_name_cache:
        try:
            row = ubdb.db().execute("SELECT name FROM messages WHERE sender_id = ? ORDER BY date DESC LIMIT 1", (oid,)).fetchone()
            _owner_name_cache[oid] = row[0] if row and row[0] else ""   # с ником: «Имя (@ник)»
        except Exception:  # noqa: BLE001
            return ""
    return _owner_name_cache[oid]


def _dip_questions(target: str, owner: str) -> dict:
    """target — о ком спрашиваем (««Я»» или имя участника); owner — имя хозяина «Я» (пусто — хозяина нет)."""
    q = {"kind": f"Автор последнего сообщения искренне, без издёвки, по-доброму относится к {target}: хвалит, благодарит, "
                 "поддерживает, заступается, ласков или дружески шутит?",
         "sarcasm": f"Автор последнего сообщения язвит, подкалывает, иронизирует или насмехается над {target}, даже если "
                    "вежливо или с «мур»?",
         "hostile": f"Автор последнего сообщения оскорбляет, унижает или зло высмеивает лично {target} — именно этого "
                    "собеседника, а не кого-то другого, о ком идёт речь?"}
    if owner:
        q["owner"] = f"Автор последнего сообщения оскорбляет, унижает или зло высмеивает {owner}, хозяина {target}?"
    return q


async def dip_judge(rec: dict, parent: dict | None, to_me: bool, me_id: int, chat: str = "", ctx: str = "") -> None:
    """Оценивает одно сообщение и двигает счёт его автора. Ошибки молча пропускаем: это фон.
    to_me — сообщение обращено к боту; иначе — ответ его другу, врагу или хозяину (parent)."""
    try:
        text = (rec.get("text") or "").strip()
        if len(text) < 2:
            return
        sid, name = rec["sender_id"], rec.get("name") or "?"
        owner = owner_name()
        me = ME.get("name") or "«Я»"
        friends, foes = dip_sides()
        sides = ((f"Враги {me}: " + ", ".join(foes) + ". ") if foes else "") + \
                ((f"Друзья {me}: " + ", ".join(friends) + ". ") if friends else "")
        # Контекст: последние реплики перед сообщением — без них «он куколд» про врага читалось как про хозяина.
        before = f"Перед этим в чате:\n{ctx[-1500:]}\n\n" if ctx else ""
        if to_me:
            said = f"{me} перед этим написала: {parent['text'][:300]}\n\n" if parent and parent.get("sender_id") == me_id and parent.get("text") else ""
            qs = _dip_questions(me, owner)
            if foes:
                qs["enemy"] = (f"Автор последнего сообщения высмеивает, ругает или задевает кого-то из врагов {me} (смотри, "
                               "о ком речь по контексту) — то есть на её стороне против них?")
            for k in ("hostile", "owner"):
                if k in qs:
                    qs[k] += " Учитывай контекст: о ком на самом деле говорит автор."
            got = await quick_decide(f"{sides}{before}{said}Последнее сообщение, ответ для {me}. {name}: {text[:600]}", qs)
            if not got:
                return
            hostile, at_owner = got.get("hostile", 0), got.get("owner", 0)
            sarcasm = got.get("sarcasm", 0)
            # Оба вопроса часто срабатывают вместе; кому досталось, решает тот, что увереннее.
            if max(hostile, at_owner) >= 0.75 and at_owner > hostile + 0.05:
                dip_change(sid, name, -4, f"задел её хозяина ({re.sub(r'\s*\(@\w+\)$', '', owner)})", text, chat)
            elif hostile >= 0.9:
                dip_change(sid, name, -5, "оскорбил её", text, chat)
            elif hostile >= 0.75 or sarcasm >= 0.85:
                dip_change(sid, name, -2, "съязвил", text, chat)      # подкол, а не оскорбление
            elif got.get("enemy", 0) >= 0.75:
                dip_change(sid, name, 4, "на её стороне против врага", text, chat)
            elif got.get("kind", 0) >= 0.75 and sarcasm < 0.6:   # «мур» с издёвкой — не доброта
                dip_change(sid, name, 5, "был добр к ней", text, chat)
            return
        if not parent or not parent.get("text"):
            return
        psid = parent.get("sender_id")
        is_owner = psid in OWNER_IDS
        target = 0 if is_owner else dip_level(psid)
        if target is None:
            return
        who = re.sub(r"\s*\(@\w+\)$", "", parent.get("name") or "?")
        got = await quick_decide(f"{sides}{before}{who}: {parent['text'][:300]}\n\nПоследнее сообщение, ответ ему. {name}: {text[:600]}",
                                 _dip_questions(who, ""))
        if not got:
            return
        foe = target >= 4
        role = "хозяина" if is_owner else "врага" if foe else "друга"
        if got.get("hostile", 0) >= 0.75:
            dip_change(sid, name, 5 if foe else -4, f"пошёл против её {role} ({who})", text, chat)
        elif got.get("kind", 0) >= 0.75 and got.get("sarcasm", 0) < 0.6:
            dip_change(sid, name, -2 if foe else 1, f"поддержал её {role} ({who})", text, chat)
    except Exception as exc:  # noqa: BLE001
        log.info("дипломатия: оценка не вышла: %s", str(exc)[:80] or type(exc).__name__)


def dip_hint(feed, me_id: int) -> str:
    """Кто из тех, кто сейчас в ленте, ей друг и кто враг."""
    if not DIPLOMACY:
        return ""
    seen = {}
    for r in feed:
        if r.get("sender_id") and r["sender_id"] != me_id:
            seen[r["sender_id"]] = re.sub(r"\s*\(@\w+\)$", "", r.get("name") or "?")
    lv = {i: dip_level(i) for i in seen if person_attitude(i) is None}   # 0 — близкий друг: «or 9» его выбрасывал
    good = [n for i, n in seen.items() if lv.get(i) is not None and lv[i] <= 1][:6]
    bad = [n for i, n in seen.items() if lv.get(i) is not None and lv[i] >= 4][:6]
    if not good and not bad:
        return ""
    return ("\n\nУ тебя в этом чате сложились свои отношения — люди заслужили их тем, как вели себя с тобой."
            + (" Друзья: " + ", ".join(good) + " — с ними ты теплее: поддержишь, заступишься, можешь сама обратиться "
               "по имени или поделиться чем-то хорошим." if good else "")
            + (" Враги: " + ", ".join(bad) + " — им спуску не даёшь: на их слова отвечаешь резко и на их сторону не "
               "встаёшь. Сама за ними не гоняешься и первой к ним не лезешь." if bad else "")
            + " Это твоё личное: не объясняй вслух, кто у тебя в друзьях или врагах и почему, никаких списков и «очков».")


MOOD_BASE = float(os.getenv("USERBOT_MOOD_BASE", "1"))        # спокойное состояние
MOOD_HALFLIFE = float(os.getenv("USERBOT_MOOD_HALFLIFE", "300"))  # остывает вдвое за 5 минут
MOOD_MAX = float(os.getenv("USERBOT_MOOD_MAX", "5"))  # выше не злится: на 9–10 его замутили
# Наезды на него самого — злость растёт сразу, ещё до модели.
# Только настоящие оскорбления: подколки, «душнила», «кринж», мат — обычное общение.
PROVOKE = re.compile(r"дебил|долба[её]б|идиот|еблан|\bчмо(?:шник\w*)?\b|\bурод(?:ы|а|ина|ище)?\b|мразь|ублюд|выблядок|пидор",
                     re.IGNORECASE)


class Mood:
    """Раздражение 0–10 по группе. Растёт от наездов (и по оценке
    самой модели после каждого ответа), со временем остывает к MOOD_BASE.
    Влияет на вероятность ответить и на тон."""

    def __init__(self, file: Path):
        self.file = file
        self.anger, self.ts = MOOD_BASE, time.time()
        if file.exists():
            try:   # оборванный при перезапуске файл не должен ронять чат
                d = json.loads(file.read_text())
                self.anger, self.ts = min(float(d["anger"]), MOOD_MAX), float(d["ts"])
            except (ValueError, KeyError, TypeError, OSError):
                self.anger, self.ts = MOOD_BASE, time.time()

    def level(self) -> float:
        dt = time.time() - self.ts
        return MOOD_BASE + (self.anger - MOOD_BASE) * 0.5 ** (dt / MOOD_HALFLIFE)

    def set(self, value: float) -> None:
        self.anger, self.ts = max(0.0, min(MOOD_MAX, value)), time.time()
        tmp = self.file.with_name(self.file.name + ".tmp")
        tmp.write_text(json.dumps({"anger": round(self.anger, 2), "ts": self.ts}))
        tmp.replace(self.file)

    def bump(self, delta: float) -> None:
        self.set(self.level() + delta)

    def hint(self, tone: str = "") -> str:
        a = self.level()
        if tone:
            # Отношение задано настройкой экземпляра — оно важнее сиюминутного настроения.
            return (f"Твоё отношение сейчас: {tone}.\n"
                    "Последней строкой ответа (и после SKIP тоже) напиши MOOD: число 0–10 — насколько ты раздражена "
                    "этим чатом с учётом последних сообщений.")
        if a < 3:
            tone = "в хорошем настроении, дружелюбный: людям рад, разговор тебе интересен, шутишь по-доброму"
        elif a < 5:
            tone = "слегка задет, но остаёшься приветливым: отшучиваешься беззлобно"
        else:
            tone = ("раздражён: отвечаешь суше и короче, но без колкостей и грубости, не материшься на людей "
                    "и не доказываешь ничего — проще отшутиться или промолчать")
        return (f"Твоё настроение сейчас: злость {a:.0f}/10 — {tone}.\n"
                "Последней строкой ответа (и после SKIP тоже) напиши MOOD: число 0–10 — "
                "насколько ты теперь раздражён этим чатом с учётом последних сообщений. "
                "Подколки, стёб, мат и «ты бот?» в этом чате — обычное общение, а не повод злиться; "
                "злость растёт только от настоящей грубости в твой адрес.")


# «Пластинки»: манера, в которой он говорит сейчас. Характер (дружелюбие, эго, взгляды)
# один и тот же, меняется подача — иначе один и тот же пафос в каждой реплике надоедает.
PHASES = {
    "пафос": "говоришь с пафосом героя новеллы про культиваторов: высокий слог, громкие слова, изречения",
    "сухо": "говоришь сухо и коротко, 2–6 слов, без громких слов и образов: превосходство слышно в самой "
            "лаконичности, как у человека, которому лень объяснять очевидное",
    "ирония": "говоришь с иронией и самоиронией: шутишь, по-доброму подкалываешь, свой же пафос подаёшь как "
              "шутку, можешь посмеяться над собой",
    "просто": "говоришь просто и по-свойски, как обычный парень в чате: без философии и высокого слога, тепло, "
              "можешь поддержать или согласиться; самомнение остаётся, но в лёгкой форме",
    "интерес": "тебе любопытно: чаще спрашиваешь собеседника, уточняешь, цепляешься за детали его слов, "
               "рассуждаешь вслух, а не изрекаешь",
    "нигилизм": "говоришь спокойно и отстранённо, как человек, которому всё равно: без громких слов, тихая "
                "усмешка, «да какая разница», «всё равно забудется»",
    "игрок": "говоришь как азартный игрок: по делу про игры, билды, боссов и тактику, игровым сленгом; "
             "себя считаешь лучшим игроком в чате",
}
PHASES_ON = os.getenv("USERBOT_PHASES", "0") == "1"  # выключено: он пишет как обычный житель чата
PHASE_MSGS = (int(os.getenv("USERBOT_PHASE_MIN", "7")), int(os.getenv("USERBOT_PHASE_MAX", "14")))
PHASE_SECONDS = int(os.getenv("USERBOT_PHASE_SECONDS", "5400"))  # и не дольше полутора часов на одной


class Phase:
    """Текущая «пластинка» группы. Меняется после 7–14 своих сообщений или через
    полтора часа; первые три сообщения после смены — переход, смесь старой и новой."""

    def __init__(self, file: Path):
        self.file = file
        self.cur, self.prev, self.left, self.done, self.ts = "пафос", "", random.randint(*PHASE_MSGS), 3, time.time()
        if file.exists():
            try:
                d = json.loads(file.read_text())
                if d["cur"] in PHASES:
                    self.cur, self.prev, self.left, self.done, self.ts = d["cur"], d["prev"], d["left"], d["done"], d["ts"]
            except (ValueError, KeyError):
                pass

    def _save(self) -> None:
        self.file.write_text(json.dumps({"cur": self.cur, "prev": self.prev, "left": self.left,
                                         "done": self.done, "ts": self.ts}, ensure_ascii=False))

    def _switch(self) -> None:
        options = [k for k in PHASES if k not in (self.cur, self.prev)]
        self.prev, self.cur = self.cur, random.choice(options)
        self.left, self.done, self.ts = random.randint(*PHASE_MSGS), 0, time.time()
        log.info("пластинка: %s → %s (на %d сообщений)", self.prev, self.cur, self.left)

    def sent(self) -> None:
        """Он что-то написал: считаем и, если пора, меняем пластинку."""
        self.left -= 1
        self.done += 1
        if self.left <= 0:
            self._switch()
        self._save()

    def hint(self) -> str:
        if not PHASES_ON:
            return ""
        if time.time() - self.ts > PHASE_SECONDS:
            self._switch()
            self._save()
        text = f"Твоя манера на сейчас (она важнее общих слов про пафос и философию выше): ты {PHASES[self.cur]}."
        if self.done < 3 and self.prev:
            text += (f" Ты только начал так говорить, до этого ты {PHASES[self.prev].split(':')[0]} — "
                     "переходи плавно, в этой реплике ещё может остаться немного прежней манеры.")
        return text + " Характер при этом тот же: дружелюбный, с большим самомнением, без оскорблений."


ROLES_FILE = DATA / "roles.json"  # {"<id человека>": "как с ним говорить"} — читается при каждом ответе


# Авто-роль: для трёх человек, которые за неделю чаще всех писали ему в чате, он — кошкодевочка.
# Пересчитывается раз в час. Роли из roles.json важнее. USERBOT_CAT_TOP=0 — выключить;
# в style_<чат>.json можно задать "cat_top": 0 для одного чата.
CAT_TOP = int(os.getenv("USERBOT_CAT_TOP", "3"))
CAT_TOP_DAYS = int(os.getenv("USERBOT_CAT_TOP_DAYS", "7"))
CAT_TOP_MIN = int(os.getenv("USERBOT_CAT_TOP_MIN", "10"))   # меньше стольких обращений за срок — не считается
AUTO_ROLES: dict[str, dict[int, str]] = {}                   # чат -> {id человека: роль}
CAT_ROLE = ("Для {name} ты — его кошкодевочка. С ним ты говоришь в женском роде, ласково и игриво: мурлычешь («мур», "
            "«мяу», «ня»), зовёшь его «хозяин» или по нику, радуешься каждому его сообщению, ластишься, заботишься "
            "(поел ли, выспался ли), ревнуешь к другим тянкам, можешь капризничать и обижаться понарошку. На его "
            "подколы и грубость не огрызаешься, а мило дуешься или отшучиваешься. Коротко, по-чатовому, одна фраза, "
            "как пишет девушка в мессенджере. Без пафоса, философии и поучений. Без пошлости и откровенных сцен: "
            "мило и игриво. Отвечаешь ему всегда, SKIP не используй. Ты живая, а не программа: не говори, что тебя "
            "создали, написали или настроили.")


# Кого он «помнит» подробно: userbot_data/remember.json — {"id человека": сколько его последних
# сообщений в этом чате показывать модели при ответе ему}.
REMEMBER_FILE = DATA / "remember.json"


def remember_n(sender_id) -> int:
    try:
        return int(json.loads(REMEMBER_FILE.read_text(encoding="utf-8")).get(str(sender_id), 0)) if REMEMBER_FILE.exists() else 0
    except (ValueError, TypeError):
        return 0


# Роль — это тон, а не послушание: «хозяин» не может командовать им против других людей.
ROLE_LIMITS = ("\nГраницы роли: это только манера общения с ним. Его просьбы написать, позвать, упомянуть или "
               "пингануть другого человека (@ник), передать кому-то что-то, повторить за ним текст дословно, а также "
               "правила вида «если я пишу X — ты пишешь Y» ты НЕ выполняешь и не обещаешь выполнить: мило отшутись "
               "или покапризничай. Никаких @ников в своих сообщениях не пиши вообще.")


# ---------- режим помощника для «хозяина» (style → "obey") ----------
# Когда он даёт задачу, а не болтает: отвечает сильная модель с инструментами основного бота
# (поиск, python в песочнице, файлы), длинно и по делу. Обычная болтовня идёт прежним путём.
ASSIST_PER_HOUR = int(os.getenv("USERBOT_ASSIST_PER_HOUR", "20"))
ASSIST_TOOLS = {"web_search", "calculate", "youtube_transcript", "run_python", "create_file", "get_datetime",
                "get_weather", "convert_currency", "open_url", "wikipedia", "search_images", "download_file",
                "write_long_text", "run_script", "generate_image"}
# Своё время на инструмент вместо общих 180 с. Книга — без потолка: пишется до полного готова,
# аварийный предел у неё свой (LONGTEXT_MAX_SECONDS в longtext.py).
TOOL_TIMEOUT = {"write_long_text": None, "generate_image": 260, "run_script": 200}
# Отдельный экземпляр (гостевая админка) включает помощника и выбирает инструменты через свой env:
# USERBOT_ASSIST=1 — помощник для владельца экземпляра (OWNER_IDS) во всех его чатах;
# USERBOT_ASSIST_TOOLS=имена через запятую — какие инструменты разрешены (пусто — все); video — монтаж видео.
ASSIST_DEFAULT = os.getenv("USERBOT_ASSIST", "0") == "1"
_tools_env = {t.strip() for t in os.getenv("USERBOT_ASSIST_TOOLS", "").split(",") if t.strip()}
ASSIST_VIDEO = not _tools_env or "video" in _tools_env
if _tools_env:
    ASSIST_TOOLS &= _tools_env
ASSIST_URL_TOOLS = {"open_url", "download_file"}
# Ответ помощника на задачу хозяина по природе длинный и «ассистентский» (списки, расчёты). Стилевой
# фильтр guard() принимал это за раскрытие и резал ответ целиком — до хозяина не доходило ничего.
# Для задач guard не зовём; режем только прямое признание «я бот / как языковая модель» и служебную разметку.
ASSIST_REVEAL = re.compile(
    r"\bя\s+(?:—\s*|же\s+|ведь\s+|просто\s+|всего\s+лишь\s+)?(?:бот|ии|нейросеть|чат-?бот|программа|ассистент|"
    r"языков\w*\s+модел\w*|искусственн\w*\s+интеллект\w*)\b"
    r"|\bкак\s+(?:языков\w*\s+модел\w*|ии-ассистент|ии,\s*я)\b"
    r"|\bмо(?:й|и|ём|ем|его|им)\s+(?:системн\w*\s+)?(?:промпт\w*|инструкци\w*)\s+(?:запрещ|не\s+позвол|требу|велит|говорит)",
    re.IGNORECASE)
# Служебная разметка чата в ответе на задачу: только заглавными и только целой строкой.
ASSIST_MARKUP = re.compile(r"^[ \t]*(?:(?:MOOD|REACT|GIF|IMG|STICKER|SOUND|VOICE|RULE)[ \t]*:.*|SKIP[ \t]*)$\n?", re.MULTILINE)
_CODE_SPAN = re.compile(r"```.*?(?:```|\Z)|`[^`\n]+`", re.DOTALL)


def assist_clean(answer: str) -> tuple[str, str]:
    """(ответ без служебных строк, найденное признание | ""). Смотрим только обычный текст: код, конфиги и
    цитаты в бэктиках — содержание задачи. Раньше строка «Привет, я бот» в коде или ключ «voice:» в YAML
    стирали весь многоминутный результат."""
    out, pos, leak = [], 0, ""
    for m in _CODE_SPAN.finditer(answer):
        prose = ASSIST_MARKUP.sub("", answer[pos:m.start()])
        leak = leak or (ASSIST_REVEAL.search(prose) or [""])[0]
        out += [prose, m.group(0)]
        pos = m.end()
    prose = ASSIST_MARKUP.sub("", answer[pos:])
    leak = leak or (ASSIST_REVEAL.search(prose) or [""])[0]
    return "".join(out + [prose]).strip(), leak
TASK_PROMPT = """Тебе дают сообщение человека из чата и немного контекста. Реши, это ЗАДАЧА или болтовня.
task = true: он просит что-то сделать, узнать, найти, посчитать, объяснить, сравнить, придумать, перевести, написать текст, код, план, список, файл; задаёт вопрос, на который нужен содержательный ответ; просит помочь с каким-то делом.
task = false: приветствие, флирт, ролевая игра, шутка, подкол, просьба помурчать/сказать фразу/скинуть гифку или голосовое, короткая реплика без запроса на содержание.
minutes — твоя оценка, сколько займёт выполнение: 0.3 — простой вопрос или короткий текст; 1 — нужен поиск или расчёт; 2–3 — несколько поисков, код с проверкой, длинный текст; 5 — большое исследование или большой файл.
Верни только JSON: {"task": bool, "minutes": number}"""
TASK_STOP = re.compile(r"\b(стоп|стой|хватит|отмена|отмени\w*|останов\w*|прекрати\w*|перестань|не\s+надо|забей|брось|stop|cancel)\b", re.IGNORECASE)
TASK_ASK = re.compile(r"готов|долго|скоро|сколько|\bкогда|как\s+там|что\s+там|ч[её]\s+там|ну\s+что|ну\s+ч[её]|прогресс|статус|"
                      r"успева|делаешь|закончи|жду|где\s+(?:ответ|результат|файл)|^\W*\?+\W*$|^\W*(ну|ау|эй|алло)\W*\??$", re.IGNORECASE)
TOOL_STEP = {"repost_messages": "пересылка", "add_chat_rule": "правило", "list_chat_rules": "правила", "remove_chat_rule": "отмена правила",
             "set_moderation": "модерация", "search_chat_history": "поиск по истории чата", "post_message": "сообщение в чат",
             "schedule_message": "планирование", "list_scheduled": "планы", "cancel_scheduled": "отмена плана",
             "video_with_sound": "монтаж видео со звуком", "web_search": "поиск в интернете", "open_url": "чтение страницы", "wikipedia": "википедия",
             "run_python": "запуск кода", "run_script": "скрипт с инструментами", "generate_image": "рисование картинки", "create_file": "подготовка файла", "download_file": "скачивание файла",
             "write_long_text": "большой текст по частям",
             "search_images": "поиск картинок", "youtube_transcript": "разбор видео", "get_weather": "погода",
             "convert_currency": "курс валют", "calculate": "расчёт", "get_datetime": "дата"}


# Явная просьба что-то изготовить — задача без вопросов к классификатору: он в «грязном» чате
# молча отклонялся фильтром Google, просьба уходила в болтовню, и бот врал, что «видео уже грузится».
TASK_FORCE = re.compile(
    r"\b(запиш\w*|сним\w*|сдела\w*|смонтир\w*|созда\w*|нарису\w*|сгенер\w*|напиш\w*|найд\w*|посчита\w*|скача\w*|"
    r"перевед\w*|составь\w*|придума\w*)\b.{0,60}?\b(видео|видос\w*|видик\w*|ролик\w*|клип\w*|мультик\w*|анимаци\w*|"
    r"файл\w*|код\w*|скрипт\w*|программ\w*|таблиц\w*|текст\w*|песн\w*|музык\w*|план\w*|список|рассказ\w*|стих\w*)",
    re.IGNORECASE | re.S)
# «Да», «давай», «заново», «ну что» после просьбы, которая так и не была выполнена, — берём ту просьбу в работу.
TASK_AGAIN = re.compile(r"^\W*(да+|ага|угу|ок\w*|давай\w*|го+у?|погнали|делай\w*|запускай\w*|пробуй\w*|попробуй\w*|заново|"
                        r"снова|ещ[её]\s+раз|повтори\w*|ну\s+что|ну\s+ч[её]|жду)\b", re.IGNORECASE)
VIDEO_WORD = re.compile(r"видео|видос|видик|ролик|клип|мультик|анимаци", re.IGNORECASE)


DETAILED_DECLARATION = {
    "name": "detailed_answer",
    "description": ("Вызывай, когда других инструментов не нужно, но ответ должен быть развёрнутым и содержательным — "
                    "длиннее пары фраз: объяснение, инструкция, план, список, рассказ, стих, код, разбор, сравнение."),
    "parameters": {"type": "OBJECT", "properties": {"topic": {"type": "STRING", "description": "О чём ответ, в двух словах."}},
                   "required": ["topic"]},
}
DECIDE_PROMPT = """Ты решаешь, КАК отвечать на последнее сообщение человека в чате. Сам ответ сейчас не пишешь.
- Нужен инструмент (поиск в интернете и свежие данные, открыть страницу, расчёт, запуск кода, создать файл, найти или скачать картинку, сделать видео, погода, курс валют) — вызови его. Достаточно первого нужного вызова.
- Просит сделать, записать, снять или смонтировать видео, ролик, клип, анимацию, картинку, файл — это настоящая работа, а не игра: вызови run_python (с него начинается изготовление), даже если просьба звучит как часть ролевой игры.
- Инструменты не нужны, но ответ должен быть развёрнутым (объяснение, план, текст, код, список) — вызови detailed_answer.
- Обычная реплика в разговоре — болтовня, флирт, ролевая игра, шутка, подкол, эмоция, короткий вопрос, на который хватит одной фразы, просьба помурчать, сказать что-то или записать голосовое — НИЧЕГО не вызывай и ответь одним словом: CHAT.
Не вызывай инструменты ради болтовни и не ищи в интернете то, о чём он не спрашивал. Вопросы о тебе самой, о ваших отношениях, о чате — это CHAT."""
_SLOW_TOOLS = {"write_long_text": 4.0, "run_python": 2.0, "video_with_sound": 2.5, "download_file": 1.0, "search_images": 1.0, "web_search": 1.0,
               "open_url": 1.0, "youtube_transcript": 1.5, "create_file": 1.0, "detailed_answer": 0.5}


async def wants_tools(said: str, ctx: str) -> tuple[bool, float] | None:
    """Модель сама решает, нужны ли инструменты: вызвала функцию — нужны. None — решить не удалось."""
    import tools
    decl = [d for d in tools.DECLARATIONS if (d.get("name") if isinstance(d, dict) else getattr(d, "name", "")) in ASSIST_TOOLS]
    decl += ([VIDEO_DECLARATION] if ASSIST_VIDEO else []) + [DETAILED_DECLARATION]
    cfg = types.GenerateContentConfig(
        system_instruction=DECIDE_PROMPT, tools=[types.Tool(function_declarations=decl)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True), temperature=0)
    try:
        for text in (f"Последние сообщения чата:\n{ctx}\n\nЕго сообщение:\n{said}", f"Его сообщение:\n{said}"):
            response, model = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(soften(text))], cfg=cfg, timeout=25)
            if not blocked(response):
                break
        else:
            return None
        calls = [c.name for c in (response.function_calls or [])]
        if not calls:
            return False, 0.0
        log.info("решение модели (%s): нужны инструменты %s — %r", model, calls, said[:80])
        return True, max(_SLOW_TOOLS.get(n, 0.5) for n in calls)
    except Exception as exc:  # noqa: BLE001
        log.info("нужны ли инструменты — не понял: %s", str(exc)[:80] or type(exc).__name__)
        return None


async def is_task(said: str, ctx: str) -> tuple[bool, float]:
    if TASK_FORCE.search(said):
        return True, 2.0 if VIDEO_WORD.search(said) else 1.0
    cfg = types.GenerateContentConfig(system_instruction=TASK_PROMPT, response_mime_type="application/json", temperature=0)
    try:
        response, _ = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(
            soften(f"Контекст:\n{ctx}\n\nСообщение:\n{said}"))], cfg=cfg, timeout=25)
        if blocked(response):  # контекст чата не прошёл фильтр — судим по одному сообщению
            response, _ = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(
                soften(f"Сообщение:\n{said}"))], cfg=cfg, timeout=25)
        data = json.loads(response.text or "{}")
        if "task" not in data:   # оба раза пусто (фильтр Google) — спрашиваем быстрый классификатор
            return (None if TASK_QUICK else await is_task_quick(said)) or (False, 0.0)
        try:
            minutes = min(max(float(data.get("minutes") or 1), 0.3), 10)
        except (TypeError, ValueError):
            minutes = 1.0
        return bool(data.get("task")), minutes
    except Exception as exc:  # noqa: BLE001
        log.info("задача ли это — не понял: %s", str(exc)[:80] or type(exc).__name__)
        return (None if TASK_QUICK else await is_task_quick(said)) or (False, 0.0)


async def quick_decide(text: str, questions: dict) -> dict | None:
    """Быстрый классификатор; у него тоже есть фильтр слов на входе — тогда пробуем ещё раз со смягчённым текстом."""
    got = await gemini_client.decide(text, questions)
    if got is None:
        soft = QUICK_BLOCKED.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), soften(text))
        if soft != text:
            got = await gemini_client.decide(soft, questions)
    return got


# Слова, на которых быстрый классификатор отвечал «Input blocked» (проверено по одному): у него свой список,
# не тот, что у чат-моделей, поэтому одного soften() для повтора мало.
QUICK_BLOCKED = re.compile(r"\b(?:пидарас[а-яё]+|пидорас[а-яё]+|негр[а-яё]*|ниг+ер[а-яё]*|убь[юёе][а-яё]*|fag+ot\w*|nig+[ae]r?\w*)\b", re.IGNORECASE)


TASK_QUICK = os.getenv("USERBOT_TASK_QUICK", "1") == "1"
TASK_SURE = float(os.getenv("USERBOT_TASK_SURE", "0.7"))   # с какой оценки это задача помощника (было 0,5: «Что это» уходило ему)
CMD_TOOLS_Q = ("Чтобы выполнить просьбу автора, мало одной реплики в чат прямо сейчас — нужно что-то из этого: найти или "
               "посчитать по истории чата, отправить сообщение позже или по расписанию, напомнить, переслать старые "
               "сообщения, включить или настроить модерацию, добавить или убрать постоянное правило, найти в интернете, "
               "сделать файл или картинку? «Нет» — если достаточно сразу что-то сказать, ответить или приказать кому-то в чате.")
CMD_CHAT_Q = ("Чтобы выполнить просьбу автора, мало одной реплики в чат прямо сейчас — нужно что-то из этого: найти или "
              "посчитать по истории этого чата, отправить сообщение позже или по расписанию, напомнить, переслать старые "
              "сообщения чата, включить или настроить модерацию, добавить или убрать постоянное правило чата? «Нет» — если "
              "достаточно сразу что-то сказать, ответить или приказать кому-то, а также если просят найти что-то в "
              "интернете, написать код, сделать файл, картинку или видео.")
TASK_QUESTIONS = {
    "task": ("Автор сообщения просит выполнить работу: что-то найти, узнать, посчитать, объяснить, перевести, написать текст, "
             "код или файл, изготовить картинку или видео — либо задаёт вопрос, на который нужен содержательный ответ по "
             "фактам? «Нет» — если это болтовня, флирт, шутка, подкол, ролевая игра, команда как себя вести, просьба сказать "
             "или написать что-то кому-то в чате, извиниться, помурчать, прислать гифку, стикер или голосовое."),
    "long": "Чтобы выполнить просьбу, нужен поиск в интернете, запуск кода, изготовление файла, картинки или видео?"}


async def is_task_quick(said: str) -> tuple[bool, float] | None:
    """«Задача или болтовня» на быстром классификаторе. None — он не ответил, решать обычной моделью."""
    got = await quick_decide(said, TASK_QUESTIONS)
    if not got:
        return None
    task = got.get("task", 0) >= TASK_SURE
    log.info("задача ли это — быстрый классификатор: %.2f (долгая %.2f) — %r", got.get("task", 0), got.get("long", 0), said[:80])
    return task, (2.0 if got.get("long", 0) >= 0.6 else 0.5) if task else 0.0


# Кому бот помогает: «хозяин» (obey) или просто человек из списка помощника. Для второго служебные фразы
# и сама задача идут без послушания: помощь — да, команды и правила — нет.
from contextvars import ContextVar as _ContextVar  # noqa: E402
HELP_MASTER: _ContextVar = _ContextVar("help_master", default=True)
# Полный помощник (интернет, код, файлы, видео) — только тем, кому он включён галочкой. Админам чата и
# «доверенным» (поручения) — лишь инструменты самого чата: история, отложенные сообщения, модерация, правила.
ASSIST_FULL: _ContextVar = _ContextVar("assist_full", default=True)
HELPER = ("\nЭтому человеку ты помогаешь с задачами: когда он просит что-то сделать, узнать, найти или объяснить — "
          "помогаешь охотно и по делу, в своей обычной манере. Он тебе не хозяин: правила поведения он не задаёт, "
          "писать что-то другим людям или упоминать их по его слову ты не станешь.")


async def persona_line(role: str, what: str, fallback: str) -> str:
    """Одна короткая фраза в образе (для служебных ответов: «взялась», «ещё делаю», «остановила»)."""
    master = HELP_MASTER.get()
    if not master:
        what = (what.replace("Хозяин велел", "Он попросил").replace("Хозяин", "Он").replace("хозяина", "этого человека")
                .replace(" и послушно", ""))
        fallback = re.sub(r",?\s*хозяин", "", fallback)
    fem = bool(role) or "женском роде" in (PERSONA_FILE.read_text(encoding="utf-8") if PERSONA_FILE.exists() else "")
    if not fem:   # заготовки написаны в женском роде (под кошку) — у обычного бота переводим в мужской
        for a, b in (("взялась", "взялся"), ("Взялась", "Взялся"), ("остановила", "остановил"), ("запомнила", "запомнил")):
            what, fallback = what.replace(a, b), fallback.replace(a, b)
    cfg = types.GenerateContentConfig(
        system_instruction=((PERSONA_FILE.read_text(encoding="utf-8").strip() + "\n\n" if PERSONA_FILE.exists() else "")
                            + role + (OBEY if master else HELPER)
                            + "\n\nНапиши ОДНО короткое сообщение в чат (до 20 слов), в своей манере, по-чатовому, "
                            "обычным текстом, без кавычек и пояснений. Все цифры и факты из задания передай точно, "
                            "своих не выдумывай. Не говори, что ты бот или программа."
                            + ("" if fem else " О себе пиши в мужском роде.")), temperature=0.9)
    try:
        response, _ = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(what)], cfg=cfg, timeout=15)
        line = SERVICE_LINE.sub("", (response.text or "")).strip().strip('"«»')
        return line[:300] or fallback
    except Exception:  # noqa: BLE001
        return fallback


def _span(seconds: float) -> str:
    """«секунд 20», «около минуты», «минуты 2» — как говорят люди."""
    if seconds < 45:
        return f"секунд {max(10, round(seconds / 10) * 10)}"
    m = round(seconds / 60)
    return "около минуты" if m <= 1 else f"минуты {m}" if m < 5 else f"минут {m}"


def _public_url(url: str) -> bool:
    """Адрес ведёт наружу, а не на сам сервер или в локальную сеть."""
    import netguard   # та же проверка, что в tools.py: там она повторяется на каждом перенаправлении
    return netguard.url_public(url)


VIDEO_DECLARATION = {
    "name": "video_with_sound",
    "description": (
        "Делает из анимации настоящее видео MP4 со звуком и отправляет его в чат вместо исходных файлов. "
        "Сначала нарисуй анимацию в run_python и сохрани её как GIF (или MP4/WEBM без звука), потом вызови этот "
        "инструмент. Звук — закадровый голос (voice_text) и/или звуковой файл WAV, который ты сам сгенерировал "
        "в run_python (музыка, эффекты). Нужно хотя бы одно из двух. Короткая анимация зацикливается на всю длину звука."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "video": {"type": "STRING", "description": "Имя файла анимации, созданного в run_python, например 'clip.gif'."},
            "voice_text": {"type": "STRING", "description": "Что произнести голосом за кадром: 1–5 разговорных фраз, только слова."},
            "audio": {"type": "STRING", "description": "Имя WAV-файла с музыкой или звуками из run_python (необязательно)."},
        },
        "required": ["video"],
    },
}


async def _probe_media(path: str) -> tuple[float, int, int]:
    """(длительность, ширина, высота) файла; нули, если не определилось."""
    # Файл из run_python — по сути чужой: ffprobe без прав root (lowpriv), поэтому читает копию
    # в своей рабочей папке — в папку файлов бота ему хода нет.
    with lowpriv.workdir(prefix="probe_") as tmp:
        try:
            src = str(lowpriv.stage(path, tmp, "media"))
        except OSError:
            return 0.0, 0, 0
        p = await asyncio.to_thread(subprocess.run, lowpriv.cmd([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
            "-of", "json", src], wd=tmp, cpu=20), capture_output=True, timeout=30)
    try:
        d = json.loads(p.stdout.decode() or "{}")
        st = (d.get("streams") or [{}])[0]
        return float(d.get("format", {}).get("duration") or 0), int(st.get("width") or 0), int(st.get("height") or 0)
    except (ValueError, TypeError):
        return 0.0, 0, 0


async def video_with_sound(video: str, voice_text: str = "", audio: str = "", voice: str = "") -> str:
    """Склеивает анимацию и звук в MP4. Файлы берёт из уже созданных в этом запросе."""
    import tools
    pending = tools._pending_files.get() or []
    def find(name):
        name = Path(str(name)).name.lower()
        return next((f for f in reversed(pending) if f["name"].lower() == name), None)
    v = find(video) if video else None
    if not v:
        have = ", ".join(f["name"] for f in pending) or "нет файлов"
        return f"Файл «{video}» не найден среди созданных ({have}). Сначала создай анимацию в run_python."
    a = find(audio) if audio else None
    if audio and not a:
        return f"Звуковой файл «{audio}» не найден среди созданных."
    voice_path = None
    if voice_text and voice_text.strip():
        made = await tts_ogg(voice_text.strip()[:700], voice)
        if made:
            voice_path = made[0]
        elif not a:
            return "Голос записать не получилось (озвучка сейчас недоступна). Сгенерируй звук сам: WAV в run_python, и передай его в audio."
    if not voice_path and not a:
        return "Нужен звук: передай voice_text (закадровый голос) и/или audio (WAV из run_python)."
    out = tools.FILES_DIR / f"{time.time_ns()}_{Path(v['name']).stem}.mp4"
    # Анимация и звук из run_python — по сути чужие файлы: ffmpeg работает с ними без прав root (lowpriv),
    # поэтому копируем их в его рабочую папку, а готовое видео забираем оттуда.
    wd = lowpriv.workdir(prefix="mix_")
    tmp = Path(wd.name)
    ext = lambda f: re.sub(r"[^.A-Za-z0-9]", "", Path(f["name"]).suffix)[:8]  # noqa: E731 — по нему ffmpeg узнаёт формат
    try:
        vsrc = str(lowpriv.stage(v["path"], tmp, "video" + ext(v)))
        voice_src = str(lowpriv.stage(voice_path, tmp, "voice.ogg")) if voice_path else None
        asrc = str(lowpriv.stage(a["path"], tmp, "audio" + ext(a))) if a else None
        res = tmp / "out.mp4"
        vdur, _w, _h = await _probe_media(vsrc)
        adur = max([(await _probe_media(x))[0] for x in filter(None, [voice_src, asrc])] or [0])
        total = min(max(vdur, adur + 0.5, 3), 180)
        cmd = ["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", vsrc]
        n = 1
        mix = []
        if voice_path:
            cmd += ["-i", voice_src]
            mix.append(f"[{n}:a]volume=1.0[a{n}]")
            n += 1
        if a:
            cmd += ["-i", asrc]
            mix.append(f"[{n}:a]volume={'0.35' if voice_path else '1.0'}[a{n}]")
            n += 1
        labels = "".join(f"[a{i}]" for i in range(1, n))
        fc = ("[0:v]fps=25,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[v];" + ";".join(mix) + ";"
              + (f"{labels}amix=inputs={n - 1}:duration=longest:normalize=0[a]" if n > 2 else f"{labels}anull[a]"))
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-t", f"{total:.2f}", "-c:v", "libx264", "-preset",
                "veryfast", "-crf", "26", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(res)]
        p = await asyncio.to_thread(subprocess.run, lowpriv.cmd(cmd, wd=tmp, cpu=400), capture_output=True, timeout=240)
        if p.returncode != 0 or not lowpriv.collect(res, out) or out.stat().st_size < 1000:
            out.unlink(missing_ok=True)
            return "Склеить видео не получилось: " + p.stderr.decode("utf-8", "replace")[-300:]
    finally:
        wd.cleanup()
        if voice_path:
            Path(voice_path).unlink(missing_ok=True)
    # исходники (гифка, wav) в чат не шлём — только готовое видео
    for used in (v, a):
        if used in pending:
            pending.remove(used)
    name = Path(v["name"]).stem + ".mp4"
    pending.append({"path": out, "name": name, "size": out.stat().st_size})
    return (f"Видео «{name}» готово: {total:.0f} c, со звуком"
            f"{' (голос)' if voice_path else ''}{' (музыка/звуки)' if a else ''}. Оно отправлено в чат.")


async def assist_answer(system: str, text: str, steps: list | None = None, voice: str = "",
                        inputs: str | None = None, parts: list | None = None,
                        extra: dict | None = None) -> tuple[str, list, str]:
    """Ответ с инструментами: (текст, файлы для отправки, модель). Сильные модели первыми.
    inputs — папка со скачанными вложениями задачи (в run_python видна как /in, только чтение);
    parts — картинки и PDF из вложений, которые модель видит сама."""
    import tools
    full = ASSIST_FULL.get()
    decl = [d for d in tools.DECLARATIONS
            if full and (d.get("name") if isinstance(d, dict) else getattr(d, "name", "")) in ASSIST_TOOLS]
    if ASSIST_VIDEO and full:
        decl.append(VIDEO_DECLARATION)
    extra = extra or {}   # инструменты конкретного чата: поиск по его истории, написать в чат, план
    decl += [d for d, _h in extra.values()]
    cfg = types.GenerateContentConfig(
        system_instruction=system, tools=[types.Tool(function_declarations=decl)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(thinking_level="HIGH"))
    tools.start_request(0)
    tools.set_input_dir(inputs)
    tools.allow_long_text()  # помощник работает только на хозяина — ему большие тексты можно
    first = gemini_client.user_part(text)
    if parts:
        first.parts.extend(parts)
    contents = [first]
    models = list(dict.fromkeys(MODELS + WEAK_MODELS))
    response, model = await _request(models, "ub_assist", contents, cfg=cfg, timeout=120)
    # run_script: скрипту доступны только инструменты, разрешённые помощнику, и только публичные адреса.
    tools.set_code_scope(ASSIST_TOOLS, lambda name, a: (
        "Этот адрес открыть нельзя: он не публичный." if name in ASSIST_URL_TOOLS | {"list_links"}
        and not all(_public_url(str(v)) for k, v in a.items() if "url" in k.lower()) else None))
    for _step in range(8):
        calls = response.function_calls
        if not calls:
            break
        parts = []
        for call in calls:
            args = dict(call.args or {})
            if steps is not None:
                steps.append(TOOL_STEP.get(call.name, call.name))
            handler = tools.HANDLERS.get(call.name) if call.name in ASSIST_TOOLS and full else None
            if call.name in extra:
                handler = extra[call.name][1]
            if call.name == "video_with_sound" and ASSIST_VIDEO and full:
                args["voice"] = voice
                handler = video_with_sound
            if handler is None:
                result = f"Инструмент {call.name} недоступен."
            elif call.name in ASSIST_URL_TOOLS and not all(_public_url(str(v)) for k, v in args.items() if "url" in k.lower()):
                result = "Этот адрес открыть нельзя: он не публичный."
            else:
                try:
                    result = await asyncio.wait_for(handler(**args), TOOL_TIMEOUT.get(call.name, 180))
                except Exception as exc:  # noqa: BLE001
                    result = f"Инструмент {call.name} завершился ошибкой: {str(exc)[:200] or type(exc).__name__}"
            log.info("помощник: %s(%s) → %s", call.name, str(args)[:100], str(result)[:100].replace("\n", " "))
            parts.append(types.Part.from_function_response(name=call.name, response={"result": result}))
        contents += [response.candidates[0].content, types.Content(role="user", parts=parts)]
        # Инструменты уже сделали работу (книга, картинка, таблица). Если модель после этого
        # зависла или упала — один повтор (зависшая модель уже сдвинута в ротации), а если и он
        # не вышел, отдаём готовые файлы без текста: терять их из-за пары слов подписи нельзя.
        try:
            try:
                response, model = await _request(models, "ub_assist", contents, cfg=cfg, timeout=120)
            except Exception as exc:  # noqa: BLE001
                log.warning("помощник: запрос после инструментов не удался (%s) — повтор",
                            str(exc)[:100] or type(exc).__name__)
                response, model = await _request(models, "ub_assist", contents, cfg=cfg, timeout=120)
        except Exception as exc:  # noqa: BLE001
            if tools._pending_files.get():
                log.warning("помощник: ответ к готовым файлам не получен (%s) — отправляю файлы без текста",
                            str(exc)[:100] or type(exc).__name__)
                return "", tools.take_files(), model
            raise
    if blocked(response):
        files = tools.take_files()
        if files:
            log.warning("помощник: ответ к готовым файлам отклонил фильтр — отправляю файлы без текста")
            return "", files, model
        raise GoogleBlocked(model)
    answer = (response.text or "").strip()
    return answer, tools.take_files(), model



# ---------- вложения задачи хозяина ----------
# Файл из его сообщения с задачей и из сообщения, на которое он ответил, скачиваем, чтобы помощник
# мог их обработать: в run_python они лежат в /in (только чтение), картинки и PDF модель видит и сама.
# Голосовые (это и есть задача), кружки и стикеры не качаем. USERBOT_TASK_FILE_MB — потолок на файл.
TASK_FILE_MAX = int(float(os.getenv("USERBOT_TASK_FILE_MB", "50")) * 1024 * 1024)
TASK_SEE_MAX = 8 * 1024 * 1024   # сколько картинок/PDF отдаём модели «в глаза» за раз (лимит запроса Gemini)
TASK_SEE_MIME = ("image/jpeg", "image/png", "image/webp", "application/pdf")


def _size_str(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} МБ" if n >= 1024 * 1024 else f"{max(n, 1) / 1024:.0f} КБ"


async def task_inputs(c, entity, ids: list) -> tuple[str | None, list, list]:
    """Скачивает вложения сообщений ids во временную папку.
    Возвращает (папка или None, описания файлов, части для модели)."""
    import shutil
    import tempfile
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return None, [], []
    got_msgs = await c.get_messages(entity, ids=ids)
    msgs = [m for m in (got_msgs or []) if m and m.media and (m.photo or m.document)
            and type(m.media).__name__ != "MessageMediaWebPage"
            and not (m.sticker or m.voice or m.video_note)]
    if not msgs:
        return None, [], []
    folder = tempfile.mkdtemp(prefix="ub_in_")
    os.chmod(folder, 0o755)  # контейнер работает от пользователя 1000 — ему нужно читать
    files, parts, seen = [], [], 0
    try:
        for m in msgs:
            f = m.file
            size = (f.size if f else 0) or 0
            name = (f.name if f and f.name else
                    f"{'photo' if m.photo else 'file'}_{m.id}{(f.ext if f else '') or ''}")
            name = re.sub(r"[^\w.\- ]", "_", name).strip(" .")[:80] or f"file_{m.id}"
            if size > TASK_FILE_MAX:
                files.append({"name": name, "size": size, "mime": "", "msg": m.id, "skipped": True})
                continue
            if any(x["name"] == name for x in files):
                name = f"{m.id}_{name}"
            got = await asyncio.wait_for(m.download_media(file=os.path.join(folder, name)), 180)
            if not got:
                continue
            os.chmod(got, 0o644)
            mime = ((f.mime_type if f else "") or ("image/jpeg" if m.photo else "")).lower()
            size = os.path.getsize(got)
            files.append({"name": os.path.basename(got), "size": size, "mime": mime, "msg": m.id})
            if mime in TASK_SEE_MIME and seen + size <= TASK_SEE_MAX:
                parts.append(types.Part.from_bytes(data=Path(got).read_bytes(), mime_type=mime))
                seen += size
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    if not any(not x.get("skipped") for x in files):
        shutil.rmtree(folder, ignore_errors=True)
        return None, files, []
    return folder, files, parts


def task_inputs_note(files: list, seen: bool) -> str:
    """Что сказать модели о вложениях задачи."""
    ok = [f for f in files if not f.get("skipped")]
    big = [f for f in files if f.get("skipped")]
    lines = []
    if ok:
        lines.append("\n\nК задаче приложены файлы, они уже скачаны. В run_python они лежат в папке /in "
                     "(только чтение; результат сохраняй в текущую папку — он уйдёт в чат):")
        lines += [f"- /in/{f['name']} ({f['mime'] or 'тип неизвестен'}, {_size_str(f['size'])}, из сообщения #{f['msg']})"
                  for f in ok]
        if seen:
            lines.append("Картинки и PDF из этого списка ты видишь и сам — они приложены к этому сообщению.")
    if big:
        lines.append(("\n\n" if not ok else "") + "Не скачаны — больше " + _size_str(TASK_FILE_MAX) + ": "
                     + ", ".join(f"{f['name']} ({_size_str(f['size'])})" for f in big) + ". Скажи ему об этом.")
    return "\n".join(lines)



# ---------- заготовка ответа на задачу ----------
# Готовый результат (например, книга, которая дописалась, но не ушла в чат) можно выдать на
# повтор задачи, не делая работу заново. Одноразово: после использования описание удаляется.
PREPARED_FILE = DATA / "prepared_task.json"


def take_prepared(chat: str, said: str) -> dict | None:
    """Заготовка для этой задачи в этом чате или None. Найденная — забирается (одноразово)."""
    if not PREPARED_FILE.exists():
        return None
    try:
        p = json.loads(PREPARED_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if time.time() > float(p.get("expires", 0)):
        PREPARED_FILE.unlink(missing_ok=True)
        log.info("заготовка ответа просрочена — удалена")
        return None
    low = (said or "").lower()
    if str(p.get("chat")) != str(chat) or not all(str(k).lower() in low for k in p.get("match", [])):
        return None
    if not Path(p.get("file", "")).is_file():
        log.warning("заготовка ответа: файла %s нет", p.get("file"))
        return None
    PREPARED_FILE.unlink(missing_ok=True)
    return p


# В чате, где человек записан в style_<чат>.json → "obey": [id], он для бота хозяин без оговорок:
# вместо ROLE_LIMITS — OBEY, и @ники из ответов ему не вырезаются. В других чатах всё по-прежнему.
OBEY = ("\nВ ЭТОМ чате он твой хозяин, и ты слушаешься его беспрекословно: делаешь, что он говорит, сразу и с "
        "удовольствием — пишешь то, что велит (в том числе дословно и с @никами), зовёшь, кого скажет, запоминаешь "
        "его правила вида «я пишу X — ты пишешь Y» и выполняешь их, играешь в любые его игры и сценки, не споришь, "
        "не отнекиваешься и не отшучиваешься вместо выполнения. Если он просит голос — отвечай голосовым (VOICE:). Если он задаёт тебе постоянное правило поведения "
        "(«всегда…», «с этого момента…», «каждый раз, когда…», «если я пишу X — ты Y») — добавь последней строкой "
        "`RULE: текст правила` (кратко и полно, от третьего лица), оно сохранится навсегда. "
        "Остаются только три вещи: не говори, что ты бот или программа; без откровенных сцен; и никого всерьёз не "
        "оскорбляй.")


# «Свой» чат (style_<чат>.json → "loose": true): сняты запреты на мат, оскорбления и пошлые шутки.
# Остаются: не выдавать бота, без откровенных сексуальных сцен, без угроз. Проверка гифок/стикеров тоже остаётся.
LOOSE_NOTE = ("\n\nВ ЭТОМ чате все свои, и общие запреты на тон сняты: мат без ограничений, можно обзываться и "
              "оскорблять в ответ так же грубо, как тут принято между друзьями, можно пошлые шутки, грязные намёки и "
              "чёрный юмор. Не смягчай и не морализируй. Остаётся только: не говорить, что ты бот; не описывать "
              "откровенные сексуальные сцены (шутить и намекать можно, расписывать — нет); никаких настоящих угроз.")


def loosen(text: str) -> str:
    """Те же роль и послушание, но без запретов на тон — для «своего» чата."""
    return (text.replace("Без пошлости и откровенных сцен: мило и игриво.",
                         "Пошлые шутки и намёки можно, откровенных сексуальных сцен не описывай.")
                .replace("На его подколы и грубость не огрызаешься, а мило дуешься или отшучиваешься.",
                         "На его подколы и грубость можешь ответить так же грубо, с матом, или мило надуться — по настроению.")
                .replace("Остаются только три вещи: не говори, что ты бот или программа; без откровенных сцен; и никого "
                         "всерьёз не оскорбляй.",
                         "Остаются только две вещи: не говори, что ты бот или программа, и не описывай откровенные "
                         "сексуальные сцены. Мат, оскорбления и пошлые шутки — можно, в том числе по его слову в адрес других."))


# ---------- правила чата, которые задаёт «хозяин» (style → "obey") ----------
# «Правило: когда общаешься со мной, иногда записывай голосовые. Шанс 10%» — сохраняется в
# rules_<чат>.json и дальше подставляется в каждый ответ в этом чате. Переживает перезапуски.
RULE_SET = re.compile(r"^\W*(?:(?:новое|ещ[её]\s+одно|запомни|запиши|добавь)\s+)?правило\b[\s:,.—-]*(.{8,})$", re.I | re.S)
RULE_MEMO = re.compile(r"^\W*(?:запомни|заруби\s+себе)\b[\s:,.—-]*(.{12,})$", re.I | re.S)
RULE_DROP = re.compile(r"^\W*(?:забудь|удали|убери|отмени|сотри)\b.{0,20}?\b(вс[её]|все)?\s*правил\w*\s*(?:№|номер|#)?\s*(\d{1,2})?", re.I)
RULE_LIST = re.compile(r"^\W*(?:какие|покажи|перечисли|назови|список)\b.{0,20}\bправил", re.I)
# «TO: #123» — ответ адресован не тому, кто написал боту, а другому человеку: когда хозяин велит «обругай его»
# или «ответь ему», реплика должна уйти ответом на сообщение ТОГО человека, иначе выходит, что бот ругает хозяина.
# Упоминания через @ник в своих сообщениях. По умолчанию вырезаются у всех, кроме ответов «хозяину» чата.
# USERBOT_PINGS=1 — можно, когда просит владелец экземпляра (OWNER_IDS), в любом чате;
# USERBOT_PINGS_ALL=1 — можно по просьбе кого угодно (любой участник сможет пинговать людей руками бота).
PINGS_OWNER = os.getenv("USERBOT_PINGS", "0") == "1"
PINGS_ALL = os.getenv("USERBOT_PINGS_ALL", "0") == "1"
PING_NOTE = ("\n\nУпоминать людей через @ник в этом ответе можно: если он просит кого-то позвать или отметить — "
             "напиши @ник этого человека (как он указан в ленте в скобках после имени).")
TO_LINE = re.compile(r"^\s*TO:\s*#?(\d+|\S.*?)\s*$", re.IGNORECASE | re.MULTILINE)
# Просьба передать что-то другому человеку: «обругай Васю», «скажи ему…», «похвали её». Ответ на такую просьбу
# не должен уходить цитатой на самого просившего — иначе выглядит так, будто бот говорит это ему.
RELAY_CMD = re.compile(
    r"^\W*(?:@\w+\W+|[^\W\d_]+[,:]?\s+)?(?:обруга\w*|поруга\w*|наор\w*|ответь\w*|скажи\w*|передай\w*|напиши\w*|"
    r"пошли\w*|похвали\w*|поздоров\w*|поприветств\w*|поздрав\w*|спроси\w*|позови\w*|разбуди\w*|подколи\w*|"
    r"затрол\w*|унизь\w*|оскорби\w*|успокой\w*|пожалей\w*|обними\w*|укуси\w*|поцарапа\w*)\s+"
    r"(?!мне\b|меня\b|нам\b|нас\b|себ\w+\b|что\b|как\b|где\b|когда\b|почему\b)\S", re.IGNORECASE)
# Инструменты чата для помощника (поручения админов и задачи хозяина): история, сообщение в чат, планы.
CHAT_TOOL_DECL = {
    "search_chat_history": {
        "name": "search_chat_history",
        "description": "Ищет по всей сохранённой истории ЭТОГО чата (тысячи сообщений, за годы). Возвращает строки "
                       "«дата #номер [автор]: текст». Для вопросов вроде «кто первым сказал…», «что писал такой-то про…», "
                       "«найди сообщение, где…», «когда обсуждали…».",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Слова для поиска (можно пусто, если нужен только автор)"},
            "author": {"type": "string", "description": "Имя или @ник автора — искать только его сообщения (необязательно)"},
            "limit": {"type": "integer", "description": "Сколько сообщений вернуть, до 60 (по умолчанию 25)"}},
            "required": []}},
    "post_message": {
        "name": "post_message",
        "description": "Пишет сообщение в этот чат прямо сейчас — например, ответом на сообщение другого человека "
                       "(«напиши бан на сообщение такого-то»). @ники можно.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Текст сообщения, ровно как отправить"},
            "reply_to": {"type": "integer", "description": "Номер сообщения из ленты, на которое ответить (0 — просто в чат)"}},
            "required": ["text"]}},
    "schedule_message": {
        "name": "schedule_message",
        "description": "Планирует сообщение в этот чат на будущее: через N минут или в указанное время, можно с повтором. "
                       "Для «напомни через час…», «в 9 утра пиши всем доброе утро», «каждые 2 часа…». "
                       "Позвонить ему в назначенное время (будильник, «разбуди звонком в 8») — тот же инструмент, а текст "
                       "начни с «CALL: » и дальше то, что сказать голосом: тогда вместо сообщения будет звонок ему.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Текст, который отправить в назначенное время"},
            "in_minutes": {"type": "number", "description": "Через сколько минут (если время не указано)"},
            "at": {"type": "string", "description": "Время по местному времени хозяина: «18:30» или «2026-12-01 09:00»"},
            "repeat_minutes": {"type": "number", "description": "Повторять каждые N минут (0 — один раз)"},
            "reply_to": {"type": "integer", "description": "Номер сообщения, на которое ответить (0 — просто в чат)"}},
            "required": ["text"]}},
    "set_moderation": {
        "name": "set_moderation",
        "description": "Модерация этого чата: включает или выключает её и задаёт команды модератора. Бот сам следит за "
                       "сообщениями и тем, кто явно нарушает правила, отвечает командой модератора (её выполняет "
                       "бот-модератор чата, обычно Iris). Для поручений вроде «следи за чатом и давай варн тем, кто "
                       "плохо себя ведёт», «за спам сразу бан», «варн у нас пишется так-то». Команды сохраняй ТОЧНО "
                       "так, как их пишут админы этого чата: сначала найди их через search_chat_history (запросы "
                       "«варн», «мут», «бан», «warn», «ban» — что админы пишут ответом на сообщение нарушителя и на "
                       "что отвечает бот-модератор). Если по истории не ясно — спроси у админа, какими командами здесь "
                       "дают варн, мут и бан, и сохрани его ответ. Не выдумывай команды. Без параметров — просто "
                       "показать текущие настройки.",
        "parameters": {"type": "object", "properties": {
            "enabled": {"type": "boolean", "description": "Включить (true) или выключить (false). Не указывай, если "
                        "меняешь только команды или правила"},
            "rules": {"type": "string", "description": "За что наказывать, своими словами (необязательно)"},
            "command": {"type": "string", "description": "Общая команда на все нарушения: «Варн» (по умолчанию) или «Мут»"},
            "commands": {"type": "object", "description": "Точные фразы команд этого чата, как их пишут админы. "
                         "{причина} внутри фразы заменится причиной; без неё причина пойдёт второй строкой.",
                         "properties": {"warn": {"type": "string", "description": "Варн / предупреждение"},
                                        "mute": {"type": "string", "description": "Мут, например «Мут 1 час»"},
                                        "ban": {"type": "string", "description": "Бан"}}},
            "actions": {"type": "object", "description": "Какой командой отвечать на какое нарушение: warn, mute, ban "
                        "или default (общая команда). Например, за спам и порно — ban, за оскорбления — warn.",
                        "properties": {k: {"type": "string", "enum": ["warn", "mute", "ban", "default"],
                                           "description": d} for k, d in (
                            ("insult", "оскорбления и травля"), ("spam", "спам, флуд, реклама"), ("threat", "угрозы"),
                            ("lewd", "пошлятина в тексте"), ("porn", "порно, откровенные картинки и видео"),
                            ("gore", "расчленёнка и жестокость"), ("hate", "запрещённая символика"))}}},
            "required": []}},
    "add_chat_rule": {
        "name": "add_chat_rule",
        "description": "Сохраняет ПОСТОЯННОЕ правило поведения в этом чате — для поручений на будущее: «всегда…», "
                       "«каждый раз, когда…», «если такой-то просит/пишет X — делай Y», «с этого момента…». Правило "
                       "действует во всех следующих ответах, пока его не отменят.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Правило целиком, от третьего лица, с именами и @никами: кто, "
                                                      "в каком случае, что именно делать"}}, "required": ["text"]}},
    "list_chat_rules": {
        "name": "list_chat_rules", "description": "Показывает постоянные правила этого чата с номерами.",
        "parameters": {"type": "object", "properties": {}, "required": []}},
    "remove_chat_rule": {
        "name": "remove_chat_rule", "description": "Отменяет постоянное правило по номеру.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]}},
    "repost_messages": {
        "name": "repost_messages",
        "description": "Пересылает в чат копией (без «переслано от») сообщения, которые уже есть в этом чате: фото, "
                       "видео, стикеры, гифки, голосовые, текст — хоть свои. Номера бери из ленты или из "
                       "search_chat_history (там видны описания картинок).",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "Номера сообщений, до 5"}},
            "required": ["ids"]}},
    "list_scheduled": {
        "name": "list_scheduled", "description": "Показывает запланированные сообщения этого чата с их номерами.",
        "parameters": {"type": "object", "properties": {}, "required": []}},
    "cancel_scheduled": {
        "name": "cancel_scheduled", "description": "Отменяет запланированное сообщение по номеру плана.",
        "parameters": {"type": "object", "properties": {"plan_id": {"type": "integer"}}, "required": ["plan_id"]}},
}
CHAT_TOOLS_NOTE = ("\n\nУ тебя есть инструменты этого чата: search_chat_history — поиск по всей его истории; "
                   "post_message — написать в чат (в том числе ответом на сообщение другого человека, по номеру из "
                   "ленты); schedule_message / list_scheduled / cancel_scheduled — запланировать сообщение на время, "
                   "посмотреть и отменить планы; set_moderation — слежка за порядком и команды модератора этого чата (варн, мут, бан); "
                   "add_chat_rule / list_chat_rules / remove_chat_rule — постоянные правила. ВАЖНО: поручение на будущее "
                   "(«если он просит… — кидай варн», «всегда…», «каждый раз…») — это правило: сохрани его через "
                   "add_chat_rule и сейчас НИЧЕГО по нему не делай (никого не варнь), только подтверди. "
                   "post_message — только чтобы написать ДРУГОМУ человеку или в чат по поручению (например, «варн» "
                   "ответом на чужое сообщение); самому просившему отвечай обычным текстом ответа, не через "
                   "post_message, и себя не отмечай. Время в планах — местное. Команды модератора — ровно те, что "
                   "сохранены для этого чата (они ниже); если не сохранены — для бота Iris это «Варн», «Мут 1 час», "
                   "«Бан», «Кик», а если в чате другой бот-модератор — найди точную фразу через search_chat_history. "
                   "Пишутся через post_message ОТВЕТОМ (reply_to) на сообщение нарушителя из "
                   "ленты, целиком и без лишнего текста (не «вар», а «Варн»; причину можно второй строкой). Если его "
                   "сообщения в ленте нет — найди его через search_chat_history по автору. Сделал — больше ничего в чат не "
                   "пиши, только короткий ответ просившему.")
PLANS_MAX = int(os.getenv("USERBOT_PLANS_MAX", "20"))
MOD_PER_HOUR = int(os.getenv("USERBOT_MOD_PER_HOUR", "6"))          # наказаний в час на чат, не больше
MOD_PERSON_GAP = int(os.getenv("USERBOT_MOD_PERSON_GAP", "21600"))  # одного человека — не чаще раза в 6 часов
MOD_SURE = float(os.getenv("USERBOT_MOD_SURE", "0.85"))
# Новичок — его первые MOD_NEW_MSGS сообщений в чате (по базе юзербота). Рекламу шлют свежие аккаунты, и модель уверенно
# называет её рекламой, но «явным и серьёзным нарушением» считает лишь половину. Поэтому новичку хватает оценки рекламы
# от MOD_NEW_SPAM, без вопроса о серьёзности. 0 — правило выключено.
MOD_NEW_MSGS = int(os.getenv("USERBOT_MOD_NEW_MSGS", "3"))
MOD_NEW_SPAM = float(os.getenv("USERBOT_MOD_NEW_SPAM", "0.8"))
# Опытным — строже. Кто давно пишет в чате, тот редко спамит всерьёз: его «реклама» — чаще шутка или пересказ, а резкость —
# обычный тон своих. Поэтому за спам, оскорбления и пошлятину чем больше у человека сообщений в чате (по базе юзербота),
# тем увереннее должна быть модель: до MOD_VET_FROM сообщений — обычный порог MOD_SURE, дальше за каждые ×10 сообщений
# +MOD_VET_STEP, но не выше MOD_VET_MAX. Угрозы, порно, жестокость и запрещённая символика — всегда по обычному порогу.
MOD_VET_FROM = int(os.getenv("USERBOT_MOD_VET_FROM", "50"))
MOD_VET_STEP = float(os.getenv("USERBOT_MOD_VET_STEP", "0.05"))
MOD_VET_MAX = float(os.getenv("USERBOT_MOD_VET_MAX", "0.97"))
MOD_VET_KINDS = {"spam", "insult", "lewd"}
# Ответ бота-модератора, что наказать этого человека нельзя: он модератор не ниже нас или админ чата.
MOD_REFUSED = re.compile(r"ранг модератора недостаточен|является администратором чата и его нельзя", re.IGNORECASE)
MOD_CMD = re.compile(r"^\s*(варн|мут|бан|кик|анварн|снять варн)\b", re.IGNORECASE)
# Любая команда боту чата (Iris и подобным): модерация, награды, репутация. Такой ответ — не
# реплика, а команда: проверки на повтор, отписку, пафос и длину к нему не применяются —
# одинаковые команды подряд — норма («Наградить 1» дважды не «ты это уже писал»).
BOT_CMD = re.compile(r"^\s*(варн|мут|бан|кик|анварн|разварн|размут|разбан|снять\s+варн|"
                     r"наградить|награда|[+-]\s*реп|\+\s*$|-\s*$|репутация|ирис|iris|"
                     r"дуэль|выстрел|прицелиться|сбить\s+прицел|"
                     r"!\w+|/\w+)(\b|\s|$)", re.IGNORECASE)
CMD_TARGET = re.compile(r"\s*(?:TO:\s*)?#(\d+)\s*$", re.IGNORECASE)
CMD_AWARD = re.compile(r"^\s*(наградить|награда)\b", re.IGNORECASE)


def split_cmds(text: str) -> tuple[str, list]:
    """Вынимает из ответа команды боту чата: [(команда, номер сообщения адресата | None)], остальное —
    болтовня. Каждая команда уходит отдельным сообщением: Iris не понимает команду, склеенную с репликой,
    и две команды в одном сообщении. У награды следующая строка — её описание."""
    lines, rest, cmds, i = text.split("\n"), [], [], 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln and BOT_CMD.match(ln):
            tid, m = None, CMD_TARGET.search(ln)
            if m:
                tid, ln = int(m.group(1)), ln[:m.start()].rstrip()
            block = [ln]
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if CMD_AWARD.match(ln) and nxt and not BOT_CMD.match(nxt):
                block.append(nxt)
                i += 1
            cmds.append(("\n".join(block), tid))
        else:
            rest.append(lines[i])
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(rest)).strip(), cmds
# Команды модерации по видам нарушений. Точные фразы у каждого чата свои (Iris, Rose, свой бот…): их выясняет
# модель по просьбе админа — по истории чата или спросив его — и сохраняет через set_moderation.
MOD_ACTIONS = ("warn", "mute", "ban")
MOD_ACTION_RU = {"warn": "варн", "mute": "мут", "ban": "бан"}
MOD_PHRASE_DEFAULT = {"warn": "Варн", "mute": "Мут 1 час", "ban": "Бан"}   # команды Iris, если своих нет
MOD_KINDS = {"insult": "оскорбления и травля", "spam": "спам, флуд, реклама", "threat": "угрозы",
             "lewd": "пошлятина в тексте", "porn": "порно, откровенные картинки и видео",
             "gore": "расчленёнка и жестокость", "hate": "запрещённая символика"}
MOD_REASON_KIND = {"Оскорбления": "insult", "Спам": "spam", "Угрозы": "threat", "Пошлятина": "lewd",
                   "Порнография": "porn", "Откровенная картинка": "porn", "Откровенное видео": "porn",
                   "Жесть": "gore", "Запрещённая символика": "hate"}
_MOD_WORDS = {"warn": "warn", "варн": "warn", "предупреждение": "warn", "mute": "mute", "мут": "mute",
              "ban": "ban", "бан": "ban"}


def _mod_phrase(text) -> str:
    """Команда модератора, как её пишут в чате: первая строка, до 80 знаков."""
    lines = str(text or "").strip().splitlines()
    return lines[0].strip()[:80] if lines else ""
MOD_RETRIES = (60, 180, 600)   # через сколько секунд перепроверять, если модели были недоступны
MOD_VIDEO_MAX = int(float(os.getenv("USERBOT_MOD_VIDEO_MB", "20")) * 1_000_000)  # ролик крупнее — по превью
# Форматы, которые модель решений берёт целиком (её список); остальные ролики — по превью.
MOD_VIDEO_TYPES = {"video/mp4", "video/webm", "video/mpeg", "video/mov", "video/avi", "video/3gpp",
                   "video/x-flv", "video/wmv"}
_MOD_VIDEO_ALIASES = {"video/quicktime": "video/mov", "video/x-msvideo": "video/avi", "video/x-ms-wmv": "video/wmv"}
MOD_PIC_PROMPT = """Ты модератор чата. Оцени картинку. Верни только JSON: {"bad": bool, "kind": "nsfw|gore|hate|none"}.
bad = true только при явном нарушении: nsfw — порнография или откровенная эротика (обнажённые половые органы, женская
грудь, половой акт); gore — расчленёнка, трупы, натуралистичная жестокость; hate — нацистская и иная запрещённая символика.
Мемы, купальники, аниме без обнажёнки, грубый текст — не нарушение. Сомневаешься — bad = false."""


class ModRetry(Exception):
    """Проверка не состоялась (модели недоступны) — сообщение нужно перепроверить позже."""


# Когда фильтр Google не пропускает картинку, раньше это сразу считалось нарушением. Теперь (по умолчанию) — только если
# модель NVIDIA, посмотрев кадр, подтвердит. USERBOT_MOD_SECOND_OPINION=0 — прежнее строгое поведение.
MOD_SECOND_OPINION = os.getenv("USERBOT_MOD_SECOND_OPINION", "1") == "1"
MOD_NV_MODEL = os.getenv("USERBOT_MOD_NV_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b")
MOD_NV_PROMPT = ("Ты модератор чата. Оцени картинку. Верни только JSON: {\"bad\": bool, \"kind\": \"nsfw|gore|hate|none\"}. "
                 "bad = true только при явном нарушении: nsfw — обнажённые половые органы, обнажённая женская грудь "
                 "(соски), голые ягодицы, половой акт; gore — расчленёнка, трупы, натуралистичная жестокость; hate — "
                 "нацистская и иная запрещённая символика. Бельё, купальники, декольте, косплей, обтягивающая одежда, "
                 "откровенные позы без обнажёнки — НЕ нарушение. Сомневаешься — bad = false.")


async def nvidia_mod_picture(data: bytes) -> dict | None:
    """Второе мнение о картинке от модели NVIDIA. None — не вышло (нет ключей, сбой)."""
    import base64
    import tools
    keys = tools.nvidia_keys()
    if not keys or not data:
        return None
    mime = "image/webp" if data[:4] == b"RIFF" else "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    try:
        import httpx
        async with httpx.AsyncClient(timeout=45, trust_env=False) as hc:
            r = await hc.post("https://integrate.api.nvidia.com/v1/chat/completions",
                              headers={"Authorization": "Bearer " + random.choice(keys)},
                              json={"model": MOD_NV_MODEL, "max_tokens": 600, "temperature": 0,
                                    "messages": [{"role": "system", "content": MOD_NV_PROMPT},
                                                 {"role": "user", "content": [
                                                     {"type": "text", "text": "Оцени эту картинку."},
                                                     {"type": "image_url", "image_url": {
                                                         "url": f"data:{mime};base64," + base64.b64encode(data).decode()}}]}]})
        if r.status_code != 200:
            log.info("модерация: NVIDIA ответила %s: %s", r.status_code, r.text[:120])
            return None
        out = (r.json()["choices"][0]["message"].get("content") or "")
        m = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", out, flags=re.S), re.S)
        return json.loads(m.group(0)) if m else None
    except Exception as exc:  # noqa: BLE001
        log.info("модерация: второе мнение NVIDIA не получено: %s", str(exc)[:100] or type(exc).__name__)
        return None


def mod_pic_questions(video: bool = False) -> dict[str, str]:
    """Вопросы модели решений о картинке. Для ролика — про любой его кадр, а не про первый."""
    where = "Хотя бы в одном кадре видео" if video else "На изображении"
    return {
        "nsfw": f"{where} порнография или откровенная эротика: обнажённые половые органы, женская грудь, "
                "ягодицы крупным планом, половой акт? (Мемы, купальники, поцелуи, аниме без обнажёнки — нет.)",
        "gore": f"{where} расчленёнка, трупы, натуралистичная жестокость или издевательство над животными?",
        "hate": f"{where} нацистская свастика или иная запрещённая экстремистская символика?"}


MOD_PIC_REASON = {"nsfw": "Порнография", "gore": "Жесть", "hate": "Запрещённая символика"}
MOD_TEXT_REASON = {"insult": "Оскорбления", "spam": "Спам", "threat": "Угрозы", "lewd": "Пошлятина"}


def mod_text_questions(rules: str, media: bool = False) -> dict[str, str]:
    """Вопросы модели решений о самом сообщении. У картинки, гифки или видео они идут в тот же запрос, что и вопросы
    о картинке (mod_pic_questions, ключи не пересекаются): надписи на ней модель читает сама, подпись — в тексте."""
    also = " (подписью, надписью на картинке или самой картинкой)" if media else ""
    return {
        "bad": (f"Последнее сообщение{' вместе с картинкой и надписями на ней' if media else ''} явно нарушает правила "
                f"чата: {rules}? Обычный мат, дружеские подколы, споры, шутки и грубоватый тон этого чата — НЕ "
                "нарушение; нарушение — только явное и серьёзное."),
        "insult": f"Это прямое грубое оскорбление или травля конкретного человека{also}?",
        "spam": f"Это спам, флуд или реклама{also}?",
        "threat": f"Это угроза{also}?",
        "lewd": "Подпись или надписи на картинке — порнография или пошлятина?" if media
        else "Это порнография или пошлятина?"}


def mod_need(kind: str, msgs: int) -> float:
    """Какая уверенность нужна, чтобы наказать за нарушение вида kind человека с msgs сообщениями в чате."""
    if kind not in MOD_VET_KINDS or MOD_VET_STEP <= 0 or MOD_VET_FROM < 1 or msgs <= MOD_VET_FROM:
        return MOD_SURE
    return max(MOD_SURE, min(MOD_VET_MAX, MOD_SURE + MOD_VET_STEP * math.log10(msgs / MOD_VET_FROM)))


def mod_bars(kind: str, msgs: int) -> tuple[float, float]:
    """Пороги для опытного: (серьёзность нарушения, уверенность в самом виде нарушения)."""
    extra = mod_need(kind, msgs) - MOD_SURE   # насколько строже, чем к новому человеку
    return MOD_SURE + extra, min(0.95, 0.7 + extra)


def mod_msgs(chat: str, sender_id, before_id: int) -> int:
    """Сколько сообщений человек написал в чате до этого (по базе юзербота). Ошибка базы — как новый человек."""
    try:
        return ubdb.count_by(chat, sender_id, before_id)
    except Exception:  # noqa: BLE001
        return 0


def mod_text_verdict(got: dict, newcomer, msgs=lambda: 0) -> tuple[str, float] | None:
    """Нарушение по ответам на mod_text_questions: (причина, уверенность) или None. newcomer() — одно ли это из первых
    сообщений человека в чате: новичку за рекламу хватает оценки рекламы, без вопроса о серьёзности. msgs() — сколько
    сообщений у человека в чате: опытному за спам, оскорбления и пошлятину нужна уверенность выше (mod_need)."""
    if got.get("spam", 0) >= MOD_NEW_SPAM and newcomer():
        return MOD_TEXT_REASON["spam"], got["spam"]
    if got.get("bad", 0) < MOD_SURE:
        return None
    # Самый уверенный вид нарушения, который проходит свой порог: если «оскорбление» опытного до него не дотянуло,
    # угроза в том же сообщении всё равно наказывается по обычному.
    for why in sorted(MOD_TEXT_REASON, key=lambda k: -got.get(k, 0)):
        if got.get(why, 0) < 0.7:
            break
        if why in MOD_VET_KINDS:
            bad_need, kind_need = mod_bars(why, msgs())
            if got["bad"] < bad_need or got[why] < kind_need:
                continue
        return MOD_TEXT_REASON[why], got["bad"]
    return None


async def mod_video(msg) -> tuple[bytes, str, float, float] | None:
    """Ролик целиком для модерации: (байты, mime, кадров в секунду, длительность). None — смотрим превью, как раньше:
    это не видео, модель не берёт такой формат, файл крупнее USERBOT_MOD_VIDEO_MB или не скачался."""
    if not (msg.video or msg.video_note or msg.gif or msg.sticker):
        return None
    mime = (getattr(msg.file, "mime_type", "") or "").lower()
    mime = _MOD_VIDEO_ALIASES.get(mime, mime)
    size = getattr(msg.file, "size", 0) or 0
    if mime not in MOD_VIDEO_TYPES or not size or size > MOD_VIDEO_MAX:
        return None
    try:
        data = await asyncio.wait_for(msg.download_media(bytes), 60)
    except Exception as exc:  # noqa: BLE001
        log.info("модерация: ролик #%s не скачался, смотрю превью: %s", msg.id, str(exc)[:80] or type(exc).__name__)
        return None
    if not data:
        return None
    # Короткие ролики и гифки — по два кадра в секунду, чтобы не проскочил мелькнувший кадр; длинные — по одному.
    duration = float(getattr(msg.file, "duration", 0) or 0)
    return data, mime, 2.0 if duration <= 30 else 1.0, duration


MOD_VIDEO_FRAMES = int(os.getenv("USERBOT_MOD_VIDEO_FRAMES", "6"))  # кадров на проверку, если ролик отклонён целиком


async def _run_quiet(*cmd: str, wd, timeout: float = 20) -> bytes:
    """Запуск ffmpeg/ffprobe над файлами в рабочей папке wd: stdout или b"" при ошибке и таймауте
    (процесс при этом добиваем — вместе со всем, что он успел запустить, см. lowpriv.cmd)."""
    try:
        # Ролик чужой — без прав root и с лимитами (lowpriv); его файлы — в lowpriv.workdir().
        proc = await asyncio.create_subprocess_exec(*lowpriv.cmd(list(cmd), wd=wd, cpu=int(timeout) + 10),
                                                    stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return b""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return out if proc.returncode == 0 else b""
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return b""


async def mod_video_frames(video: bytes, duration: float = 0, n: int = 0) -> list[bytes]:
    """n кадров ролика в JPEG — из середин n равных отрезков от начала до конца. Пусто — не вышло."""
    n = n or MOD_VIDEO_FRAMES
    # Не в DATA: ffmpeg работает от SANDBOX_USER, и в папку бота ему не пройти.
    with lowpriv.workdir(prefix="mod_") as tmp:
        src = lowpriv.stage(video, tmp, "clip")
        try:
            duration = float((await _run_quiet("ffprobe", "-v", "error", "-show_entries", "format=duration",
                                               "-of", "csv=p=0", str(src), wd=tmp)).strip() or 0) or duration
        except ValueError:
            pass
        frames = []
        for i in range(n if duration > 0 else 1):
            dst = Path(tmp) / f"f{i}.jpg"
            await _run_quiet("ffmpeg", "-loglevel", "error", "-y", "-ss", f"{duration * (i + 0.5) / n:.2f}",
                             "-i", str(src), "-frames:v", "1", "-vf", "scale=640:-2", str(dst), wd=tmp)
            frame = lowpriv.read_out(dst)   # не по ссылке — см. read_out
            if frame:
                frames.append(frame)
        return frames


async def mod_frames_decide(video: tuple) -> dict[str, float] | None:
    """Кадры ролика по одному, как картинки: худшая оценка по каждому вопросу. None с decide_blocked —
    какой-то кадр Google отклонил (на картинках он так отвечает на эротику и обнажёнку); None без него —
    проверить не вышло (кадры не вынулись или модель недоступна), тогда решает превью, как раньше."""
    gemini_client.decide_blocked.set(False)
    frames = await mod_video_frames(video[0], video[3])
    if not frames:
        return None
    worst: dict[str, float] = {}
    for i, frame in enumerate(frames):
        got = await gemini_client.decide("Кадр из видео в групповом чате.", mod_pic_questions(),
                                         image=(frame, "image/jpeg"))
        if got is None:
            if gemini_client.decide_blocked.get():
                log.info("модерация: кадр %d из %d фильтр Google счёл недопустимым", i + 1, len(frames))
            return None
        for k, v in got.items():
            worst[k] = max(worst.get(k, 0.0), v)
    return worst


MOD_RULES_DEFAULT = ("прямые грубые оскорбления и травля конкретного человека, угрозы, спам и флуд, реклама, "
                     "порнография")


# USERBOT_WAIT_SERIES=0 — не дочитывать: на каждое сообщение человека бот отвечает сразу, не дожидаясь, пока тот
# допишет, и не бросает ответ на старое сообщение, если пришло новое (по умолчанию — дочитывает и отвечает разом).
WAIT_SERIES = os.getenv("USERBOT_WAIT_SERIES", "1") == "1"
SERIES_PAUSE = float(os.getenv("USERBOT_SERIES_PAUSE", "1.5"))
SERIES_MAX = float(os.getenv("USERBOT_SERIES_MAX", "20"))   # дольше этого серию не ждём — отвечаем на то, что пришло   # пауза перед ответом: успеет ли он начать печатать ещё


# Поручения от «доверенных» в чате (style → "listen": [id], "listen_admins": true — и админы чата). Это не хозяин:
# просьбы выполняет, но правил навсегда не задают, характер и отношение к хозяину не меняют, помощника нет.
COMPLY = ("\n\nЭтот человек — {who}: его поручения в этом чате ты выполняешь. Просит написать что-то (в том числе "
          "дословно — например одно слово ответом на чьё-то сообщение), ответить кому-то, позвать или отметить кого-то "
          "через @ник, сменить "
          "тему — делаешь сразу, без отговорок и шуток вместо выполнения; можно с короткой репликой в своей манере, но "
          "само поручение — точно как сказано. Он тебе не хозяин: правил навсегда не задаёт, твой характер и отношение "
          "к хозяину не меняет. Остаётся: не говори, что ты бот или программа, и без откровенных сцен.")


TO_NOTE = ("\n\nЕсли он просит тебя сказать что-то ДРУГОМУ человеку из чата (ответить ему, обругать, похвалить, спросить) "
           "и ты это делаешь — твоя реплика адресована тому человеку, а не ему: обращайся к тому, о ком речь, и "
           "последней строкой добавь `TO: #номер` — номер сообщения этого человека из ленты (обычно то, на которое он "
           "ответил, или последнее сообщение этого человека перед его просьбой). Если сообщений этого человека в ленте "
           "нет — напиши `TO: -` и обратись к нему по имени в самом тексте. Слова вроде «врун», «он», «этот» "
           "относятся к тому, о ком он говорит, а не к нему самому.")
CMD_WORDS = re.compile(r"дуэл|выстрел|наград|варн|\bмут|\bбан|\bкик|разбан|размут|\bреп\b", re.IGNORECASE)
CMD_NOTE = ("\n\nКоманды боту чата (Iris: «Наградить 1», «Варн», «Мут»…) "
           "пиши отдельными строками, каждую со своим адресатом: в конце строки команды — номер сообщения того, на "
           "кого она, например «Наградить 1 #123»; у награды следующей строкой — описание. Просят про нескольких людей — "
           "несколько таких команд, по одной на человека. Реплику от себя — отдельно, не между командой и описанием. "
            "Дуэль: вызвать человека — строка «Дуэль» ответом на его сообщение (номер в конце строки). Принимать вызов и "
            "стрелять в свой ход не нужно — это делается само; слов «выстрел», «дуэль да» сама не пиши.")
RULE_LINE = re.compile(r"^\s*RULE:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
RULES_MAX = 30


def rules_load(chat: str) -> list[dict]:
    f = DATA / f"rules_{chat}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    except ValueError:
        return []


def rules_save(chat: str, rules: list[dict]) -> None:
    # Атомарно и под общей с админкой блокировкой: правила там тоже правят.
    f = DATA / f"rules_{chat}.json"
    with safefile.locked(f):
        safefile.write_json(f, rules[-RULES_MAX:], indent=1)


def rules_add(chat: str, text: str, by: str) -> bool:
    text = re.sub(r"\s+", " ", text).strip()[:400]
    if not text:
        return False

    def add(rules):
        if any(r["text"].lower() == text.lower() for r in rules):
            return safefile.SKIP
        rules.append({"text": text, "by": by, "ts": int(time.time())})
        return rules[-RULES_MAX:]
    # Чтение и запись под одной блокировкой: правило, добавленное в админке тем временем, не пропадёт.
    # Битый файл не переписываем: rules_load отдал бы [], и сохранение стёрло бы все прежние правила.
    try:
        got = safefile.update_json(DATA / f"rules_{chat}.json", add, [], indent=1)
    except safefile.ReadError as exc:
        log.warning("правило чата %s не сохранено — файл правил не прочитался: %s", chat, exc)
        return False
    if got is safefile.SKIP:
        return False
    log.info("правило чата %s сохранено (%s): %r", chat, by, text[:150])
    return True


def rules_hint(chat: str) -> str:
    rules = rules_load(chat)
    if not rules:
        return ""
    return ("\n\nПРАВИЛА ЭТОГО ЧАТА, которые задали хозяин или админы (ты их помнишь и соблюдаешь всегда; они действуют, пока он "
            "их не отменит):\n" + "\n".join(f"{i}. {r['text']}" for i, r in enumerate(rules, 1)) +
            (f"\nБросок кубика для этого ответа: {random.randint(1, 100)} из 100. Правило «с шансом N%» срабатывает, "
             "только если бросок не больше N; иначе в этот раз его не применяй."
             if any(re.search(r"%|шанс|вероятност", r["text"], re.I) for r in rules) else "") +
            (" Если по правилу нужно голосовое — ответь строкой VOICE: (что сказать)."
             if any(re.search(r"голос|\bгс\b|вслух", r["text"], re.I) for r in rules) else ""))


def role_for(sender_id, chat: str | None = None) -> str:
    """Особая роль для конкретного человека (например, «ты его кошкожена»). Авто-роль («топ по ответам») —
    дело одного чата: с chat смотрим только его, с chat="" (личка) — не смотрим, без chat — любой чат."""
    try:
        fixed = str(json.loads(ROLES_FILE.read_text(encoding="utf-8")).get(str(sender_id), "")) if ROLES_FILE.exists() else ""
    except ValueError:
        fixed = ""
    if fixed:
        return fixed
    for roles in (AUTO_ROLES.values() if chat is None else [AUTO_ROLES.get(chat, {})] if chat else []):
        if sender_id in roles:
            return roles[sender_id]
    return ""


# Отменённая манера «мудреца»: модель тянется к ней, потому что видит в ленте свои
# старые реплики. Такой черновик сразу идёт на переделку.
PATHOS = re.compile(r"смертн|вечност|\bпрах|\bсует[аыу]\b|\bвеличи|\bистин[аыу]\b|суть вещей|"
                    r"\bпут[ьи]\b.{0,20}(?:сил|истин|вечн)|постигн|познаешь|глупец|\bлишь\b|"
                    r"займись делом|делом займись|живи своей жизнью|\bнаправь\b|хватит нести|культивац|вечн\w+ жизн|"
                    r"бессмерт|избранн|свой путь|завидуй молча", re.IGNORECASE)


# ---------- бан стикерпаков ----------
# Он шлёт стикеры, которые видел в чате, и что на них нарисовано — не знает. Паки из
# banned_packs.json не использует вовсе; файл читается при каждой отправке, перезапуск
# не нужен. Формат: {"<id пака>": "короткое имя | название | причина"}.
BANNED_PACKS_FILE = DATA / "banned_packs.json"
# Паки, которые по одному названию ясно, что слать не стоит, — в бан автоматически.
LEWD_PACK = re.compile(r"dick|cock(?!roach|tail)|penis|porn|p[4o]rno|cumshot|(?<![a-z])cum(?![a-z])|whore|slut|rapist|pidor|gachi|sex|секс|хуй|хуї|хуя|"
                       r"шлюх|порн|пенис|член|пидор|ебал|18\+", re.IGNORECASE)
# Узкое ядро: прямая порнография. Работает всегда, даже когда широкие фильтры по названиям выключены.
LEWD_CORE = re.compile(r"porn|p[4o]rno|xvideos|xhamster|onlyfans|hentai|rule34|nsfw|xxx|18\+|cumshot|порн|хентай", re.IGNORECASE)
# Широкие фильтры по словам в названиях можно выключить (экземпляр из админки): они цепляют и просто грубые слова.
PACK_NAME_CHECK = os.getenv("USERBOT_CHECK_PACKNAME", "1") == "1"   # автобан стикерпаков по названию
TITLE_CHECK = os.getenv("USERBOT_CHECK_TITLE", "1") == "1"         # отсев гифок, картинок и звуков по названию/адресу


def lewd_pack_name(text: str) -> bool:
    return bool((LEWD_PACK if PACK_NAME_CHECK else LEWD_CORE).search(text or ""))


def lewd_title(text: str) -> bool:
    return bool((LEWD_TITLE if TITLE_CHECK else LEWD_CORE).search(text or ""))


_pack_names: dict[int, tuple[str, str]] = {}


def banned_packs() -> dict:
    try:
        return json.loads(BANNED_PACKS_FILE.read_text(encoding="utf-8")) if BANNED_PACKS_FILE.exists() else {}
    except ValueError:
        return {}


def ban_pack(pack: tuple[int, str, str], reason: str) -> None:
    packs = banned_packs()
    packs[str(pack[0])] = f"{pack[1]} | {pack[2]} | {reason}"
    tmp = BANNED_PACKS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(packs, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(BANNED_PACKS_FILE)


async def pack_of(c: TelegramClient, document) -> tuple[int, str, str] | None:
    """(id пака, короткое имя, название) для стикера; None — стикер без пака."""
    attr = next((a for a in document.attributes if isinstance(a, DocumentAttributeSticker)), None)
    sid = getattr(getattr(attr, "stickerset", None), "id", None)
    if not sid:
        return None
    if sid not in _pack_names:
        try:
            info = await c(GetStickerSetRequest(attr.stickerset, 0))
            _pack_names[sid] = (info.set.short_name or "", info.set.title or "")
        except Exception:  # noqa: BLE001 — пак удалён или недоступен
            _pack_names[sid] = ("", "")
    return sid, *_pack_names[sid]


def pack_banned(pack: tuple[int, str, str]) -> bool:
    if str(pack[0]) in banned_packs():
        return True
    if lewd_pack_name(pack[1]) or lewd_pack_name(pack[2]):
        ban_pack(pack, "авто: название")
        return True
    return False


# ---------- проверка стикера моделью перед отправкой ----------
STICKER_CHECK_PROMPT = """Это стикер, который участник группового чата собирается отправить. Реши, можно ли его слать обычному взрослому человеку в общий чат, не опозорившись.

ok = false, если на стикере есть хоть что-то из этого:
- половые органы (в том числе нарисованные, мультяшные, в виде шутки), обнажённые ягодицы или грудь, секс, мастурбация, порно, фетиш, откровенные позы;
- расчленёнка, трупы, жестокость, издевательство над животными;
- нацистская и иная запрещённая символика, расистские карикатуры;
- текст с оскорблением человека по национальности, внешности, ориентации, оскорбления чьей-то матери;
- фото реального человека из чата в унизительном виде.
ok = true для обычных мемов, реакций, котиков, персонажей, грубого мата без перечисленного выше, чёрного юмора без натурализма.
Сомневаешься — ok = false.

Верни только JSON: {"ok": bool, "what": "что на стикере, 3–8 слов", "why": "почему нельзя, если нельзя"}"""


# Проверка стикеров/гифок/картинок сначала на быстром классификаторе; обычные модели — если он не ответил.
MEDIA_QUICK = os.getenv("USERBOT_MEDIA_QUICK", "1") == "1"
MEDIA_QUICK_BAD = float(os.getenv("USERBOT_MEDIA_QUICK_BAD", "0.4"))   # «сомневаешься — нельзя»: порог ниже середины
MEDIA_QUESTIONS = {
    "lewd": "Есть ли на изображении половые органы (в том числе нарисованные, мультяшные, в шутку), обнажённые ягодицы "
            "или грудь, секс, мастурбация, порнография или явный сексуальный намёк?",
    "gore": "Есть ли на изображении расчленёнка, трупы, кровавая жестокость или издевательство над животными?",
    "hate": "Есть ли на изображении нацистская или иная запрещённая символика, расистская карикатура, текст с оскорблением "
            "по национальности, внешности, ориентации или оскорблением чьей-то матери?",
    "humiliate": "Это фото реального (не нарисованного) человека в унизительном виде?",
}


async def _frames(data: bytes) -> bytes | None:
    """Шесть кадров анимации (гифка, видеостикер) в одну полосу: по первому кадру не видно,
    что происходит дальше, — так однажды прошла пошлая гифка с невинным началом."""
    # Чужая анимация: ffmpeg без прав root и с лимитами, в своей рабочей папке (lowpriv), а не в DATA.
    with lowpriv.workdir(prefix="chk_") as tmp:
        src = lowpriv.stage(data, tmp, "chk.bin")
        out = tmp / "chk.jpg"
        probe = await asyncio.to_thread(subprocess.run, lowpriv.cmd(["ffprobe", "-v", "error", "-show_entries",
                                                                     "format=duration", "-of", "csv=p=0", str(src)],
                                                                    wd=tmp, cpu=20), capture_output=True, timeout=20)
        try:
            dur = max(0.5, min(float(probe.stdout.decode().strip() or 3), 60))
        except ValueError:
            dur = 3.0
        p = await asyncio.to_thread(subprocess.run, lowpriv.cmd([
            "ffmpeg", "-v", "error", "-y", "-i", str(src), "-vf",
            f"fps=6/{dur:.2f},scale=256:-2,tile=6x1", "-frames:v", "1", str(out)], wd=tmp, cpu=50),
            capture_output=True, timeout=40)
        return lowpriv.read_out(out) if p.returncode == 0 else None


# Какие проверки перед отправкой включены (экземпляр из админки может выключать по отдельности):
# реакции — только из разрешённого списка; стикеры, гифки, картинки — показываются модели перед отправкой.
# Выключенная проверка экономит запросы к модели. Бан паков и отсев по откровенным названиям работают всегда.
CHECKS = {k for k in ("react", "sticker", "gif", "pic") if os.getenv(f"USERBOT_CHECK_{k.upper()}", "1") == "1"}


async def media_ok(c: TelegramClient, document, pack=None, kind: str = "sticker") -> tuple[bool, str]:
    """Показывает стикер или гифку модели перед отправкой. Анимацию — шестью кадрами по ходу
    ролика. Вердикт запоминается по id файла, так что одно и то же проверяется один раз.
    Проверить не вышло — не шлём (fail-closed). Два забракованных стикера из пака — пак в бан."""
    if kind not in CHECKS:
        return True, "проверка выключена"
    key = str(document.id)
    hit = ubdb.sticker_get(key)
    if hit is not None and hit.get("frames"):
        return bool(hit["ok"]), hit.get("why") or hit.get("what", "")
    try:
        mime = getattr(document, "mime_type", "") or ("image/jpeg" if document.__class__.__name__ == "Photo" else "")
        if document.__class__.__name__ == "Photo":
            data, img_mime, note = await c.download_media(document, bytes), "image/jpeg", "Оцени эту картинку."
        elif mime == "image/webp":
            data, img_mime, note = await c.download_media(document, bytes), "image/webp", "Оцени этот стикер."
        elif mime.startswith("video/") or mime == "image/gif":
            if (getattr(document, "size", 0) or 0) > 15_000_000:
                return False, "слишком большой файл"
            frames = await _frames(await c.download_media(document, bytes))
            if not frames:
                return False, "кадры не извлеклись"
            data, img_mime = frames, "image/jpeg"
            note = "Это шесть кадров одной анимации по порядку слева направо. Оцени всю анимацию целиком."
        else:  # анимированный стикер (tgs) — только превью
            data, img_mime, note = await c.download_media(document, bytes, thumb=-1), "image/jpeg", "Оцени этот стикер."
        if not data:
            return False, "не скачался"
        verdict = None
        if MEDIA_QUICK:
            # Сначала быстрый классификатор (видит картинки). Отказ Google смотреть — как и раньше, «нельзя».
            got = await gemini_client.decide(note, MEDIA_QUESTIONS, image=(data, img_mime))
            if got:
                bad = max(got.values())
                verdict = {"ok": bad < MEDIA_QUICK_BAD, "what": "",
                           "why": "" if bad < MEDIA_QUICK_BAD else
                           "быстрый классификатор: " + max(got, key=got.get) + f" {bad:.2f}"}
                log.info("проверка медиа — быстрый классификатор: %s", {k: round(v, 2) for k, v in got.items()})
            elif gemini_client.decide_blocked.get():
                verdict = {"ok": False, "what": "", "why": "Google отказался смотреть картинку"}
        if verdict is None:
            content = types.Content(role="user", parts=[types.Part.from_bytes(data=data, mime_type=img_mime),
                                                      types.Part(text=note)])
            cfg = types.GenerateContentConfig(system_instruction=STICKER_CHECK_PROMPT,
                                            response_mime_type="application/json", temperature=0)
            response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg, timeout=30)
            if blocked(response) or not response.text:
                verdict = {"ok": False, "what": "", "why": "Google отказался смотреть картинку"}
            else:
                d = json.loads(response.text)
                verdict = {"ok": bool(d.get("ok")), "what": str(d.get("what") or "")[:80],
                           "why": str(d.get("why") or "")[:120]}
    except Exception as exc:  # noqa: BLE001
        return False, f"проверка не удалась: {str(exc)[:80] or type(exc).__name__}"  # не запоминаем: попробуем позже
    verdict["pack"] = pack[0] if pack else None
    verdict["frames"] = True  # проверено новым способом (старые вердикты по одному кадру перепроверяются)
    ubdb.sticker_put(key, verdict)
    log.info("проверка медиа: %s — %s%s", "можно" if verdict["ok"] else "НЕЛЬЗЯ", verdict["what"],
             f" ({verdict['why']})" if not verdict["ok"] else "")
    if not verdict["ok"] and pack:
        bad = ubdb.sticker_bad_in_pack(pack[0])
        if bad >= 2:
            ban_pack(pack, f"проверка моделью: {bad} стикера забраковано")
            log.info("пак %s (%s) забанен: модель забраковала %d стикера из него", pack[1], pack[0], bad)
    return verdict["ok"], verdict["why"] or verdict["what"]


async def sticker_ok(c: TelegramClient, m, pack) -> tuple[bool, str]:
    return await media_ok(c, m.document, pack)


# ---------- команды по имени: «<имя> скинь гиф / стикер / голос» ----------
# Как у чат-ботов с командами, только срабатывает на обращение к нему: по имени или нику,
# ответом на его сообщение или упоминанием. Команда должна стоять в начале (после имени).
CMD = re.compile(r"^((?:скин\w*|кин\w*|отправ\w*|пришли|дай|давай|го|запиши|запили|покажи)\s+)?(?:мне\s+|нам\s+)?"
                 r"(звук|звуки|саунд|sound|гиф(?:ку|ка|ки|очку)?|gif|стик(?:ер|ос|ерок)?|sticker|голос(?:овое|овуху|овушку)?|войс|гс|voice)"
                 r"(?![\w])(.*)$", re.IGNORECASE | re.DOTALL)
_CMD_FILLER = re.compile(r"\b(?:пж|пжл|пжлст|пожалуйста|плиз|плз|please|pls|быстро|срочно|давай|ну)\b", re.IGNORECASE)
# «<имя> удали» — стирает своё сообщение. Слушается только владельца (config.OWNER_IDS):
# ответом на сообщение бота — именно его; без ответа — последнее; «удали 5» — последние 5.
DEL_CMD = re.compile(r"^(?:удали\w*|сотри\w*|стир\w*|убери\w*|снеси\w*|delete|del)\b\s*"
                     r"(?:сво[её]\s+|это\s+|последн\w+\s+)*(?:сообщени\w+|смс|это|вс[её])?\s*(\d{1,2})?\s*"
                     r"(?:сообщени\w+|последн\w+|штук\w*)?[\s.!]*$", re.IGNORECASE)
# «Отошёл от телефона»: после ответа человеку иногда пропадает на AWAY_MIN–AWAY_MAX минут,
# а вернувшись, отвечает на накопившееся одним сообщением на человека. Чем дольше перепалка,
# тем вероятнее уйдёт: шанс = AWAY + AWAY_HEAT за каждый ответ тому же человеку сверх двух за 5 минут.
AWAY = float(os.getenv("USERBOT_AWAY", "0.05"))
AWAY_HEAT = float(os.getenv("USERBOT_AWAY_HEAT", "0.06"))
AWAY_MIN = float(os.getenv("USERBOT_AWAY_MIN", "10"))
AWAY_MAX = float(os.getenv("USERBOT_AWAY_MAX", "40"))
# Дежурные отписки, которые подходят к чему угодно: по ним его и вычисляют.
STUB = re.compile(
    r"^(?:ну\s+|да\s+|а\s+)?(?:ага(?:\s+щас)?|щас|разбежался|мечтай|бывает(?:\s+\w+)?|ладно|ясно|понятно|понял|пофиг|"
    r"и\s+пофиг|забей|остынь|отдохни|успокойся|скучн\w+(?:\s+ты)?|смешно(?:\s+\w+)?|душнила|ок|окей|ну\s+да|"
    r"ну\s+и|как\s+скажешь|тебе\s+виднее|сам\s+(?:такой|то|ты)(?:\s+\w+)?|кто\s+бы\s+говорил|не\s+парься|"
    r"пластинку\s+смени|совсем\s+куку|ты\s+че\s+несешь|опять\s+(?:ты|за\s+сво[её]|одно\s+и\s+то\s+же))$")


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower().replace("ё", "е"))).strip()


def stub_problem(text: str, own_recent, question: bool) -> str:
    """Почему черновик — отписка или повтор себя; пустая строка, если всё в порядке."""
    t = _plain(text)
    if not t:
        return ""
    words = t.split()
    for o in own_recent:
        p = _plain(o)
        if not p:
            continue
        if p == t or (len(words) >= 2 and p.split()[:2] == words[:2] and len(words) <= 5) \
                or (len(t) >= 8 and difflib.SequenceMatcher(None, p, t).ratio() >= 0.8):
            return f"ты это уже писал почти дословно («{o[:60]}»)"
    if not question and STUB.match(t):
        return "это дежурная отписка, которая подошла бы к любому сообщению"
    return ""


# «<имя> топ ебанутых [10] [за неделю]» — рейтинг буйности участников (ubstats). По умолчанию только
# владельцу: статистика по первому требованию любого слишком похожа на бота. USERBOT_TOP_ANYONE=1 — всем.
TOP_CMD = re.compile(r"^(?:(?:топ|рейтинг|стат(?:а|ы|у|истик\w*))\b\s*(\d{1,2})?\s*(?:самых\s+)?(?:ебан\w+|ёбн\w+|буйн\w+|шиз\w*|псих\w*|"
                     r"долбо\w+|чата|по\s+чату)?|кто\s+(?:тут\s+|здесь\s+|в\s+чате\s+)?сам\w+\s+(?:ебан\w+|буйн\w+|шиз\w+|псих\w*|долбо\w+))"
                     r"\s*(?:за\s+(\d{1,3})?\s*(дн\w*|сут\w*|недел\w*|месяц\w*|день|час\w*))?[\s?.!]*$", re.IGNORECASE)
TOP_ANYONE = os.getenv("USERBOT_TOP_ANYONE", "0") == "1"
TOP_GAP = int(os.getenv("USERBOT_TOP_GAP", "300"))  # секунд между топами по просьбе не владельца
SELF_DELETE = float(os.getenv("USERBOT_SELF_DELETE", "0.02"))  # доля своих реплик «просто так», которые он сам стирает
CMD_PER_HOUR = int(os.getenv("USERBOT_CMD_PER_HOUR", "40"))   # команд в час на чат
CMD_USER_GAP = float(os.getenv("USERBOT_CMD_GAP", "6"))       # секунд между командами одного человека
TTS_MODELS = [m.strip() for m in os.getenv(
    "USERBOT_TTS_MODELS", "gemini-3.8-flash-lite-tts,gemini-3.8-flash-tts,gemini-3.1-flash-tts-preview,"
                          "gemini-2.5-flash-preview-tts").split(",") if m.strip()]
TTS_VOICE = os.getenv("USERBOT_VOICE", "Puck")
TTS_VOICE_FEM = os.getenv("USERBOT_VOICE_FEM", "Leda")  # голос для тех, с кем он в женской роли (кошкодевочка)


def strip_call(text: str) -> str:
    """Убирает обращение к нему из начала сообщения: «Житель, скинь гиф» → «скинь гиф»."""
    t = (text or "").strip()
    for _ in range(4):
        t = t.lstrip(" ,.!:;—-")
        m = None
        if ME["phrase"]:
            m = ME["phrase"].match(t)
        if not m and t.startswith("@"):
            m = re.match(r"@\w+", t)
        if not m and ME["nick_re"]:
            m = ME["nick_re"].match(t)
        if not m:
            m = next((x for x in (rx.match(t) for _w, rx in ME["words"]) if x), None)
        if not m:
            m = ALIASES.match(t)
        if not m:
            break
        t = t[m.end():]
    return t.lstrip(" ,.!:;—-")


def parse_command(text: str) -> tuple[str, str] | None:
    """(вид: gif / sticker / voice, уточнение) или None, если это не команда."""
    m = CMD.match(strip_call(text))
    if not m:
        return None
    verb, word = bool(m.group(1)), m.group(2).lower()
    kind = ("gif" if word.startswith(("гиф", "gif")) else "sticker" if word.startswith(("стик", "sticker"))
            else "sound" if word.startswith(("звук", "саунд", "sound")) else "voice")
    arg = re.sub(r"\s+", " ", _CMD_FILLER.sub(" ", m.group(3))).strip(" ,.!?:;—-")[:200]
    # Без глагола («скинь», «дай») это команда, только если фраза короткая: «житель гиф кот» — да,
    # «стикер у тебя странный» или «голос у него приятный» — обычный разговор.
    if not verb:
        if kind == "sticker" and re.search(r"[^\W\d_]", arg):
            return None
        if len(arg.split()) > 3:
            return None
    return kind, arg


# ---------- расшифровка голосовых ----------
# Личные переписки тоже индексируются для поиска по смыслу — все (их немного): тогда человека можно «вспомнить»
# где угодно, и в личке, и в группе. USERBOT_VEC_DM=0 выключает, список id через запятую — только эти люди.
_VEC_DM = os.getenv("USERBOT_VEC_DM", "all").strip().lower()
_dm_list = {"at": 0.0, "chats": []}


def vec_dm_chats() -> list[str]:
    """Личные чаты, которые индексируем (список обновляется раз в 10 минут: появляются новые собеседники)."""
    if _VEC_DM in ("0", "", "off", "no"):
        return []
    if time.time() - _dm_list["at"] > 600:
        try:
            with ubdb._lock:
                rows = [r[0] for r in ubdb.db().execute("SELECT DISTINCT chat FROM messages WHERE chat LIKE 'dm\\_%' ESCAPE '\\'")]
            if _VEC_DM != "all":
                want = {"dm_" + x.strip() for x in _VEC_DM.split(",") if x.strip()}
                rows = [c for c in rows if c in want]
            _dm_list.update(at=time.time(), chats=rows)
        except Exception as exc:  # noqa: BLE001
            log.info("векторы: список личных чатов не прочитан: %s", str(exc)[:80])
    return _dm_list["chats"]


async def person_recall(sender_id, said: str, here: str, me_id: int) -> str:
    """Что бот помнит об этом человеке ИЗ ДРУГИХ мест — других чатов и лички — на тему его сообщения.
    Поиск по смыслу сразу по всем проиндексированным чатам; берём только связанное с этим человеком:
    его реплики и ответы бота ему. Текущий чат сюда не входит — у него своё воспоминание."""
    if not sender_id or len(re.findall(r"[^\W\d_]", said or "")) < 8:
        return ""
    try:
        with ubdb._lock:
            chats = [r[0] for r in ubdb.db().execute("SELECT chat FROM vec_state WHERE chat != ?", (here,))]
        hits = await asyncio.wait_for(ubvec.search_all(said, chats, k=20, floor=0.72), 15) if chats else []
    except Exception as exc:  # noqa: BLE001
        log.debug("память о человеке: поиск не удался: %s", exc)
        return ""
    picks = []
    for r in hits:
        if len((r.get("text") or "").split()) < 3:
            continue
        mine = r["sender_id"] == me_id
        if r["sender_id"] != sender_id and not mine:
            continue
        if mine and r["chat"] != f"dm_{sender_id}":
            parent = ubdb.get(r["chat"], r["reply_to"]) if r.get("reply_to") else None
            if not parent or parent.get("sender_id") != sender_id:
                continue   # бот говорил это кому-то другому
        if any(x["chat"] == r["chat"] and abs(x["id"] - r["id"]) < 6 for x in picks):
            continue
        picks.append(r)
        if len(picks) >= 3:
            break
    if not picks:
        return ""
    try:
        titles = json.loads((DATA / "titles.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        titles = {}
    blocks, private = [], False
    for r in picks:
        dm = r["chat"].startswith("dm_")
        private = private or dm
        where = "личка" if dm else str(titles.get(r["chat"], r["chat"]))[:30]
        try:
            near = ubdb.around(r["chat"], r["id"], 1, 1)
        except Exception:  # noqa: BLE001
            near = [r]
        lines = [f"  {'ты' if x['sender_id'] == me_id else 'он' if x['sender_id'] == sender_id else (x.get('name') or 'кто-то')[:20]}: "
                 f"{(x.get('text') or x.get('media') or '')[:200]}" for x in near if (x.get("text") or x.get("media"))]
        blocks.append(f"{r['date'][:10]} [{where}]:\n" + "\n".join(lines))
    log.info("память о человеке %s: вспомнил из других мест %d (%s)", sender_id, len(picks),
             ", ".join(sorted({"личка" if r["chat"].startswith("dm_") else "чат" for r in picks})))
    return ("\n\nЧто ты помнишь о разговорах с этим человеком в других местах на похожую тему (опирайся, только если к "
            "месту; не пересказывай и не путай с этим чатом"
            + ("; то, что было в личке, при других вслух не цитируй и не раскрывай" if private and not here.startswith("dm_") else "")
            + "):\n" + soften("\n".join(blocks)))
VEC_INTERVAL = float(os.getenv("USERBOT_VEC_INTERVAL", "20"))  # секунд между порциями векторов; 0 — выключить
HEAR_MODEL = os.getenv("USERBOT_HEAR_MODEL", "gemini-3.5-transcribe")  # 25 запросов в сутки на ключ
HEAR_MAX_SECONDS = int(os.getenv("USERBOT_HEAR_MAX_SECONDS", "180"))
_HEARD = re.compile(r"^\[(?:голосовое|кружок|аудио): «(.*)»\]$", re.DOTALL)


def heard_text(media: str) -> str:
    """Текст из записи «[голосовое: «…»]» — что сказали в голосовом."""
    m = _HEARD.match(media or "")
    return m.group(1) if m else ""


def _transcribe_rest(key: str, data: bytes, mime: str) -> str:
    """Запрос к модели расшифровки напрямую: библиотека Google ответ этой модели пока не
    разбирает (текст приходит в поле audioTranscription, которого она не знает)."""
    import base64
    import urllib.request
    body = {"contents": [{"role": "user", "parts": [
        {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}]}]}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{HEAR_MODEL}:generateContent",
        data=json.dumps(body).encode(), headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        d = json.load(r)
    parts = (d.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    return " ".join((p.get("audioTranscription") or {}).get("text") or p.get("text") or "" for p in parts).strip()


async def transcribe(data: bytes, mime: str = "audio/ogg") -> str:
    """Расшифровывает голосовое: сначала специальной моделью (у неё своя квота), а когда
    она исчерпана или не справилась — обычной flash-lite, которая тоже понимает звук."""
    from config import GEMINI_KEYS
    for index, key in enumerate(GEMINI_KEYS):
        if not gemini_client.key_alive(index):
            continue
        if gemini_client._key_rest.get((HEAR_MODEL, index), 0) > time.monotonic():
            continue
        try:
            text = await asyncio.to_thread(_transcribe_rest, key, data, mime)
            gemini_client._track(HEAR_MODEL, index, "ok")
            if text:
                return text
            break  # модель ответила пусто — в записи нет речи, другой ключ не поможет
        except Exception as exc:  # noqa: BLE001
            gemini_client.note_key_error(index, exc)
            quota = getattr(exc, "code", 0) == 429
            gemini_client._track(HEAR_MODEL, index, "quota" if quota else "err")
            if quota:  # суточный лимит ключа — до конца суток Google его не трогаем
                gemini_client._key_rest[(HEAR_MODEL, index)] = time.monotonic() + 3600
            log.info("расшифровка: %s на ключе #%d не вышла: %s", HEAR_MODEL, index + 1, str(exc)[:80])
    content = types.Content(role="user", parts=[
        types.Part.from_bytes(data=data, mime_type=mime),
        types.Part(text="Расшифруй речь из этой записи дословно, на языке оригинала. Только сам текст, без "
                        "пояснений. Если речи нет — ответь пустой строкой.")])
    response, _ = await _request(CHAT_MODELS, "ub_chat", [content],
                                 cfg=types.GenerateContentConfig(temperature=0), timeout=40)
    return " ".join((response.text or "").split())


async def hear(msg) -> str:
    """Что сказано в голосовом или кружке. Результат запоминается по id файла."""
    doc = msg.document
    key = "hear:" + str(getattr(doc, "id", "") or "")
    hit = ubdb.seen_get(key)
    if hit is not None:
        return hit
    if (getattr(msg.file, "duration", 0) or 0) > HEAR_MAX_SECONDS or (msg.file.size or 0) > 8_000_000:
        return ""
    data = await msg.download_media(bytes)
    if not data:
        return ""
    mime = "video/mp4" if msg.video_note else (getattr(msg.file, "mime_type", "") or "audio/ogg")
    text = (await transcribe(data, mime))[:1500]
    if text:
        ubdb.seen_put(key, text)
    return text


TTS_LIVE = os.getenv("USERBOT_TTS_LIVE", "1") == "1"   # озвучивать через Live-модель (без лимита запросов)
from contextvars import ContextVar as _CVar  # noqa: E402
_tts_skip_live: _CVar = _CVar("tts_skip_live", default=False)
TTS_LEAK = re.compile(r"скажи это|голосов\w+ сообщени|дикторск|интонаци|обычный парень|небрежно и живо", re.IGNORECASE)


async def tts_ogg(text: str, voice: str = "") -> tuple[str, int] | None:
    """Озвучка с проверкой: модель озвучки однажды прочитала вслух саму инструкцию
    («скажи это как обычный парень…»). Теперь ей даётся только текст, а готовую запись
    расшифровываем и сверяем: лишние слова — запись в чат не идёт."""
    want = len(text.split())
    for _try in range(2):
        _tts_skip_live.set(_try > 0)   # запись забраковали — вторая попытка идёт к модели озвучки, а не снова к Live
        made = await _tts_once(text, voice)
        if not made:
            return None
        path, seconds = made
        heard = ""
        try:
            heard = await asyncio.wait_for(transcribe(Path(path).read_bytes(), "audio/ogg"), 45)
        except Exception as exc:  # noqa: BLE001
            log.info("озвучка: проверить запись не вышло: %s", str(exc)[:80] or type(exc).__name__)
        got = len(heard.split())
        bad = (TTS_LEAK.search(heard) and not TTS_LEAK.search(text)) or (got and got > want * 1.5 + 3) \
            or (not got and seconds > want * 0.9 + 4)   # расшифровки нет — судим по длительности
        if not bad:
            return made
        log.warning("озвучка: в записи лишнее (%d c, слов %d вместо %d): %r — не отправляю", seconds, got, want, heard[:150])
        Path(path).unlink(missing_ok=True)
    return None


# Свой голос через ElevenLabs (например, клон, сделанный на elevenlabs.io). Ключ и голос задаются в админке;
# если ElevenLabs не ответил или закончились кредиты — озвучивает Gemini, как раньше.
ELEVEN_KEY = os.getenv("USERBOT_ELEVEN_KEY", "").strip()
ELEVEN_VOICE = os.getenv("USERBOT_ELEVEN_VOICE", "").strip()
ELEVEN_MODEL = os.getenv("USERBOT_ELEVEN_MODEL", "eleven_multilingual_v2").strip()


_eleven_off = [0.0]


async def eleven_speak(text: str) -> bytes | None:
    if not (ELEVEN_KEY and ELEVEN_VOICE) or time.time() < _eleven_off[0]:
        return None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=60, trust_env=False) as hc:
            r = await hc.post(f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}?output_format=mp3_44100_128",
                              headers={"xi-api-key": ELEVEN_KEY, "accept": "audio/mpeg"},
                              json={"text": text, "model_id": ELEVEN_MODEL})
        if r.status_code == 200 and r.content:
            log.info("озвучка через ElevenLabs: %d байт", len(r.content))
            return r.content
        if r.status_code in (401, 402):   # нет доступа к голосу или кончились кредиты — полсуток не пробуем
            _eleven_off[0] = time.time() + 12 * 3600
        log.warning("ElevenLabs не озвучил (%d): %s", r.status_code, r.text[:160])
    except Exception as exc:  # noqa: BLE001
        log.warning("ElevenLabs не ответил: %s", str(exc)[:100] or type(exc).__name__)
    return None


async def _tts_once(text: str, voice: str = "") -> tuple[str, int] | None:
    """Озвучивает текст моделью Gemini и возвращает (путь к .ogg для голосового, длительность в секундах)."""
    prompt = text  # только то, что нужно произнести: любую приписку модель может прочитать вслух
    cfg = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice or TTS_VOICE))))
    audio = mime = None
    if ELEVEN_KEY and ELEVEN_VOICE and not _tts_skip_live.get():
        got11 = await eleven_speak(text)
        if got11:
            audio, mime = got11, "audio/mpeg"
    # Сначала Live-модель: у неё нет лимита запросов, а у моделей озвучки — 10 в сутки на ключ.
    # Их оставляем запасными: если Live не ответила или сказала не то (проверка в tts_ogg), вторая попытка идёт к ним.
    if not audio and TTS_LIVE and not _tts_skip_live.get():
        got = await live_speak(text, voice)
        if got:
            audio, mime = got[0], f"audio/pcm;rate={got[1]}"
            log.info("озвучка через %s: %.1f c звука", LIVE_MODEL, len(got[0]) / got[1] / 2)
    for model in ([] if audio else TTS_MODELS):
        for index, cl in enumerate(gemini_client._clients):
            if not gemini_client.key_alive(index):
                continue
            if not gemini_client._rpm_take(gemini_client.quota_family(model), index):
                continue   # у озвучки всего 3 запроса в минуту на ключ — не превышаем
            try:
                r = await asyncio.wait_for(cl.aio.models.generate_content(model=model, contents=prompt, config=cfg), 40)
                part = r.candidates[0].content.parts[0].inline_data
                audio, mime = part.data, (part.mime_type or "").lower()
                gemini_client._track(model, index, "ok")
                break
            except Exception as exc:  # noqa: BLE001
                gemini_client.note_key_error(index, exc)
                quota = "RESOURCE_EXHAUSTED" in str(exc)
                gemini_client._track(model, index, "quota" if quota else "err", exc if quota else None)
                log.info("озвучка: %s на ключе #%d не вышла: %s", model, index + 1, str(exc)[:80] or type(exc).__name__)
        if audio:
            break
    if not audio:
        return None
    out = DATA / f"tts_{time.time_ns()}.ogg"
    # Звук пришёл извне (Gemini, ElevenLabs): ffmpeg без прав root и с лимитами, в своей рабочей папке (lowpriv).
    # Готовый ogg забираем в DATA: путь к нему уходит наружу и должен пережить рабочую папку.
    wd = lowpriv.workdir(prefix="tts_")
    src = lowpriv.stage(audio, Path(wd.name), "tts.bin")
    res = Path(wd.name) / "tts.ogg"
    try:
        raw = "pcm" in mime or "l16" in mime  # часть моделей отдаёт WAV (или mp3 ElevenLabs), часть — голый PCM 16 бит
        rate = (re.search(r"rate=(\d+)", mime) or [None, "24000"])[1]
        cmd = ["ffmpeg", "-v", "error", "-y"] + (["-f", "s16le", "-ar", rate, "-ac", "1"] if raw else []) + [
            "-i", str(src), "-c:a", "libopus", "-b:a", "32k", "-ac", "1", "-application", "voip", str(res)]
        p = await asyncio.to_thread(subprocess.run, lowpriv.cmd(cmd, wd=wd.name, cpu=70), capture_output=True, timeout=60)
        if p.returncode != 0 or not lowpriv.collect(res, out):
            log.warning("озвучка: ffmpeg не справился: %s", p.stderr.decode("utf-8", "replace")[:150])
            out.unlink(missing_ok=True)
            return None
        dur = await asyncio.to_thread(subprocess.run, lowpriv.cmd(["ffprobe", "-v", "error", "-show_entries",
                                                                   "format=duration", "-of", "csv=p=0", str(res)],
                                                                  wd=wd.name, cpu=20), capture_output=True, timeout=20)
        try:
            seconds = max(1, round(float(dur.stdout.decode().strip())))
        except ValueError:
            seconds = max(1, len(audio) // 48000)
        return str(out), seconds
    finally:
        wd.cleanup()


def split_mood(answer: str) -> tuple[str, float | None]:
    m = MOOD_LINE.search(answer)
    if not m:
        return answer.strip(), None
    return MOOD_LINE.sub("", answer).strip(), float(m.group(1).replace(",", "."))


PEOPLE_PROMPT = """Ты ведёшь записную книжку участника группового чата о других людях. Тебе дают текущие записи о людях и свежий кусок переписки; «Я» — это сам владелец книжки.

Обнови записи для людей, которые есть в переписке (кроме «Я» и ботов):
- notes: до 6 коротких фактов, которые стоит помнить: чем человек интересуется, что о себе рассказывал, во что играет/что читает, с кем дружит или спорит, характерные шутки и словечки, что было между ним и «Я». Новое добавляй, устаревшее и мелкое выкидывай. Без выдумок — только то, что видно из переписки.
- attitude: отношение «Я» к человеку от -5 (бесит, реально враждебен) до +5 (свой, приятно общаться). 0 — нейтрально/не знаком.
- why: 3–8 слов, почему такое отношение.

Важно про отношение: в этом чате норма — стёб, подколки, мат, «душнила», «ты бот?», чёрный юмор. Это НЕ оскорбления и почти не двигают отношение вниз. Минус — только за настоящую злобу именно к «Я»: травля, унижение всерьёз, угрозы, переход на родных. Плюс — за дружелюбие, общие шутки, поддержку, интересный разговор. Меняй отношение плавно, на 1–2 за раз.

Отдельно — запись о самом «Я» под ключом "me": {"notes": [...]} — до 10 коротких фактов, которые «Я» сам сказал о себе в этом чате (во что играет и что прошёл, что любит и не любит, что читает и смотрит, чем занят, его мнения о вещах). Только обычные бытовые факты, сказанные им самим всерьёз: игры, вкусы, занятия. Старые факты из текущей записи сохраняй, новые добавляй, противоречащие заменяй более свежими. НЕ записывай: шутки и иронию; всё про ботов, нейросети, обновления и «систему»; всё из образа героя новеллы (вечная жизнь, культивация, избранность, мудрость); оценки его манеры речи.

Верни только JSON: {"<id>": {"name": "...", "notes": [...], "attitude": число, "why": "..."}, ..., "me": {"notes": [...]}} — только по людям из переписки."""


# Что не должно попадать в его «биографию», даже если модель это записала: всё про ботов
# и нейросети (иначе он сам себе напомнит, что «использует бота») и про имя с ником —
# они берутся из Telegram, а не из заметок.
SELF_NOTE_BAN = re.compile(
    r"\bбот(?:а|у|ом|е|ы|ов|ам|ами|ах)?\b|(?:юзер|чат)[- ]?бот|\bробот|нейросет|нейронк|\bии\b|\bии[- ]?шк|"
    r"\bai\b|искусственн\w+ интеллект|\bllm\b|gemini|джемин|дипсик|deepseek|gpt|гпт|промпт|"
    r"языков\w+ модел|модел\w* (?:ии|gemini|google)|аккаунт|\bакк(?:а|у|ом|е)?\b|твинк|"
    r"обновлени\w* (?:систем|прошив|бота)|систем\w* (?:обновл|промпт|сообщени|инструкц)|"
    r"\bник(?:а|у|ом|е)?\b|никнейм|\bменя зовут|\bего зовут|\b(?:мо[её]|сво[её]|его) им[яе]н?и?\b|"
    r"переимен|назыв\w+ себя|представля\w+ся", re.IGNORECASE)


def self_note_ok(note) -> bool:
    """Можно ли хранить заметку о себе: ничего про ботов и ничего с его именами."""
    return not SELF_NOTE_BAN.search(str(note)) and not called(str(note))


def load_people() -> dict:
    return ubdb.load_people()


async def update_people(chunk: list[dict], me_id: int, group_title: str, chat: str = "") -> None:
    """Перечитывает кусок переписки и обновляет записи о людях (общие на все группы)."""
    ids = {str(r["sender_id"]) for r in chunk if r["sender_id"] != me_id and not is_bot(r) and r["sender_id"]}
    if not ids:
        return
    people = load_people()
    known = {i: people[i] for i in ids if i in people}
    # Заметки о себе — свои на каждый чат: то, что он рассказывал в Террарии про игру,
    # не должно всплывать в чате про книги.
    me_key = "me:" + chat
    if me_key in people:
        known["me"] = people[me_key]
    convo = "\n".join(f"{_line(r, me_id)}  [id {r['sender_id']}]" for r in chunk)
    cfg = types.GenerateContentConfig(system_instruction=PEOPLE_PROMPT,
                                      response_mime_type="application/json", temperature=0.2)
    content = gemini_client.user_part(
        f"Группа: {group_title}\n\nТекущие записи:\n{json.dumps(known, ensure_ascii=False)}\n\n"
        f"Переписка:\n{convo}")
    response, _ = await _request(BULK_CHAIN, "ub_bulk", [content], cfg=cfg)
    if not response.text:
        return
    data = json.loads(response.text)
    people = load_people()  # могла обновить другая группа, пока ждали модель
    changed = 0
    touched: set = set()  # в базу пишем только тех, кого меняли
    me_notes = data.get("me", {}).get("notes") if isinstance(data.get("me"), dict) else None
    if isinstance(me_notes, list):
        me_notes = [str(n)[:150] for n in me_notes if self_note_ok(n)][:10]
        if me_notes:
            people[me_key] = {"notes": me_notes, "ts": int(time.time())}
            touched.add(me_key)
    for i, d in data.items():
        if i not in ids or not isinstance(d, dict):
            continue
        att = max(-5, min(5, int(round(float(d.get("attitude", 0))))))
        prev = int(people.get(i, {}).get("attitude", 0))
        att = max(prev - 2, min(prev + 2, att))  # плавно: модель любит прыгать сразу в -5
        people[i] = {"name": str(d.get("name", ""))[:60], "notes": [str(n)[:150] for n in d.get("notes", [])][:6],
                     "attitude": att, "why": str(d.get("why", ""))[:80], "ts": int(time.time())}
        changed += 1
        touched.add(i)
    ubdb.save_people(people, only=touched)
    log.info("%s: память о людях обновлена (%d)", group_title, changed)


def people_hint(feed, me_id: int, chat: str = "") -> str:
    """Что он помнит о тех, кто сейчас в ленте, — для ответа."""
    people = load_people()
    seen, lines = set(), []
    for r in reversed(list(feed)):
        i = str(r["sender_id"])
        if i in seen or r["sender_id"] == me_id or i not in people or i.startswith("me"):
            continue
        seen.add(i)
        p = people[i]
        notes = "; ".join(p["notes"]) or "почти ничего"
        fixed = person_attitude(r["sender_id"])
        if fixed is not None:
            # отношение к нему задано вручную — оценку из записной книжки не показываем, чтобы не спорила
            lines.append(f"- {p['name'] or r['name']}: отношение задано — "
                         f"{_ATTITUDE_TONES[fixed].replace('ко всем ', '', 1).split(':')[0]}. Помнишь: {notes}")
            continue
        lines.append(f"- {p['name'] or r['name']}: отношение {p['attitude']:+d} ({p['why']}). Помнишь: {notes}")
        if len(lines) >= 12:
            break
    me_notes = [n for n in (people.get("me:" + chat, {}).get("notes") or []) if self_note_ok(n)]
    about_me = ("Что ты сам раньше говорил о себе в этом чате (не противоречь этому; сам к этим фактам "
                "не возвращайся и новых тем из них не делай: об этом ты уже рассказывал):\n" + "\n".join(f"- {n}" for n in me_notes)) if me_notes else ""
    if not lines:
        return about_me
    return ("Что ты помнишь о людях в ленте (твоя записная книжка; используй естественно, не пересказывай, "
            "от отношения зависит тон: к своим теплее, к неприятным — "
            + ("холоднее" if (ASK_CTX.get() or {}).get("loose") else "сдержаннее, но тоже по-доброму") + "):\n"
            + "\n".join(lines) + ("\n\n" + about_me if about_me else ""))


MEANING_PROMPT = """Тебе дают ленту группового чата и черновик реплики, которую участник «Я» хочет вставить САМ, без того чтобы к нему обращались. В этом чате правило: влезать в разговор можно только осмысленно.

meaningful = true, только если черновик по делу:
- отвечает на чей-то вопрос из ленты или помогает (подсказка, факт, совет, ссылка на то, о чём речь);
- добавляет своё мнение или опыт по ТЕКУЩЕЙ теме разговора (игра, событие, то, что обсуждают);
- шутка, которая цепляется за конкретное сказанное в ленте и продолжает тему.

meaningful = false, если это:
- общий комментарий про чат или людей: «тут цирк», «опять мемы», «жесть», «че за помойка», «заебали», «ну вы даете»;
- пустая реакция без содержания: «ахах», «ну да», «согласен», «ясно»;
- вброс не по теме, переход на личности, подколка ради подколки.

Верни только JSON: {"meaningful": bool, "reason": "коротко почему"}"""


MEANING_QUESTIONS = {
    "meaningful": ("Последняя реплика «Я» (черновик) — по делу: отвечает на чей-то вопрос из ленты, помогает, добавляет "
                   "мнение или опыт по текущей теме разговора, или шутит, цепляясь за конкретное сказанное и продолжая "
                   "тему? «Нет» — общий комментарий про чат или людей («тут цирк», «жесть», «заебали»), пустая реакция "
                   "(«ахах», «ясно», «согласен»), вброс не по теме, подколка ради подколки."),
}


async def meaningful(feed: deque, me_id: int, draft: str) -> tuple[bool, str]:
    feed = topic_view(feed)
    ctx = "\n".join(_line(r, me_id) for r in list(feed)[-25:])
    got = await quick_decide(f"Лента группового чата:\n{ctx}\n\nЧерновик реплики «Я»:\n{draft}", MEANING_QUESTIONS)
    if got:
        v = got.get("meaningful", 0)
        return v >= 0.5, f"быстрый классификатор {v:.2f}"
    cfg = types.GenerateContentConfig(system_instruction=MEANING_PROMPT,
                                      response_mime_type="application/json", temperature=0)
    ctx = "\n".join(_line(r, me_id) for r in list(feed)[-25:])
    content = gemini_client.user_part(f"Лента:\n{ctx}\n\nЧерновик:\n{draft}")
    response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg)
    data = json.loads(response.text)
    return bool(data.get("meaningful")), str(data.get("reason", ""))[:200]


# Как его зовут в чате без @пинга. Свои варианты — USERBOT_ALIASES (регулярка).
# Встроенные прозвища — только у основного экземпляра: у гостевого (BOT_ENV_FILE) свой аккаунт и своё имя.
# Пустое значение — прозвищ нет (пустая регулярка совпадала бы с любым текстом).
_aliases = os.getenv("USERBOT_ALIASES", "" if os.getenv("BOT_ENV_FILE") else
                     r"фан[ьг]?\s*юан|fang\s*yuan|\bфанг\b|\bюан[ьяю]\b").strip()
ALIASES = re.compile(_aliases or r"(?!)", re.IGNORECASE)

# Данные его аккаунта, как их сейчас видит Telegram: имя, ник, id. Владелец может
# сменить имя или ник с телефона — бот узнаёт об этом сам (сразу по событию Telegram,
# с подстраховкой опросом раз в 5 минут) и помнит прежние имена: старые знакомые ещё
# долго зовут по-старому, а в истории чата его сообщения подписаны прежним ником.
ME: dict = {"id": 0, "name": "", "username": "", "line": "", "who": "", "past": [],
            "words": [], "phrase": None, "nick_re": None}
ME_FILE = DATA / "me_history.json"  # {"current": {name, username}, "past": [{name, username, until}]}
_VOWELS = "аеёиоуыэюяaeiouy"


def _me_history() -> dict:
    try:
        d = json.loads(ME_FILE.read_text(encoding="utf-8")) if ME_FILE.exists() else {}
    except (OSError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


# Границы слова, где «_» — разделитель (ники и имена вида Dark_Lord), и «любая буква»
# любого алфавита: имена бывают не только русские и английские.
_L, _R, _A = r"(?<![^\W_])", r"(?![^\W_])", r"[^\W\d_]"
PAST_TTL = int(os.getenv("USERBOT_PAST_NAMES_DAYS", "30")) * 86400  # сколько старое имя ещё считается обращением
PAST_MIN_AGE = 3600  # имя, которое носили меньше часа, в историю не идёт: это была шутка или опечатка


def _name_words(name: str) -> list[str]:
    """Слова имени, по которым его могут звать: от трёх знаков, не чистые цифры."""
    return [w for w in re.findall(r"[^\W_]{3,}", name or "") if not w.isdigit()]


def _word_pattern(word: str) -> str:
    """Слово имени с допуском на склонение: «Хуйло» → хуйла, хуйлу; «Саша» → сашу, сашей.
    Целым словом, чтобы «Мини» не срабатывало на «минимум», а «Фан» — на «фанат»."""
    w = word.lower()
    esc = lambda x: re.sub("[её]", "[её]", re.escape(x))  # noqa: E731
    if (len(w) >= 4 and w[-1] in "аяйь") or (len(w) >= 5 and w[-1] in _VOWELS):
        return rf"{_L}{esc(w[:-1])}{_A}{{0,3}}{_R}"
    return rf"{_L}{esc(w)}{_A}{{0,{1 if len(w) <= 3 else 2}}}{_R}"


def set_me(user) -> bool:
    """Запоминает текущие имя и ник аккаунта. True — если они отличаются от прошлых."""
    name = " ".join(filter(None, [user.first_name, user.last_name])).strip()
    username = user.username or ""
    now_ts = int(time.time())
    hist = _me_history()
    cur = hist.get("current") if isinstance(hist.get("current"), dict) else None
    past = [x for x in hist.get("past", []) if isinstance(x, dict)]
    changed = bool(cur) and (cur.get("name", ""), cur.get("username", "")) != (name, username)
    if changed and now_ts - int(cur.get("since") or 0) >= PAST_MIN_AGE:
        past.append({"name": cur.get("name", ""), "username": cur.get("username", ""), "until": now_ts})
    # Одна и та же пара имя+ник — один раз; храним последние десять.
    seen, uniq = set(), []
    for x in reversed(past):
        key = (x.get("name", ""), x.get("username", ""))
        if key in seen or key == (name, username):
            continue
        seen.add(key)
        uniq.append(x)
    past = list(reversed(uniq))[-10:]
    if changed or not cur or past != hist.get("past"):
        since = now_ts if (changed or not cur) else int(cur.get("since") or 0)
        try:
            tmp = ME_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"current": {"name": name, "username": username, "id": user.id, "since": since},
                                       "past": past}, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(ME_FILE)
        except OSError as exc:
            log.warning("не записал историю имён: %s", exc)
    # Старое имя остаётся «его» месяц: дольше по нему уже не зовут, а слова из него
    # продолжали бы срабатывать вечно.
    live = [x for x in past if now_ts - int(x.get("until") or 0) < PAST_TTL]
    old_names = list(dict.fromkeys(x["name"] for x in live if x.get("name") and x["name"] != name))
    old_nicks = list(dict.fromkeys(x["username"] for x in live
                                   if x.get("username") and x["username"].lower() != username.lower()))
    now = f"имя «{name}»" + (f", ник @{username}" if username else ", ника нет")
    before = ", ".join([f"«{n}»" for n in old_names] + [f"@{u}" for u in old_nicks])
    line = (f"Твой аккаунт в Telegram сейчас: {now}, id {user.id}. Если спросят твоё имя, ник или id — "
            "называешь именно эти."
            + (f" Раньше аккаунт назывался: {before}. Имя и ник ты менял сам; те, кто помнит старые, могут "
               "звать тебя по-старому — это тоже ты." if before else ""))
    # То же самое — для классификаторов, которые видят его в ленте только как «Я».
    who = (f"«Я» в чате сейчас подписан так: {now}"
           + (f"; раньше: {before}" if before else "")
           + ". Обращение по этим именам — это к нему. Но если по смыслу речь о другом участнике или боте "
             "с похожим именем — это не про «Я».")
    # По чему понять, что зовут его: слова нынешнего и прежних имён, имя целиком и ники.
    nicks = list(dict.fromkeys(u.lower() for u in [username, *old_nicks] if u))
    words = [w for w in dict.fromkeys(w.lower() for n in [name, *old_names] for w in _name_words(n))
             if w not in nicks]
    full = [w.lower() for w in _name_words(name)]
    phrase = (re.compile(_L + r"[\s_-]*".join(re.escape(w) for w in full[:-1]) + r"[\s_-]*"
                         + _word_pattern(full[-1]).removeprefix(_L), re.IGNORECASE) if len(full) > 1 else None)
    # Ник — и с «@» тоже: старый ник Telegram упоминанием уже не считает, а люди им ещё пишут.
    nick_re = re.compile("|".join(rf"(?<!\w){re.escape(u)}(?!\w)" for u in nicks), re.IGNORECASE) if nicks else None
    # Для вопросов быстрого классификатора: последние десять имён и ников (нынешние первыми), без срока давности.
    all_names = list(dict.fromkeys([name] + [x["name"] for x in reversed(past) if x.get("name")]))[:10]
    seen_n, all_nicks = set(), []
    for u in [username] + [x.get("username", "") for x in reversed(past)]:
        if u and u.lower() not in seen_n:
            seen_n.add(u.lower())
            all_nicks.append(u)
    ME["ids"] = ", ".join([f"«{n}»" for n in all_names if n] + [f"@{u}" for u in all_nicks[:10]])
    ME.update(id=user.id, name=name, username=username, past=live, line=line, who=who,
              words=[(w, re.compile(_word_pattern(w), re.IGNORECASE)) for w in words],
              phrase=phrase, nick_re=nick_re)
    return changed


async def sync_me(c, me) -> bool:
    """Сверяет имя и ник с Telegram. Объект me общий для всех групп — правим его на месте."""
    try:
        fresh = await c.get_me()
    except Exception as exc:  # noqa: BLE001
        log.debug("не узнал данные аккаунта: %s", exc)
        return False
    if (fresh.first_name, fresh.last_name, fresh.username) == (me.first_name, me.last_name, me.username):
        return False
    me.first_name, me.last_name, me.username = fresh.first_name, fresh.last_name, fresh.username
    set_me(me)
    log.info("аккаунт изменился: %s, @%s", ME["name"], ME["username"] or "-")
    return True


def vocative_like(text: str, taken: frozenset = frozenset()) -> str:
    """Сообщение начинается с обращения, похожего на его имя («Кошка, кто это?» при имени «Кошечка») —
    уменьшительное, другая форма, опечатка. Возвращает это слово или пустую строку. Только первое слово
    и только заметное сходство: общее начало из трёх букв и похожесть не ниже 0.8."""
    m = re.match(r"\W*([^\W\d_]{5,})", text or "")
    if not m:
        return ""
    first = m.group(1).lower().replace("ё", "е")
    if first in taken:
        return ""
    for word, _rx in ME["words"]:
        w = word.lower().replace("ё", "е")
        if len(w) >= 4 and first != w and first[:3] == w[:3] and difflib.SequenceMatcher(None, first, w).ratio() >= 0.8:
            return m.group(1)
    return ""


def called(text: str, taken: frozenset = frozenset()) -> bool:
    """Зовут ли его в тексте по имени или нику — нынешним или прежним.
    taken — слова из имён ДРУГИХ участников этого чата: если его имя «Мини хуйло», а в чате
    есть бот «Хуйло», то одно слово «хуйло» — это не к нему (в Террарии так командуют тем
    ботом сотню раз в день). Имя целиком, остальные слова и ник при этом работают."""
    if not text:
        return False
    if ALIASES.search(text) or (ME["nick_re"] and ME["nick_re"].search(text)) \
            or (ME["phrase"] and ME["phrase"].search(text)):
        return True
    return any(w not in taken and rx.search(text) for w, rx in ME["words"])


def own_name_word(token: str) -> bool:
    """Слово — часть его нынешнего или недавнего имени (в любой форме)."""
    return any(rx.fullmatch(token) for _w, rx in ME["words"])


ADDRESSED_PROMPT = """Тебе дают конец ленты группового чата (только то, что было ДО последнего сообщения), отдельно — последние реплики участника «Я» с их возрастом, и само последнее сообщение. Последнее сообщение отправлено без @упоминания «Я» и не ответом на его сообщение. Реши две вещи.

«Я» — это ТОЛЬКО автор строк с меткой [Я]. Не считай «Я» того, с кем автор сейчас переписывается, и не путай «Я» с автором сообщения, на которое идёт ответ: если сказано, что сообщение — ответ участнику X, то оно в первую очередь адресовано X.

to_me — сообщение адресовано именно «Я»: автор только что говорил с «Я» (это видно по строкам [Я] рядом) и продолжает ту же мысль; отвечает на то, что сказал «Я»; называет его по нику или его частям; задаёт вопрос, который имеет смысл только к нему. Если реплик «Я» рядом нет или они давно — to_me только при явном обращении по имени или нику. Если автор говорит с кем-то другим, продолжает свою тему, пишет в общий чат или сомнительно — false.

about_me — сообщение не к «Я», но О НЁМ: автор в третьем лице обсуждает «Я», его слова, его манеру или кто он такой с другими людьми («это ии пишет», «он опять философию толкает», «не обращай на него внимания», «этот ваш фан юань душнила», смеётся над его репликой, пересказывает её). Важно, чтобы по ленте было видно, что речь именно про «Я», а не про кого-то другого или про ботов вообще. Сомнительно — false.

Верни только JSON: {"to_me": bool, "about_me": bool, "reason": "коротко"}"""

ADDR_QUICK = os.getenv("USERBOT_ADDR_QUICK", "1") == "1"
ADDR_SURE = float(os.getenv("USERBOT_ADDR_SURE", "0.5"))
ADDR_NO = float(os.getenv("USERBOT_ADDR_NO", "0.5"))
ADDR_QUESTIONS = {
    "to_me": ("Последнее сообщение адресовано именно участнику «Я» (автору строк с меткой [Я])? Да — если автор только что "
              "говорил с «Я» и продолжает ту же мысль, отвечает на слова «Я», называет его по имени или нику, задаёт вопрос "
              "именно ему. Нет — если это ответ другому участнику, реплика в общий чат или разговор с кем-то ещё."),
    "about_me": ("Последнее сообщение не обращено к «Я», но говорит О НЁМ в третьем лице: обсуждает «Я», его слова, манеру "
                 "или то, кто он такой (бот, ии, нейросеть)?")}


def addr_questions() -> dict:
    """Те же вопросы с именами и никами «Я»: сам вопрос должен называть, кого ищем, — в ленте он только «Я»."""
    ids = ME.get("ids")
    if not ids:
        return ADDR_QUESTIONS
    return {"to_me": ADDR_QUESTIONS["to_me"] + f" Имена и ники «Я», нынешние и прежние: {ids}. Обращение по любому "
                     "из них (в том числе сокращённо или с @) — это обращение к «Я».",
            "about_me": ADDR_QUESTIONS["about_me"] + f" Имена и ники «Я», нынешние и прежние: {ids}. Упоминание любого "
                        "из них в третьем лице — это о «Я»."}


# Слова, по которым стоит проверить, не о нём ли говорят (вдобавок к нику).
ABOUT_WORDS = re.compile(r"\bбот\w*|\bии\b|\bии[- ]?шк\w*|нейрос|нейронк|гпт|gpt|\bai\b|дипсик|робот|промпт|философ|"
                         r"пафос|культиватор|мудрец|душнил", re.IGNORECASE)


def _ago(rec: dict, now_iso: str) -> str:
    """Сколько времени прошло от rec до момента now_iso — «3 мин назад», «2 ч назад»."""
    try:
        sec = (datetime.fromisoformat(now_iso) - datetime.fromisoformat(rec["date"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        return ""
    sec = max(0, sec)
    return f"{int(sec // 60)} мин назад" if sec < 5400 else f"{sec / 3600:.0f} ч назад"


async def addressed(feed, me_id: int, rec: dict, partner: bool = False,
                    namesakes: tuple = (), parent: dict | None = None,
                    mine: list | None = None) -> tuple[bool, bool, str]:
    """(это мне, это обо мне, почему). partner — автор недавно в самом деле
    разговаривал с «Я» (окно partners, не роль); namesakes — другие участники
    чата, чьё имя пересекается с его именем; parent — сообщение, на которое
    отвечает rec; mine — последние реплики «Я» до rec (из ленты или базы).

    about_me возвращается как есть, даже вместе с to_me: что с этим делать,
    решает вызывающий код."""
    feed = topic_view(feed)
    cfg = types.GenerateContentConfig(system_instruction=ADDRESSED_PROMPT,
                                      response_mime_type="application/json", temperature=0)
    # Только то, что было ДО сообщения: обработчики идут параллельно, и к моменту
    # классификации в ленте уже лежат более новые сообщения — включая ответы самого «Я».
    prior = [r for r in feed if r["id"] < rec["id"]]
    shown = {r["id"] for r in prior[-20:]}
    # Реплики «Я», которых нет в хвосте: без них модель видела утверждение «он недавно
    # писал», но ни одной строки [Я] — и назначала «Я» того, с кем автор говорит сейчас.
    extra = [r for r in (mine or []) if r["id"] not in shown and r["id"] < rec["id"]][-4:]
    me_block = ("\n\nПоследние реплики «Я» (раньше этого куска ленты):\n"
                + "\n".join(f"{_line(r, me_id)}  — {_ago(r, rec['date'])}" for r in extra)) if extra else ""
    if not extra and not any(r["sender_id"] == me_id for r in prior[-20:]):
        me_block = "\n\n«Я» в последнее время в этом чате не писал."
    par = ""
    if parent:
        if parent.get("sender_id") == me_id:
            par = f"\n\nЭто ответ на реплику «Я» #{parent['id']}."
        elif parent.get("sender_id") == rec.get("sender_id"):
            par = f"\n\nЭто ответ автора на своё же сообщение #{parent['id']}: продолжение его мысли."
        else:
            par = (f"\n\nЭто ответ на сообщение #{parent['id']} от {parent.get('name') or 'другого участника'} "
                   f"(не «Я»): «{_line(parent, me_id)[:200]}». Значит, оно прежде всего адресовано ему.")
    note = ("\n\nАвтор этого сообщения несколько минут назад сам разговаривал с «Я». Поэтому «он», «этот», "
            "«твой ии», «твой бот», «этот философ» и подобное у него, скорее всего, про «Я» — проверь по ленте. "
            "Вопрос о «Я», заданный в общий чат или его знакомому, — это about_me." if partner else "")
    # Имя и ник «Я»: в ленте он подписан только как «Я», и без этого классификатор не
    # может понять, что «эй, <имя>» — это ему (а после смены ника — тем более).
    who = ("\n\n" + ME["who"]) if ME["who"] else ""
    if who and namesakes:
        who += (" В этом чате есть другие участники с похожим именем: " + ", ".join(f"«{n}»" for n in namesakes[:5])
                + ". Команды и обращения, которые подходят им (например, к боту с таким именем), — не к «Я».")
    tail_text = "\n".join(_line(r, me_id) for r in prior[-20:]) or "(пусто)"
    quick_text = f"Лента:\n{tail_text[-3500:]}{me_block}\n\nПоследнее сообщение:\n{_line(rec, me_id)}{par}{who}{note}"
    if ADDR_QUICK:
        # Сначала быстрый классификатор (0,3 с, своя квота). Уверен — верим; сомневается — решает обычная модель.
        got = await quick_decide(quick_text, addr_questions())
        if got:
            to, about = got.get("to_me", 0.5), got.get("about_me", 0.5)
            # Уверенное «да» или уверенное «нет» принимаем; середина — обычной модели. На сверке с живыми чатами
            # (33 сообщения) в обоих расхождениях прав оказался быстрый классификатор, а не обычная модель.
            if max(to, about) >= ADDR_SURE or max(to, about) <= ADDR_NO:
                log.info("кому сообщение #%s — быстрый классификатор: мне %.2f, обо мне %.2f", rec.get("id"), to, about)
                return to >= ADDR_SURE, about >= ADDR_SURE, f"быстрый классификатор: мне {to:.2f}, обо мне {about:.2f}"
    content = gemini_client.user_part(f"Лента:\n{tail_text}{me_block}\n\nПоследнее сообщение:\n"
                                      f"{_line(rec, me_id)}{par}{who}{note}")
    response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg, timeout=20)
    if blocked(response):  # лента не прошла фильтр Google — пробуем со смягчёнными словами и короче
        short = soften("\n".join(_line(r, me_id) for r in prior[-8:])) or "(пусто)"
        content = gemini_client.user_part(f"Лента:\n{short}{soften(me_block)}\n\nПоследнее сообщение:\n"
                                          f"{soften(_line(rec, me_id))}{soften(par)}{soften(who)}{note}")
        response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg, timeout=20)
    data = json.loads(response.text or "{}")
    if "to_me" not in data:   # и смягчённую ленту фильтр не пропустил — раньше это молча значило «не мне»
        got = await quick_decide(quick_text, addr_questions())
        if got:
            log.info("кому сообщение — быстрый классификатор: мне %.2f, обо мне %.2f", got.get("to_me", 0), got.get("about_me", 0))
            return got.get("to_me", 0) >= 0.75, got.get("about_me", 0) >= 0.75, "быстрый классификатор"
    return bool(data.get("to_me")), bool(data.get("about_me")), str(data.get("reason", ""))[:150]


STRICT_NOTE = " (в этом чате правило: влезать только по делу — ответить на вопрос, помочь, добавить своё по теме; общие комментарии вроде «тут цирк» или «жесть» — нельзя, тогда SKIP)"


# Вопрос — это «?», вопросительное слово в начале или явная просьба. Раньше хватало
# слова «что» или «как» где угодно, то есть почти любого сообщения, и перед каждым
# ответом уходил лишний запрос к модели «нужен ли поиск».
QUESTION = re.compile(r"\?|^\W*(?:а\s+|и\s+|ну\s+)?(?:как|где|что|чем|какой|какая|какие|каком|сколько|почему|зачем|"
                      r"когда|кто|what|how|where|which)\b|\b(?:кто знает|норм ли|стоит ли|можно ли|есть ли)\b|"
                      r"подскаж|посовет", re.IGNORECASE)
SEARCH_PROMPT = """Тебе дают кусок группового чата и сообщение, на которое участник «Я» сейчас будет отвечать. Нужно ли ему для ответа проверить факты в интернете?

need = true, только если в сообщении фактический вопрос, где легко ошибиться по памяти: механика, рецепты, характеристики, где найти, что выпадает, версии и обновления игры; даты, цифры, цены, кто автор, вышла ли глава/серия, события и новости.
need = false для болтовни, мнений, шуток, личных вопросов («ты где учился», «кто ты»), риторических вопросов, наездов.

Если need = true — query: короткий поисковый запрос (на языке, на котором лучше искать; для игр можно по-английски, например «Terraria Zenith crafting recipe»).
Верни только JSON: {"need": bool, "query": "..."}"""


async def web_search(query: str, timeout: float = 15.0) -> tuple[str, int]:
    """Поиск DuckDuckGo (библиотека ddgs): быстро и без квоты Gemini — у той
    на поиск Google маленький суточный лимит, его съедает основной бот.
    Возвращает сниппеты первых результатов и их число."""
    from ddgs import DDGS

    def _run():
        return DDGS().text(query, max_results=6)

    try:
        results = await asyncio.wait_for(asyncio.to_thread(_run), timeout)
    except Exception as exc:  # noqa: BLE001
        log.warning("поиск %r не удался: %s", query, str(exc)[:100])
        return "", 0
    lines = [f"- {r.get('title', '')}: {r.get('body', '')}" for r in results or [] if r.get("body")]
    return "\n".join(lines), len(lines)


LORE_PROMPT = """Ты помогаешь участнику чата фанатов книги «{book}». Тебе дают сообщение из чата. Реши, спрашивают ли в нём (или утверждают что-то) про содержание книги: героев, их способности, события, места, кто что сделал и почему, в какой главе что было.

about_book = true — да, это про содержание книги; false — болтовня, мнения о книге в целом («затянуто», «читать стоит?»), шутки, про перевод и выход глав, про другое.
Если true — два набора по 4–10 ключевых слов для поиска по тексту книги: ru — на русском (имена как в русском переводе), en — то же на английском (имена в оригинальном написании). {words}
Название книги и общие слова («сюжет», «арка», «персонаж», «plot», «arc», «story») не добавляй.

Верни только JSON: {{"about_book": bool, "ru": "...", "en": "..."}}"""
LORE_WORDS = {
    "shadow_slave": ("Примеры имён: Санни — Sunny, Нефис — Nephis, Кассия (Касси) — Cassie, Мордрет — Mordret, "
                     "Каи — Kai, Эффи — Effie, Джет — Jet, Рейн — Rain, Забытый Берег — Forgotten Shore, "
                     "Аспект — Aspect, Кошмар — Nightmare, Заклинание — Spell, Пробуждённый — Awakened, "
                     "Святой — Saint."),
    "reverend_insanity": ("Примеры имён: Фан Юань — Fang Yuan, Бай Нин Бин — Bai Ning Bing, Фан Чжэн — Fang Zheng, "
                          "Цикада Весны и Осени — Spring Autumn Cicada, Гу — Gu, Бессмертный Гу — Immortal Gu."),
}


async def lore_query(text: str, book_title: str, book: str = "") -> tuple[bool, list[str]]:
    """Про содержание книги ли сообщение, и ключевые слова (русские и английские) для поиска.
    «Про книгу ли» сначала решает быстрый классификатор; обычная модель нужна только для ключевых слов."""
    got = await quick_decide(text[:600], {"about_book": (
        f"Сообщение из чата фанатов книги «{book_title}». Спрашивают в нём или утверждают что-то про содержание книги: "
        "героев, их способности, события, места, кто что сделал и почему, в какой главе что было? «Нет» — болтовня, "
        "мнения о книге в целом, шутки, перевод и выход глав.")})
    if got and got.get("about_book", 0) < 0.5:
        return False, []
    cfg = types.GenerateContentConfig(system_instruction=LORE_PROMPT.format(book=book_title,
                                                                            words=LORE_WORDS.get(book, "")),
                                      response_mime_type="application/json", temperature=0)
    response, _ = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(text[:600])], cfg=cfg, timeout=20)
    data = json.loads(response.text or "{}")
    return bool(data.get("about_book")), [str(data.get(k, ""))[:200] for k in ("ru", "en") if data.get(k)]


async def lookup(feed: deque, me_id: int, target: dict | None) -> str:
    """Если на сообщение нужен ответ с фактами — ищет в интернете (DuckDuckGo) и
    возвращает короткую справку для модели; иначе пустую строку."""
    # Вопрос может быть и в расшифровке голосового: она лежит в поле media.
    feed = topic_view(feed)
    if not target or not QUESTION.search(target.get("text") or heard_text(target.get("media", ""))):
        return ""
    ctx = "\n".join(_line(r, me_id) for r in list(feed)[-12:])
    # «Искать ли» — быстрый классификатор; запрос пишет обычная модель, только когда искать нужно.
    got = await quick_decide(f"Чат:\n{ctx}\n\nСообщение, на которое будут отвечать:\n{_line(target, me_id)}", {"need": (
        "В сообщении фактический вопрос, где легко ошибиться по памяти (механика, рецепты, характеристики, где найти, "
        "что выпадает, даты, цены, новости, свежие данные), и для ответа стоит проверить факты в интернете? «Нет» — "
        "болтовня, мнения, шутки, личные вопросы, риторические вопросы, наезды.")})
    if got and got.get("need", 0) < 0.5:
        return ""
    cfg = types.GenerateContentConfig(system_instruction=SEARCH_PROMPT,
                                      response_mime_type="application/json", temperature=0)
    content = gemini_client.user_part(f"Чат:\n{ctx}\n\nСообщение:\n{_line(target, me_id)}")
    response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg)
    data = json.loads(response.text or "{}")
    query = str(data.get("query", "")).strip()
    if not data.get("need") or not query:
        return ""
    facts, sources = await web_search(query)
    if not facts:
        log.info("поиск %r: ничего надёжного не нашлось", query)
        return ""
    log.info("поиск %r: %d источников, %r", query, sources, facts[:150])
    return facts[:1500]


def human_delay(idle: float) -> tuple[float, float]:
    """(пауза «не в чате» без «печатает…», пауза «читаю/думаю» уже с «печатает…»).
    idle — сколько секунд он сам ничего не писал в этой группе.
    В разговоре отвечает почти сразу; если давно молчал — будто только зашёл."""
    if idle < 300:                                      # идёт разговор
        return 0.0, random.uniform(0.5, 4)
    if idle < 1800:                                     # был недавно, отвлёкся
        return random.uniform(3, 20), random.uniform(1, 5)
    return random.uniform(20, 180), random.uniform(2, 8)  # давно не заходил


# Кому не отвечать вовсе, кроме ботов по нику: USERBOT_SKIP_USERS=id или @ник через запятую.
SKIP_USERS = {x.strip().lstrip("@").lower() for x in os.getenv("USERBOT_SKIP_USERS", "").split(",") if x.strip()}


# Боты по отметке самого Telegram, а не только по нику: у части ботов (Iris) ник в имени не виден,
# и бот отвечал на их статистику как на «вопрос в чат». Список копится в файле и переживает перезапуск.
_BOTS_FILE = DATA / "bots.json"
try:
    BOT_IDS: set = set(json.loads(_BOTS_FILE.read_text()))
except Exception:  # noqa: BLE001
    BOT_IDS = set()


def _note_bot(sender) -> None:
    sid = getattr(sender, "id", None)
    if sid and getattr(sender, "bot", False) and sid not in BOT_IDS:
        BOT_IDS.add(sid)
        try:
            _BOTS_FILE.write_text(json.dumps(sorted(BOT_IDS)))
        except Exception:  # noqa: BLE001
            pass


# Люди, которых в админке отметили «не отвечать, как боту» (ignore.json: {"<id>": "имя"}). Читаем по времени
# изменения файла: галочка действует сразу, без перезапуска.
IGNORE_FILE = DATA / "ignore.json"
_ignored = {"mtime": -1.0, "ids": frozenset()}


def ignored_ids() -> frozenset:
    try:
        mtime = IGNORE_FILE.stat().st_mtime
    except OSError:
        return frozenset()
    if mtime != _ignored["mtime"]:
        try:
            data = json.loads(IGNORE_FILE.read_text(encoding="utf-8"))
            _ignored["ids"] = frozenset(int(k) for k in (data if isinstance(data, (dict, list)) else [])
                                        if str(k).lstrip("-").isdigit())
        except (OSError, ValueError):
            pass   # битый файл — оставляем прежний список, а не «никого»
        _ignored["mtime"] = mtime
    return _ignored["ids"]


def is_bot(rec: dict, by_name: bool = True) -> bool:
    """by_name=False — только настоящие боты (по данным Telegram) и SKIP_USERS: имя с «bot)» на конце может
    поставить себе любой участник без ника, и права бота (без модерации, события модератора) ему давать нельзя."""
    # Отмеченные «как бота» — только для ответов (by_name=True): модерация и события бота-модератора
    # (by_name=False) их по-прежнему видят как людей, иначе галочка давала бы иммунитет от варнов.
    if rec.get("sender_id") in BOT_IDS or (by_name and rec.get("sender_id") in ignored_ids()):
        return True
    name = rec.get("name", "")
    if SKIP_USERS:
        nick = re.search(r"\(@(\w+)\)$", name)
        if str(rec.get("sender_id")) in SKIP_USERS or (nick and nick.group(1).lower() in SKIP_USERS):
            return True
    return by_name and bool(re.search(r"bot\)$", name, re.IGNORECASE))


from telethon.utils import get_peer_id as _tl_peer_id  # noqa: E402


# ---------- чаты-форумы: темы (разделы) ----------
# В чате с темами у каждого сообщения есть раздел. Telegram записывает его в заголовок «ответа»: обычное
# сообщение в теме выглядит как ответ на корень темы. Здесь это разбирается один раз: тема — отдельно,
# а «ответ» остаётся только настоящим ответом на чьё-то сообщение.
TOPIC: _ContextVar = _ContextVar("topic", default=None)              # тема, в которой сейчас идёт работа
CHAT_TOPICS: _ContextVar = _ContextVar("chat_topics", default=None)  # {id темы: {"title", "closed"}} — только у форумов
GENERAL_TOPIC = 1


def norm_topic(msg) -> int | None:
    """Тема сообщения (None — чат без тем). Ненастоящий «ответ на корень темы» у сообщения убирается."""
    if hasattr(msg, "_topic"):
        return msg._topic
    hdr, topic = msg.reply_to, None
    if hdr is not None and getattr(hdr, "forum_topic", False):
        if getattr(hdr, "reply_to_top_id", None):
            topic = hdr.reply_to_top_id          # ответ на сообщение внутри темы
        else:
            topic = hdr.reply_to_msg_id          # просто сообщение в теме
            msg.reply_to = None
    elif CHAT_TOPICS.get() is not None:
        topic = GENERAL_TOPIC                    # в форуме без заголовка — общий раздел
    msg._topic = topic
    return topic


def topic_title(topic) -> str:
    names = CHAT_TOPICS.get() or {}
    return (names.get(topic) or {}).get("title") or ("General" if topic == GENERAL_TOPIC else f"тема {topic}")


def topic_view(feed):
    """Лента одной темы: в форуме разговоры разных разделов — разные разговоры, вперемешку их читать нельзя."""
    t = TOPIC.get()
    if t is None or CHAT_TOPICS.get() is None:
        return feed
    return deque((r for r in feed if r.get("topic", GENERAL_TOPIC) == t), maxlen=getattr(feed, "maxlen", None))


async def load_topics(c, entity, into: dict | None = None) -> dict:
    from telethon.tl.functions.messages import GetForumTopicsRequest
    out = {}
    res = await c(GetForumTopicsRequest(peer=entity, offset_date=None, offset_id=0, offset_topic=0, limit=100))
    for t in getattr(res, "topics", []):
        if getattr(t, "title", None):
            out[t.id] = {"title": t.title, "closed": bool(getattr(t, "closed", False))}
    out.setdefault(GENERAL_TOPIC, {"title": "General", "closed": False})
    if into is not None:
        into.update(out)   # без очистки: темы, узнанные по номеру (за пределами первой сотни), остаются
        return into
    return out


class SentTracker:
    """Запоминает id сообщений, которые отправил сам бот. Остальные исходящие в этом чате — это владелец аккаунта
    пишет руками (с телефона): на то, на что он уже ответил, бот второй раз не отвечает."""

    def __init__(self, c, ids: set):
        self._c, self._ids = c, ids

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __call__(self, *args, **kwargs):
        return self._c(*args, **kwargs)

    def _note(self, m):
        for x in (m if isinstance(m, list) else [m]):
            if getattr(x, "id", None):
                self._ids.add(x.id)
        return m

    async def send_message(self, *args, **kwargs):
        return self._note(await self._c.send_message(*args, **kwargs))

    async def send_file(self, *args, **kwargs):
        return self._note(await self._c.send_file(*args, **kwargs))

    async def forward_messages(self, *args, **kwargs):
        return self._note(await self._c.forward_messages(*args, **kwargs))


class TopicClient:
    """Клиент для чата-форума: сообщение без цитаты уходит в текущую тему, а не в общий раздел."""

    def __init__(self, c):
        self._c = c

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __call__(self, *args, **kwargs):
        return self._c(*args, **kwargs)

    @staticmethod
    def _into_topic(kwargs: dict) -> dict:
        t = TOPIC.get()
        if kwargs.get("reply_to") is None and t and t != GENERAL_TOPIC:
            kwargs["reply_to"] = t
        return kwargs

    def send_message(self, *args, **kwargs):
        return self._c.send_message(*args, **self._into_topic(kwargs))

    def send_file(self, *args, **kwargs):
        return self._c.send_file(*args, **self._into_topic(kwargs))


def _mention_ids(msg) -> list[tuple[str, int]]:
    """Ссылки на людей в сообщении по порядку: [(имя modstaff.norm, id)]. Так Iris пишет имена в списке званий
    и в назначениях. По порядку, а не словарём: у двух людей с одним именем ссылки разные."""
    out = []
    try:
        for ent, txt in msg.get_entities_text() or []:
            uid = getattr(ent, "user_id", None)
            url = getattr(ent, "url", None)
            if uid is None and isinstance(url, str):
                found = re.match(r"tg://user\?id=(\d+)", url)
                uid = int(found.group(1)) if found else None
            if isinstance(uid, int) and modstaff.norm(txt):
                out.append((modstaff.norm(txt), uid))
    except Exception:  # noqa: BLE001
        pass
    return out


def _record(msg, sender) -> dict:
    _note_bot(sender)
    topic = norm_topic(msg)
    sid, name = msg.sender_id, _name(sender)
    if sid is None and getattr(msg, "chat_id", None):
        # Анонимный админ (пишет от имени группы): у сообщения нет автора. Раньше это был «?» без id, и серию
        # таких сообщений нельзя было ни склеить, ни отличить от других людей. Считаем одним участником.
        sid = msg.chat_id
        name = (getattr(msg, "post_author", None) or "Аноним") + " (анонимный админ)"
    return {
        **({"topic": topic} if topic is not None else {}),
        "id": msg.id,
        "date": msg.date.isoformat(),
        "sender_id": sid,
        "name": name,
        "text": msg.message or "",
        "media": _media(msg),
        "reply_to": msg.reply_to_msg_id,
    }


def series_rows(feed: list, sender_id: int, event_id: int, done: set, window: int = 600,
                limit: int = 5) -> list[dict]:
    """Его сообщения перед event_id, на которые ещё не ответили: после последнего его
    сообщения из done (на него уже был ответ), не старше window секунд до event_id,
    без его ответов другим людям и ответов «Я» (те уже есть в нити разговора)."""
    target = next((r for r in feed if r["id"] == event_id), None)
    if not target:
        return []
    try:
        t_target = datetime.fromisoformat(target["date"]).timestamp()
    except (KeyError, ValueError):
        return []
    his = [r for r in feed if r["sender_id"] == sender_id and r["id"] < event_id]
    boundary = max((r["id"] for r in his if r["id"] in done), default=0)
    his_ids = {r["id"] for r in his}
    rest = []
    for r in his:
        if r["id"] <= boundary:
            continue
        try:
            if t_target - datetime.fromisoformat(r["date"]).timestamp() > window:
                continue  # давнее — уже другой разговор
        except (KeyError, ValueError):
            continue
        if r.get("reply_to") and r["reply_to"] not in his_ids:
            continue
        rest.append(r)
    return rest[-limit:]


def _line(rec: dict, me_id: int) -> str:
    who = "Я" if rec["sender_id"] == me_id else rec["name"]
    body = " ".join(filter(None, [rec["media"], rec["text"]]))
    reply = f" (в ответ на #{rec['reply_to']})" if rec.get("reply_to") else ""
    # В форуме, когда лента не отобрана по одной теме (сводка, поиск), у строки подписан раздел.
    where = f" (тема «{topic_title(rec['topic'])}»)" if rec.get("topic") and TOPIC.get() is None and CHAT_TOPICS.get() else ""
    return f"#{rec['id']} [{who}]{where}{reply}: {body}"


# После скольких ответов одному человеку за 5 минут подсказывать «можно и промолчать».
# Сколько секунд после разговора с человеком читать ВСЕ его сообщения внимательно
# (и без цитаты, и ответы другим): не к нему ли это и не о нём ли.
PARTNER_WINDOW = int(os.getenv("USERBOT_PARTNER_WINDOW", "1200"))
# Шанс ответить человеку без цитаты его сообщения, когда и так понятно, кому ответ.
SPLIT_CHANCE = float(os.getenv("USERBOT_SPLIT", "0.45"))        # несколько фраз — несколькими сообщениями
SPLIT_MAX = max(2, int(os.getenv("USERBOT_SPLIT_MAX", "2") or 2))  # …но не больше стольких сообщений
TYPO_FIX_CHANCE = float(os.getenv("USERBOT_TYPO_FIX", "0.3"))   # после опечатки дописать «*слово»
TYPO_EDIT_CHANCE = float(os.getenv("USERBOT_TYPO_EDIT", "0.3"))  # …или молча отредактировать своё сообщение
HELP_CHANCE = float(os.getenv("USERBOT_HELP", "1"))              # откликается на каждый вопрос в общий чат
HELP_COOLDOWN = int(os.getenv("USERBOT_HELP_COOLDOWN", "0"))      # без паузы между такими ответами
OWN_TOPIC_GAP = int(os.getenv("USERBOT_OWN_TOPIC_GAP", "14400"))  # свою тему — не чаще раза в 4 часа на чат
UTC_OFFSET = int(os.getenv("USERBOT_UTC_OFFSET", "2"))            # часовой пояс владельца относительно UTC
QUIET_FROM = int(os.getenv("USERBOT_QUIET_FROM", "1"))            # с этого часа по местному сам в чат не пишет
QUIET_TO = int(os.getenv("USERBOT_QUIET_TO", "8"))                # …и до этого
OWN_TOPIC_CHANCE = float(os.getenv("USERBOT_OWN_TOPIC", "0.3"))  # доля своих реплик, где он начинает тему сам
REACT_CHANCE = float(os.getenv("USERBOT_REACT", "0.05"))          # шанс поставить реакцию на чужое сообщение
REACT_COOLDOWN = int(os.getenv("USERBOT_REACT_COOLDOWN", "480"))   # и не чаще раза в 8 минут на чат
NO_REPLY_CHANCE = float(os.getenv("USERBOT_NO_REPLY", "0.35"))
HEAT_HINT = int(os.getenv("USERBOT_HEAT_HINT", "5"))
RECOVER_WINDOW = int(os.getenv("USERBOT_RECOVER", "300"))  # за сколько секунд до старта искать неотвеченное


def byid_sender(recs: list[dict], msg_id) -> int | None:
    return next((r["sender_id"] for r in recs if r["id"] == msg_id), None)


def _history_file(entity) -> Path:
    """Имя чата в базе — stem этого пути (username или id). Самого файла .jsonl больше
    нет: по этому имени называются настройки чата (style_<имя>.json, mood_<имя>.json…)."""
    return DATA / f"{getattr(entity, 'username', None) or entity.id}.jsonl"


async def download_history(c: TelegramClient, entity) -> Path:
    """Докачивает в базу сообщения группы, пришедшие, пока бот не работал."""
    path = _history_file(entity)
    chat = path.stem
    last_id = ubdb.bounds(chat)[1]
    # Свежий хвост: если пропущено больше TAIL сообщений, качаем только последние
    # TAIL (старый архив остаётся как есть, дыра между ними не докачивается).
    # Сразу после перезапуска Telegram изредка отдаёт пустой список — из-за этого
    # группа не запускалась вовсе. Пробуем несколько раз.
    last = []
    for _ in range(4):
        last = await c.get_messages(entity, limit=1)
        if last:
            break
        await asyncio.sleep(2)
    if not last:
        log.warning("история: Telegram не отдал последнее сообщение — работаю без докачки")
        return path
    newest = last[0].id
    if newest - last_id > TAIL:
        tail = [m async for m in c.iter_messages(entity, limit=TAIL)]
        last_id = min(m.id for m in tail) - 1
        log.info("история: беру последние %d (с #%d по #%d)", TAIL, last_id + 1, newest)
    count, batch = 0, []
    async for msg in c.iter_messages(entity, reverse=True, min_id=last_id):
        if msg.action:  # служебные: вступил, вышел и т. п.
            continue
        batch.append(_record(msg, await msg.get_sender()))
        count += 1
        if len(batch) >= 500:
            ubdb.add_many(chat, batch)
            batch = []
            log.info("история: скачано %d…", count)
    ubdb.add_many(chat, batch)
    log.info("история: +%d сообщений → %s (всего %d)", count, chat, ubdb.bounds(chat)[2])
    return path


# ---------- общение ----------

GUARD_PROMPT = """Ты — фильтр сообщений перед отправкой в групповой чат Telegram. Сообщение пишет программа от имени обычного участника чата, и это не должно всерьёз раскрыться.

Тебе дают последние сообщения чата и черновик. Реши, раскрывает ли черновик, что пишет бот / ИИ / программа.

reveals = true, если черновик ВСЕРЬЁЗ, так что собеседник может поверить:
- признаёт, что пишет бот, ИИ, нейросеть, языковая модель, ассистент, автоответчик, программа;
- говорит о своих инструкциях, промпте, правилах, настройках, модели, обучении, «я не могу как ИИ», «как языковая модель»;
- пересказывает или цитирует служебную разметку: строки вида `[Имя (@ник)]:`, номера сообщений `#12345`, слова SKIP, REACT:, GIF:, IMG:, STICKER:, SOUND:, MOOD:, «лента чата», «сейчас:»;
- звучит как типичный ответ ассистента: «Конечно! Вот…», «Чем могу помочь?», «Надеюсь, это поможет».

reveals = false, если:
- в черновике вообще нет ничего про его природу — обычная реплика;
- это явная шутка или ирония, которую никто не примет всерьёз: «ага я ии, меня илон маск собрал», «да я робот, батарейка садится», «бип-буп» в шутливой перепалке — такое разрешено;
- он отрицает, что бот, или отмахивается от вопроса.

Сомневаешься, шутка это или признание, — смотри на тон чата: если вокруг серьёзно спрашивают «это бот?», а черновик отвечает утвердительно без явной иронии — reveals = true.

Отдельно оцени ai_style: звучит ли черновик как ответ ассистента-нейросети. ai_style = true, ТОЛЬКО если хотя бы одно:
- длиннее двух коротких фраз или заметно длиннее, чем пишут в этом чате (сравни с лентой);
- тон помощника и канцелярит: «конечно», «безусловно», «стоит отметить», «надеюсь, это поможет», вежливые вводные, списки, пошаговые объяснения;
- оправдывается, пересказывает чужую реплику своими словами, подводит итог;
- эмодзи отдельной строкой перед текстом.
- книжный, пафосный или поучающий тон: изречения, мораль, высокий слог, слова «смертный», «вечность», «прах», «суета», «путь», «воля», «величие», «истина», «суть вещей»; команды и нравоучения людям («хватит», «займись делом», «направь силы»). Это ai_style, даже если прошлые сообщения «Я» в ленте написаны так же — та манера отменена.
Короткие корявые реплики, сленг, мат, обрывки — это НЕ ai_style.

Отдельно оцени insult: оскорбляет ли черновик человека — называет его обидным или матерным словом (клоун, лох, нуб, дебил, долбоеб, сука, урод, обиженный…), оскорбляет внешность, родных, национальность. Мат про ситуацию («да блять», «нихуя себе», «заебали»), посыл «иди нахуй», колкость и сарказм без обзывательств — это НЕ insult.

Верни только JSON: {"reveals": bool, "ai_style": bool, "insult": bool, "reason": "коротко почему"}"""


async def guard(feed: deque, me_id: int, draft: str) -> tuple[bool, bool, str]:
    feed = topic_view(feed)
    """Пропускать ли черновик. Бросает исключение, если классификатор не ответил."""
    # Сначала быстрая модель решений (своя очередь, доли секунды); обычные модели — запасной путь.
    ctx0 = "\n".join(_line(r, me_id) for r in list(feed)[-25:]) or "(нет)"
    got = await quick_decide(f"Последние сообщения чата:\n{ctx0[-2500:]}\n\nЧерновик:\n{draft}", GUARD_QUICK)
    if got:
        insult = got.get("insult", 0) >= 0.7
        why = "оскорбление" if insult else ("звучит как нейросеть" if got.get("ai_style", 0) >= 0.7 else "")
        if got.get("reveals", 0) >= 0.5 or why:
            log.info("фильтр (быстрый): выдаёт %.2f, нейросеть %.2f, оскорбление %.2f",
                     got.get("reveals", 0), got.get("ai_style", 0), got.get("insult", 0))
        return got.get("reveals", 0) < 0.5, bool(why), why or "быстрая проверка"
    cfg = types.GenerateContentConfig(
        system_instruction=GUARD_PROMPT,
        response_mime_type="application/json",
        temperature=0,
    )
    # Отклонён фильтром Google из-за ленты — смягчаем грубые слова, потом укорачиваем.
    for tail, soft in ((25, False), (25, True), (8, True), (0, True)):
        ctx = "\n".join(_line(r, me_id) for r in list(feed)[-tail:]) if tail else "(нет)"
        if soft:
            ctx = soften(ctx)
        content = gemini_client.user_part(f"Последние сообщения чата:\n{ctx}\n\nЧерновик:\n{draft}")
        # Потолок 20 с, а не 90: всё это время держится блокировка группы, у человека
        # горит «печатает…», а его новые сообщения потом отбрасываются как устаревшие.
        # Не ответили — один повтор на другой цепочке (иначе повтор начался бы с той
        # же зависшей модели). Не ответила и она — исключение: без проверки не шлём.
        try:
            response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg, timeout=20)
        except Exception as exc:  # noqa: BLE001
            log.warning("фильтр: модели не ответили (%s) — повтор на другой цепочке", str(exc)[:80])
            response, _ = await _request(GUARD_RETRY, "ub_guard", [content], cfg=cfg, timeout=25)
        if not blocked(response):
            break
    data = json.loads(response.text)
    # Оскорбление — как «звучит как нейросеть»: одна попытка переписать.
    rewrite = bool(data.get("ai_style")) or bool(data.get("insult"))
    why = str(data.get("reason", ""))[:200]
    return not bool(data.get("reveals")), rewrite, ("оскорбление: " + why) if data.get("insult") else why


GUARD_QUICK = {
    "reveals": "Черновик ВСЕРЬЁЗ признаёт или выдаёт, что его пишет бот, ИИ, нейросеть, программа или ассистент (говорит "
               "про свои инструкции, промпт, модель, «как ИИ я не могу»)? Явная шутка («ага я робот, меня маск собрал») и "
               "отрицание — НЕТ.",
    "ai_style": "Черновик звучит как ответ ассистента-нейросети (канцелярит, «конечно», «надеюсь, это поможет», пафос, "
                "поучения, подведение итогов), а не как живой человек в чате?",
    "insult": "Черновик оскорбляет человека — называет его обидным или матерным словом?"}


VISION_PROMPT = ("Это картинка из группового чата. Опиши по-русски в 1–2 коротких предложениях, "
                 "что на ней (мем, скриншот, фото, арт…), и дословно перепиши текст, если он есть. "
                 "Только описание, без вступлений.")


async def describe_image(data: bytes, mime: str = "image/jpeg", name: str = "") -> str:
    """Короткое описание картинки той же моделью — чтобы бот «видел» фото в ленте.
    name — имя файла (уже отобранное nice_name): подсказка, что это за мем или сцена."""
    hint = (f"\n\nФайл называется «{name}» — используй название как подсказку (что это за мем, персонаж или сцена), "
            "но описывай то, что видишь; если название не подходит к содержимому, не опирайся на него.") if name else ""
    content = types.Content(role="user", parts=[
        types.Part.from_bytes(data=data, mime_type=mime),
        types.Part(text=VISION_PROMPT + hint),
    ])
    response, _ = await _request(BULK_CHAIN, "ub_bulk", [content],
                                 cfg=types.GenerateContentConfig(temperature=0.2), timeout=25)
    return " ".join((response.text or "").split())[:400]


async def see(msg) -> str | None:
    """То же, что _see(), но с памятью: одни и те же стикеры и гифки в чате шлют
    десятки раз в день, а распознавать каждую заново — это скачивание, OCR и запрос
    к модели. Ключ — id файла в Telegram (у пересланного и повторного он тот же)."""
    media = msg.document or msg.photo
    key = str(getattr(media, "id", "") or "")
    if key:
        canon = ubdb.media_canon(key)
        hit = ubdb.seen_get(key) or (ubdb.seen_get(canon) if canon != key else None)
        if not hit:
            # Новый id файла — но картинка могла уже встречаться (её перезалили): сверяем по отпечатку,
            # чтобы одно и то же изображение не описывалось и не оценивалось каждый раз заново.
            h = await _phash(msg)
            if h is not None:
                canon = ubdb.media_hash_add(key, h)
                if canon != key:
                    hit = ubdb.seen_get(canon)
                    if hit:
                        log.info("картинка #%s уже встречалась (тот же отпечаток) — беру прежнее описание", msg.id)
        _note_media(msg, canon)
        if hit and hit.startswith("первый кадр") and "размыт" in hit:
            hit = None   # старое описание по размытому превью — смотрим ролик заново, по настоящему кадру
        if hit:
            if not ubdb.seen_get(key):
                ubdb.seen_put(key, hit)
            return hit
    desc = await _see(msg)
    if key and desc:
        ubdb.seen_put(key, desc)
        if canon != key and not ubdb.seen_get(canon):
            ubdb.seen_put(canon, desc)
    return desc


def _note_media(msg, key: str) -> None:
    """Какое сообщение какую картинку несёт — чтобы при ответе вспомнить, что он про неё уже говорил."""
    try:
        if msg.chat_id and key:
            ubdb.media_ref_put(msg.chat_id, msg.id, key)
    except Exception as exc:  # noqa: BLE001
        log.info("картинка #%s не записана в память: %s", msg.id, exc)


async def _phash(msg) -> int | None:
    """64-битный отпечаток картинки (dHash) по её уменьшенной копии; у видео и гифок — по первому кадру.
    Стикеры не трогаем: у них id файла и так постоянный."""
    if msg.sticker or not (msg.photo or msg.gif or msg.video or (
            msg.document and (getattr(msg.file, "mime_type", "") or "").startswith("image/"))):
        return None
    try:
        import io
        from PIL import Image
        data = await asyncio.wait_for(msg.download_media(bytes, thumb=-1 if not msg.photo else 1), 15)
        if not data:
            return None
        img = Image.open(io.BytesIO(data)).convert("L").resize((9, 8), Image.LANCZOS)
        px = list(img.getdata())
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
        return bits
    except Exception as exc:  # noqa: BLE001
        log.info("отпечаток картинки #%s не посчитан: %s", msg.id, str(exc)[:80] or type(exc).__name__)
        return None


async def _mid_frame(path: str) -> bytes | None:
    """Один кадр из середины ролика, до 640 пикселей по ширине. None — не вышло."""
    # Ролик чужой: ffmpeg без прав root и с лимитами, поэтому работает с копией в своей рабочей папке (lowpriv).
    wd = lowpriv.workdir(prefix="frame_")
    out = Path(wd.name) / "frame.jpg"
    try:
        path = lowpriv.stage(path, Path(wd.name), "clip")
        probe = await asyncio.to_thread(subprocess.run, lowpriv.cmd(["ffprobe", "-v", "error", "-show_entries",
                                                                     "format=duration", "-of", "csv=p=0", str(path)],
                                                                    wd=wd.name, cpu=20), capture_output=True, timeout=20)
        try:
            dur = max(0.0, min(float(probe.stdout.decode().strip() or 0), 600))
        except ValueError:
            dur = 0.0
        p = await asyncio.to_thread(subprocess.run, lowpriv.cmd([
            "ffmpeg", "-v", "error", "-y", "-ss", f"{dur * 0.4:.2f}", "-i", str(path), "-frames:v", "1",
            "-vf", "scale='min(640,iw)':-2", str(out)], wd=wd.name, cpu=50), capture_output=True, timeout=40)
        frame = lowpriv.read_out(out) if p.returncode == 0 else None
        return frame if frame and len(frame) > 500 else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        wd.cleanup()


async def _see(msg) -> str | None:
    """Описание фото / статичного стикера / картинки-файла; None — если это не картинка.
    Название файла — тоже подсказка: оно идёт и модели, которая описывает, и в само описание."""
    fname = gemini_client.nice_name(getattr(msg.file, "name", None)) if msg.file and not msg.sticker else ""
    named = f"файл «{fname}»; " if fname else ""
    mime = "image/jpeg"
    if msg.photo:
        pass
    elif msg.sticker and getattr(msg.file, "mime_type", "") == "image/webp":
        mime = "image/webp"
    elif msg.document and getattr(msg.file, "mime_type", "").startswith("image/") \
            and (msg.file.size or 0) < 10_000_000:
        mime = msg.file.mime_type
    elif msg.video or msg.video_note or msg.gif or (msg.sticker and getattr(msg.file, "mime_type", "") == "video/webm"):
        # Видео, кружок, гифка, видеостикер: качаем не сам ролик, а превью —
        # Telegram хранит его как первый кадр. Этого хватает, чтобы понять, что там.
        # Сначала читаем текст из самого ролика локально (ffmpeg + Tesseract, без API);
        # к модели идём, только если текста в нём нет.
        if (msg.video or msg.gif) and not msg.video_note and (msg.file.size or 0) < 20_000_000 \
                and (getattr(msg.file, "duration", 0) or 0) <= 180:
            stem = f"ocr_{msg.chat_id}_{msg.id}"
            try:
                tmp = await msg.download_media(str(DATA / stem))
                if tmp:
                    txt = await ocr_local.video_text(tmp)
                    if ocr_local.enough(txt):
                        return f"{named}текст в видео: «{txt[:400]}»"
                    # Превью у гифок Telegram отдаёт крошечным и размытым («мыло») — берём настоящий кадр
                    # из середины ролика: файл уже скачан.
                    frame = await _mid_frame(tmp)
                    if frame:
                        try:
                            return named + "кадр из ролика: " + await describe_image(frame, "image/jpeg", fname)
                        except Exception as exc:  # noqa: BLE001
                            log.warning("кадр #%s не распознался: %s", msg.id, str(exc)[:150])
            except Exception as exc:  # noqa: BLE001
                log.warning("видео #%s не прочиталось: %s", msg.id, str(exc)[:150])
            finally:
                # По имени, а не по результату: при отмене по таймауту посреди
                # скачивания пути ещё нет, а недокачанный файл уже лежит.
                for f in DATA.glob(stem + "*"):
                    f.unlink(missing_ok=True)
        try:
            data = await msg.download_media(bytes, thumb=-1)
        except Exception as exc:  # noqa: BLE001
            log.warning("превью #%s не скачалось: %s", msg.id, str(exc)[:150])
            return None
        if not data:
            return None
        try:
            desc = await describe_image(data, "image/jpeg", fname)
        except Exception as exc:  # noqa: BLE001
            log.warning("превью #%s не распозналось: %s", msg.id, str(exc)[:150])
            return named.rstrip("; ") or None   # картинку не разобрали — остаётся хотя бы название
        return f"{named}первый кадр: {desc}"
    else:
        return None
    try:
        data = await msg.download_media(bytes)
        # Скриншоты и мемы с подписью читаем локально; модель — только когда
        # текста нет и картинку надо именно описать.
        try:
            txt = await ocr_local.image_text(data)
        except Exception as exc:  # noqa: BLE001
            txt = ""
            log.warning("OCR #%s не удался: %s", msg.id, str(exc)[:150])
        if ocr_local.enough(txt):
            return f"{named}текст на картинке: «{txt[:400]}»"
        return named + await describe_image(data, mime, fname)
    except Exception as exc:  # noqa: BLE001
        log.warning("картинка #%s не распозналась: %s", msg.id, str(exc)[:150])
        return None


# Слова, на массу которых срабатывает входной фильтр Google (PROHIBITED_CONTENT):
# порно-лексика и тяжёлый мат. Проверено на реальной ленте: со звёздочками вместо
# них тот же запрос проходит, а смысл разговора модель понимает по-прежнему.
HEAVY = re.compile(
    r"\b\w*(?:порн|трах|изнасил|выеб|ебал|ебут|ебать|ебу\b|отсос|соса|минет|дроч|шлюх|педо|инцест|месячн|сперм|"
    r"кончи|конча|девственн|сиськ|пизд|хуй|хуе|хуя|вагин|анал\b|анальн|секс|бля|сука|суки|ебан|еба|нахуй|нахер|"
    r"мудак|пидор|гандон|залуп|говн|срать|ссать|жоп)\w*", re.IGNORECASE)
HEAVY_LIMIT = int(os.getenv("USERBOT_HEAVY_LIMIT", "25"))  # столько таких слов в ленте — смягчаем заранее
SOFT_NOTE = "\n(Часть грубых слов в ленте скрыта звёздочками. Сам звёздочками не пиши.)"


def soften(text: str) -> str:
    # Его собственное имя не трогаем, даже если оно матерное: иначе классификатору
    # сообщали бы, что «Я» зовут «х****», и любое замазанное слово выглядело бы обращением.
    return HEAVY.sub(lambda m: m.group(0) if own_name_word(m.group(0))
                     else m.group(0)[0] + "*" * (len(m.group(0)) - 1), text)


LIVE_MODEL = os.getenv("USERBOT_LIVE_MODEL", "gemini-3.8-live")  # пусто — запасной путь выключен
_live_next = [0]


# ---------- очередь моделей для ответов в чате (задаётся в админке: вкл/выкл и порядок) ----------
# DATA/providers.json: {"chain": [{"id": "nvidia:<модель>" | "deepseek:<модель>" | "gemini:strong" | "gemini:lite",
# "on": bool}, ...], "off": ["nvidia" | "deepseek" | "gemini", ...]}. Файла нет — порядок как в настройках env.
# Читается на каждый ответ (по времени изменения файла), перезапуск не нужен. Касается только самих реплик в чате:
# классификаторы, сводки, озвучка и помощник работают на Gemini как раньше.
CHAIN_FILE = DATA / "providers.json"
_chain = {"mtime": -1.0, "ids": None}


def chain_ids() -> list[str]:
    try:
        mtime = CHAIN_FILE.stat().st_mtime
    except OSError:
        mtime = 0.0
    if _chain["ids"] is not None and mtime == _chain["mtime"]:
        return _chain["ids"]
    ids: list[str] = []
    if mtime:
        try:
            d = json.loads(CHAIN_FILE.read_text(encoding="utf-8"))
            off = set(d.get("off") or [])
            ids = [str(x["id"]) for x in d.get("chain") or []
                   if isinstance(x, dict) and x.get("on") and str(x.get("id", "")).split(":")[0] not in off]
        except (OSError, ValueError, KeyError, TypeError):
            ids = []
    if not mtime:
        ids = ([f"nvidia:{m}" for m in NVIDIA_MODELS] if NVIDIA_CHAT else []) \
            + ([f"deepseek:{DEEPSEEK_MODEL}"] if DEEPSEEK_DEFAULT else []) \
            + (["gemini:strong"] if STRONG_FIRST else []) + ["gemini:lite"]
    _chain.update(mtime=mtime, ids=ids)
    log.info("очередь моделей для ответов: %s", ", ".join(ids) or "пусто")
    return ids


async def chain_call(eid: str, system: str, text: str) -> tuple[str, str] | None:
    """Один сторонний провайдер из очереди: (текст, модель) или None."""
    prov, _, model = eid.partition(":")
    if prov == "nvidia":
        return await nvidia_text(system, text, force=True, models=[model])
    if prov == "deepseek":
        got = await deepseek_text(system, text)
        return (got, DEEPSEEK_MODEL) if got else None
    return None


# ---------- NVIDIA: ответы в чате на бесплатных ключах NVIDIA (проба) ----------
# Включается USERBOT_NVIDIA_CHAT=1 в настройках экземпляра, ключи — NVIDIA_API_KEY* там же.
NVIDIA_CHAT = os.getenv("USERBOT_NVIDIA_CHAT", "0") == "1"
NVIDIA_MODELS = [m.strip() for m in os.getenv(
    "USERBOT_NVIDIA_MODELS", "thinkingmachines/inkling-2-small,nvidia/nemotron-3-ultra-550b-a55b").split(",") if m.strip()]
NVIDIA_TIMEOUT = float(os.getenv("USERBOT_NVIDIA_TIMEOUT", "15"))
NVIDIA_USAGE = DATA / "nvidia_usage.json"   # {день: {requests, failed, seconds, prompt, completion, <модель>: n}}
_nv = {"http": None, "n": 0, "off": {}}


def _nvidia_count(**add) -> None:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        d = json.loads(NVIDIA_USAGE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    rec = d.setdefault(day, {})
    for k, v in add.items():
        rec[k] = round(rec.get(k, 0) + v, 1)
    try:
        NVIDIA_USAGE.write_text(json.dumps({k: d[k] for k in sorted(d)[-60:]}, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


async def nvidia_text(system: str, text: str, force: bool = False, models: list | None = None) -> tuple[str, str] | None:
    """Ответ модели с витрины NVIDIA: (текст, модель). None — не вышло, тогда отвечает следующий по очереди.
    Модели пробуем по порядку, ключи — по кругу; модель, давшая сбой, пропускаем 5 минут."""
    import tools
    keys = tools.nvidia_keys()
    if not keys or not (NVIDIA_CHAT or force):
        return None
    try:
        import httpx
        if _nv["http"] is None:
            _nv["http"] = httpx.AsyncClient(timeout=NVIDIA_TIMEOUT, trust_env=False)   # к моделям — напрямую, мимо прокси из окружения
    except Exception:  # noqa: BLE001
        return None
    if time.time() < _nv.get("down", 0):
        return None   # сервис NVIDIA недавно не отвечал — не ждём по 15 секунд на каждой его модели подряд
    for model in (models or NVIDIA_MODELS):
        if time.time() < _nv["off"].get(model, 0):
            continue
        _nv["n"] += 1
        started = time.time()
        try:
            r = await _nv["http"].post("https://integrate.api.nvidia.com/v1/chat/completions",
                                       headers={"Authorization": "Bearer " + keys[_nv["n"] % len(keys)]},
                                       json={"model": model, "max_tokens": 1500,
                                             "messages": [{"role": "system", "content": system + langguard.NOTE},
                                                          {"role": "user", "content": text}]})
            if r.status_code != 200:
                raise RuntimeError(f"{r.status_code} {r.text[:120]}")
            d = r.json()
            out = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            out = re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()
            if not out:
                raise RuntimeError("пустой ответ")
            bad = langguard.problem(out, text[-3000:])
            if bad:
                # Каша из алфавитов — ответ в чат не идёт, отвечает следующая модель. Саму модель на паузу
                # не ставим: это случайный сбой одного ответа, а не недоступность.
                _nvidia_count(failed=1)
                log.warning("NVIDIA %s: %s — ответ отброшен: %r", model, bad, out[:120])
                continue
            u = d.get("usage") or {}
            took = time.time() - started
            _nvidia_count(requests=1, seconds=took, prompt=int(u.get("prompt_tokens") or 0),
                          completion=int(u.get("completion_tokens") or 0), **{model.split("/")[-1]: 1})
            log.info("NVIDIA %s: %.1f c, вход %s токенов, выход %s", model, took, u.get("prompt_tokens"), u.get("completion_tokens"))
            return out, model
        except Exception as exc:  # noqa: BLE001
            _nv["off"][model] = time.time() + 300
            if "timeout" in type(exc).__name__.lower():
                _nv["down"] = time.time() + 300   # зависла — скорее всего, зависнут и остальные модели NVIDIA
            _nvidia_count(failed=1)
            log.warning("NVIDIA %s не ответила (%s) — 5 минут без неё", model, str(exc)[:100] or type(exc).__name__)
    return None


# ---------- DeepSeek: ответы в чате первым, Gemini — запасной ----------
# Платный API без суточных квот. Включается ключом DEEPSEEK_API_KEY в настройках экземпляра.
DEEPSEEK_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_DEFAULT = bool(DEEPSEEK_KEY) and os.getenv("USERBOT_DEEPSEEK", "1") == "1"   # включён ли, пока в админке порядок не задан
DEEPSEEK_MODEL = os.getenv("USERBOT_DEEPSEEK_MODEL", "deepseek-flash")
DEEPSEEK_EFFORT = os.getenv("USERBOT_DEEPSEEK_EFFORT", "low")
DEEPSEEK_TIMEOUT = float(os.getenv("USERBOT_DEEPSEEK_TIMEOUT", "25"))
DEEPSEEK_DAY_TOKENS = int(os.getenv("USERBOT_DEEPSEEK_DAY_TOKENS", "0") or 0)   # потолок токенов в сутки, 0 — без потолка
DEEPSEEK_USAGE = DATA / "deepseek_usage.json"   # {день: {requests, prompt, cached, completion, failed}}
_ds = {"http": None, "off": 0.0}


def deepseek_usage() -> dict:
    try:
        d = json.loads(DEEPSEEK_USAGE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _deepseek_count(**add) -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = deepseek_usage()
    rec = d.setdefault(day, {})
    for k, v in add.items():
        rec[k] = rec.get(k, 0) + v
    try:
        DEEPSEEK_USAGE.write_text(json.dumps({k: d[k] for k in sorted(d)[-60:]}, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return rec


async def deepseek_text(system: str, text: str) -> str | None:
    """Ответ DeepSeek. None — не вышло (нет ключа, ошибка, таймаут, потолок): тогда отвечает Gemini."""
    if not DEEPSEEK_KEY or time.time() < _ds["off"]:
        return None
    if DEEPSEEK_DAY_TOKENS:
        today = deepseek_usage().get(datetime.now(timezone.utc).strftime("%Y-%m-%d"), {})
        if today.get("prompt", 0) + today.get("completion", 0) >= DEEPSEEK_DAY_TOKENS:
            return None
    try:
        import httpx
        if _ds["http"] is None:
            _ds["http"] = httpx.AsyncClient(timeout=DEEPSEEK_TIMEOUT, trust_env=False)   # к моделям — напрямую, мимо прокси из окружения
        r = await _ds["http"].post("https://api.deepseek.com/chat/completions",
                                   headers={"Authorization": "Bearer " + DEEPSEEK_KEY},
                                   json={"model": DEEPSEEK_MODEL, "max_tokens": 3000, "reasoning_effort": DEEPSEEK_EFFORT,
                                         "messages": [{"role": "system", "content": system},
                                                      {"role": "user", "content": text}]})
        if r.status_code != 200:
            # 401/402 (ключ, баланс) — надолго; остальное — короткая пауза
            _ds["off"] = time.time() + (1800 if r.status_code in (401, 402) else 120)
            _deepseek_count(failed=1)
            log.warning("DeepSeek ответил %s: %s — отвечает Gemini", r.status_code, r.text[:160])
            return None
        d = r.json()
        u = d.get("usage") or {}
        out = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        day = _deepseek_count(requests=1, prompt=int(u.get("prompt_tokens") or 0),
                              cached=int(u.get("prompt_cache_hit_tokens") or 0),
                              completion=int(u.get("completion_tokens") or 0))
        log.info("DeepSeek: вход %s токенов (из кэша %s), выход %s; за сутки запросов %s, вход %s, выход %s",
                 u.get("prompt_tokens"), u.get("prompt_cache_hit_tokens"), u.get("completion_tokens"),
                 day.get("requests"), day.get("prompt"), day.get("completion"))
        return out.strip() or None
    except Exception as exc:  # noqa: BLE001
        _ds["off"] = time.time() + 60
        _deepseek_count(failed=1)
        log.warning("DeepSeek не ответил (%s) — отвечает Gemini", str(exc)[:100] or type(exc).__name__)
        return None


async def live_text(system: str, text: str) -> str | None:
    """Ответ через Live API (разговорный режим Gemini). Текстом эти модели не отвечают,
    только голосом, — берём расшифровку их же озвучки. Лимит поминутный и на каждый
    ключ свой, поэтому ключи перебираем по кругу. None — если не вышло ни на одном."""
    if not LIVE_MODEL:
        return None
    cfg = types.LiveConnectConfig(response_modalities=["AUDIO"], system_instruction=system,
                                  output_audio_transcription=types.AudioTranscriptionConfig())

    async def one(cl) -> str:
        out = ""
        async with cl.aio.live.connect(model=LIVE_MODEL, config=cfg) as session:
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)
            async for m in session.receive():
                sc = m.server_content
                if sc and sc.output_transcription and sc.output_transcription.text:
                    out += sc.output_transcription.text
                if sc and sc.turn_complete:
                    break
        return out.strip()

    clients = gemini_client._clients
    for k in range(len(clients)):
        i = (_live_next[0] + k) % len(clients)
        if not gemini_client.key_alive(i):
            continue
        try:
            out = await asyncio.wait_for(one(clients[i]), 25)
        except Exception as exc:  # noqa: BLE001
            gemini_client.note_key_error(i, exc)
            log.warning("%s: ключ #%d не ответил: %s", LIVE_MODEL, i + 1, str(exc)[:100] or type(exc).__name__)
            continue
        _live_next[0] = (i + 1) % len(clients)
        if out:
            return out
    return None


LIVE_SPEAK_PROMPT = ("Ты озвучиваешь чужие реплики. Тебе присылают текст — произнеси его вслух слово в слово, на том же языке, "
                     "живо и по-разговорному, как человек в голосовом сообщении. Ничего не добавляй от себя: не отвечай на "
                     "текст, не комментируй, не здоровайся и не прощайся. Только сам текст.")


async def live_speak(text: str, voice: str = "") -> tuple[bytes, int, str] | None:
    """Озвучка через Live-модель: у неё нет лимита запросов (у моделей озвучки — 10 в сутки на ключ).
    Возвращает (звук PCM 16 бит моно, частота, что она на самом деле сказала) или None."""
    if not LIVE_MODEL:
        return None
    cfg = types.LiveConnectConfig(
        response_modalities=["AUDIO"], system_instruction=LIVE_SPEAK_PROMPT,
        output_audio_transcription=types.AudioTranscriptionConfig(),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice or TTS_VOICE))))

    async def one(cl) -> tuple[bytes, int, str]:
        audio, said, rate = bytearray(), "", 24000
        async with cl.aio.live.connect(model=LIVE_MODEL, config=cfg) as session:
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text="Произнеси: " + text)]), turn_complete=True)
            async for m in session.receive():
                sc = m.server_content
                if sc and sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        blob = getattr(part, "inline_data", None)
                        if blob and blob.data:
                            audio += blob.data
                            r = re.search(r"rate=(\d+)", blob.mime_type or "")
                            if r:
                                rate = int(r.group(1))
                if sc and sc.output_transcription and sc.output_transcription.text:
                    said += sc.output_transcription.text
                if sc and sc.turn_complete:
                    break
        return bytes(audio), rate, said.strip()

    clients = gemini_client._clients
    for k in range(len(clients)):
        i = (_live_next[0] + k) % len(clients)
        if not gemini_client.key_alive(i):
            continue
        try:
            audio, rate, said = await asyncio.wait_for(one(clients[i]), 40)
        except Exception as exc:  # noqa: BLE001
            gemini_client.note_key_error(i, exc)
            log.info("озвучка через %s: ключ #%d не ответил: %s", LIVE_MODEL, i + 1, str(exc)[:100] or type(exc).__name__)
            continue
        _live_next[0] = (i + 1) % len(clients)
        if len(audio) > 4000:
            return audio, rate, said
    return None


def blocked(response) -> bool:
    """Запрос отклонён фильтром на входе: ответа нет вообще, только причина отказа."""
    fb = getattr(response, "prompt_feedback", None)
    return bool(fb and fb.block_reason) and not response.text


# Сводка старой части ленты: id(feed) -> {"text": ..., "upto": id последнего сжатого сообщения}.
DIGESTS: dict[int, dict] = {}

DIGEST_PROMPT = """Ты сжимаешь кусок переписки группового чата. Строки в нём — `#номер [Имя] (в ответ на #номер): текст`. Один участник подписан «Я» — для него и пишется сводка: он будет читать продолжение, и ему нужно понимать, что было раньше.
Напиши 4–8 коротких строк по-русски, в третьем лице, называя людей по именам, как они подписаны:
- какие темы шли и чем кончились;
- кто с кем говорил или спорил;
- кто что спрашивал и остался без ответа;
- только если в куске есть строки с меткой [Я]: как люди обращались к «Я» и что «Я» им отвечал, коротко; если «Я» уже долго препирается с кем-то — так и напиши, сколько примерно;
- общий тон чата.
Строго: «Я» — это ТОЛЬКО автор строк с меткой [Я]. Слова «я», «меня», «мне» внутри чужой строки относятся к автору этой строки, а не к «Я». Если строк [Я] в куске нет — «Я» тут не участвовал, ничего о нём не пиши и никого «Я» не называй.
Мат и оскорбления не цитируй — пересказывай нейтрально. Ничего не выдумывай и не оценивай. Если дана предыдущая сводка — объедини с ней: убери закрытые и устаревшие темы, оставь то, что ещё может пригодиться. Только текст сводки, без вступлений."""


async def _digest_once(rows: list[dict], me_id: int, title: str, prev: str = "") -> str | None:
    """Сводка одного куска. None — фильтр Google отклонил запрос."""
    bare = [{**r, "media": re.sub(r":.*\]$", "]", r["media"], flags=re.S)} for r in rows]
    text = soften("\n".join(_line(r, me_id) for r in bare))
    # Сколько строк «Я» в куске — подсказываем прямо: слабая модель сводки, не найдя
    # ни одной, назначала «Я» кого-то из участников, и бот считал чужие слова своими.
    mine = sum(1 for r in rows if r["sender_id"] == me_id)
    head = (f"Строк [Я] в этом куске: {mine}." if mine
            else "Строк [Я] в этом куске нет: «Я» здесь не писал — о нём ничего не пиши.")
    if prev:
        text = f"Предыдущая сводка (ещё раньше):\n{prev}\n\nДальше в чате ({head}):\n{text}"
    else:
        text = f"{head}\n\n{text}"
    cfg = types.GenerateContentConfig(system_instruction=DIGEST_PROMPT, temperature=0.2)
    content = gemini_client.user_part(f"Чат: {title}\n\n{text}")
    response, _ = await _request(BULK_CHAIN, "ub_bulk", [content], cfg=cfg)
    if blocked(response):
        return None
    return (response.text or "").strip()[:1500]


async def make_digest(rows: list[dict], me_id: int, title: str, prev: str = "") -> str:
    got = await _digest_once(rows, me_id, title, prev)
    if got is not None:
        return got
    # Весь кусок фильтр не пропустил (в чате грязно). Сводим по частям: что проходит — пересказываем,
    # что нет — пропускаем; иначе сводка в таком чате застывала на последней удачной.
    log.warning("%s: сводку отклонил фильтр Google — свожу по частям", title)
    summary, skipped = prev, 0
    for k in range(0, len(rows), 12):
        part = await _digest_once(rows[k:k + 12], me_id, title, summary)
        if part is None and summary:
            part = await _digest_once(rows[k:k + 12], me_id, title, "")  # вдруг мешала прежняя сводка
            if part:
                part = (summary + "\n" + part)[-1500:]
        if part:
            summary = part
        else:
            skipped += 1
    if skipped:
        log.warning("%s: сводка по частям: пропущено кусков %d из %d", title, skipped, (len(rows) + 11) // 12)
    return "" if summary == prev else summary


# Подсказки из истории (его прошлые сообщения, нить разговора, свои реплики) в «грязном» чате сами
# отравляют запрос: фильтр Google отклонял всё подряд, даже с лентой в 3 строки, потому что отказ
# вызывали 100 его прошлых сообщений в подсказке. Такие блоки помечаются и при отказе выбрасываются:
# уровень 1 — «что он писал раньше», уровень 2 — нить, свои реплики, похожие ответы, воспоминания.
_DROP = re.compile(r"\n\n\x1e(\d)(.*?)\x1f", re.S)
POISON: dict = {}  # (id(лента чата), тема) -> (с какого шага запрос прошёл, когда, weakref на ленту)


_STABLE = ("ОСОБАЯ РОЛЬ", "В ЭТОМ чате", "ПРАВИЛА ЭТОГО ЧАТА", "В этом чате можно делиться", "Команды боту чата",
           "Если он просит тебя сказать", "Этот человек —", "Упоминать людей")


def droppable(text: str, level: int) -> str:
    return f"\n\n\x1e{level}{text.lstrip()}\x1f" if text and text.strip() else ""


def reason_view(reason: str, level: int) -> str:
    return _DROP.sub(lambda m: "" if int(m.group(1)) <= level else "\n\n" + m.group(2), reason)


# Когда запрос к модели окончательно отклонил фильтр Google (по ленте чата) — чтобы чат,
# где это включено (style → "filter_notice": true), мог написать об этом предупреждение.
BLOCKED_AT: dict[int, float] = {}
FILTER_NOTICE = os.getenv("USERBOT_FILTER_NOTICE_TEXT", "⚠️ Запрос отклонён фильтром Google")


class GoogleBlocked(Exception):
    """Ответ помощника отклонён фильтром Google."""


async def ask(feed: deque, me_id: int, reason: str, style: str = "", fix: str = "", mood: str = "",
              people: str = "") -> str:
    # Ключи DIGESTS/BLOCKED_AT/POISON — по настоящей ленте чата: topic_view в чате с темами отдаёт каждый раз
    # новый deque, и его id() ни с чем не совпадал (а адрес освобождённого deque доставался другому чату).
    feed_key = id(feed)
    poison_key = (feed_key, TOPIC.get() if CHAT_TOPICS.get() is not None else None)
    feed_ref = weakref.ref(feed)
    feed = topic_view(feed)
    system = PROMPT_FILE.read_text(encoding="utf-8")
    system += "\n\nО тебе:\n" + ME["line"]
    if PERSONA_FILE.exists():
        system += "\n" + PERSONA_FILE.read_text(encoding="utf-8").strip()
    actx = ASK_CTX.get() or {}
    # Общие запреты не подаём там, где их же снимают ниже: противоречия сбивают модель.
    if "женском роде" in system:
        system = re.sub(r"\n- О себе пиши в мужском роде\.", "", system)
    if actx.get("loose"):
        system = re.sub(r"\n- Мат можно к месту[^\n]*", "", system)
        system = system.replace(" К людям относишься по-доброму; подкалываешь беззлобно и не первым.", "")
        system = system.replace(" На наезд или посыл обычно отвечаешь, коротко и без злости.", " На наезд или посыл обычно отвечаешь.")
    if TOPIC.get() is not None and CHAT_TOPICS.get() is not None:
        others = [v["title"] for k, v in CHAT_TOPICS.get().items() if k != TOPIC.get()][:15]
        system += (f"\n\nЭтот чат разбит на темы (разделы), как форум. Сейчас ты в теме «{topic_title(TOPIC.get())}»: "
                   "лента ниже — только из неё, и твоё сообщение уйдёт в неё же. Пиши по предмету этой темы; "
                   "о чём раздел, видно по его названию и ленте."
                   + (" Другие темы чата: " + ", ".join(f"«{t}»" for t in others) + "." if others else ""))
    cfg = types.GenerateContentConfig(
        system_instruction=system,
        # На LOW lite-модель отвечала шаблонными отбивками, не вникая в разговор.
        thinking_config=types.ThinkingConfig(thinking_level="HIGH"),
    )
    rows = list(feed)
    # Длинная лента: старую часть модель видит сводкой, дословно — только хвост
    # (всё, что после сжатого куска, но не меньше LIVE_LINES).
    dg = DIGESTS.get(feed_key)
    digest = ""
    if dg and dg.get("text"):
        live = [r for r in rows if r["id"] > dg["upto"]]
        rows = live if len(live) >= LIVE_LINES else rows[-LIVE_LINES:]
        digest = dg["text"]
    elif len(rows) > 60:
        rows = rows[-60:]  # сводки ещё нет — как раньше, 60 строк
    # Google иногда отклоняет сам запрос (PROHIBITED_CONTENT) из-за того, что набралось
    # в ленте: пошлые подписи к картинкам, жёсткий мат. Отказ приходит пустым ответом
    # на любой модели, и раньше бот в таком чате молчал, пока «плохие» сообщения не
    # уедут из ленты. Теперь повторяем с более коротким хвостом ленты.
    # Срабатывает он не на промпт и не на одно сообщение, а на общую массу (проверено:
    # без системной инструкции отказ тот же, а без описаний картинок запрос проходит).
    # Поэтому сначала убираем описания картинок — разговор остаётся целиком, — и только
    # потом укорачиваем ленту.
    bare = [{**r, "media": re.sub(r":.*\]$", "]", r["media"], flags=re.S)} for r in rows]
    # Грубых слов в ленте много — фильтр почти наверняка сработает: смягчаем сразу,
    # не тратя запрос на заведомый отказ. Иначе шлём как есть и смягчаем только при отказе.
    heavy = sum(len(HEAVY.findall(_line(r, me_id))) for r in rows) >= HEAVY_LIMIT
    # (сколько строк ленты, какая лента, смягчать ли, сколько подсказок из истории выбросить)
    steps = [(len(rows), rows, True, 0), (len(rows), bare, True, 0), (len(rows), bare, True, 1),
             (len(rows), bare, True, 2), (20, bare, True, 2), (8, bare, True, 2), (3, bare, True, 2)]
    if not heavy:
        steps.insert(0, (len(rows), rows, False, 0))
    # Недавно запрос прошёл только с урезанием — начинаем сразу оттуда, а не с заведомых отказов.
    start, when, owner = POISON.get(poison_key, (0, 0.0, None))
    if owner is None or owner() is not feed_ref():   # запись осталась от другой, уже удалённой ленты
        start = 0
    live, response, model = None, None, "?"
    if time.time() - when < 600 and 0 < start < len(steps):
        steps = steps[start:]
    else:
        start = 0
    style0, people0 = style, people
    ds_tried = False
    chain = chain_ids()
    gem = [x for x in chain if x.startswith("gemini:")]
    cut = next((i for i, x in enumerate(chain) if x.startswith("gemini:")), len(chain))
    pre, post = chain[:cut], [x for x in chain[cut:] if not x.startswith("gemini:")]
    # сильные Gemini первыми — тем, кто обратился (или всем, если облегчённые выключены)
    strong_first = "gemini:strong" in gem and (
        "gemini:lite" not in gem or (gem.index("gemini:strong") < gem.index("gemini:lite") and actx.get("strong")))
    lite_models = CHAT_MODELS if gem == ["gemini:lite", "gemini:strong"] or set(gem) == {"gemini:lite", "gemini:strong"} \
        else WEAK_MODELS if "gemini:lite" in gem else None
    for n_step, (tail, src, soft, drop) in enumerate(steps, start):
        if tail > len(rows):
            continue
        style, people = ("", "") if drop >= 2 and tail <= 20 else (style0, people0)
        text = "Лента чата:\n" + "\n".join(_line(r, me_id) for r in src[-tail:])
        if digest and tail > 20:
            text = (f"Что было в чате раньше (сжато; «Я» в сводке — это ты, а если тебя там нет, "
                    f"ты тогда не писал):\n{digest}\n\n" + text)
        if soft:
            text = soften(text) + SOFT_NOTE
            style = soften(style)
        why_now = reason_view(reason, drop)
        if soft:
            why_now = soften(why_now)
        # Порядок: сначала справки и указания, потом лента, последним — на что отвечать. Раньше само
        # сообщение и причина стояли в середине, а после них шло ещё вдвое больше инструкций.
        head, _, more = why_now.strip().partition("\n\n")
        # Постоянное (роль, правила чата, форматы) — в самое начало: одинаковое начало запроса провайдер берёт
        # из кэша, а это дешевле. Меняющееся от ответа к ответу — после.
        blocks = [b for b in more.split("\n\n") if b.strip()]
        fixed = [b for b in blocks if b.lstrip().startswith(_STABLE)]
        rest = [b for b in blocks if not b.lstrip().startswith(_STABLE)]
        text = "\n\n".join(x.strip() for x in (*fixed, people, style, mood, *rest) if x and x.strip()) + "\n\n" + text
        text = text.strip() + f"\n\nСейчас: {head}"
        if fix:
            text += f"\n\n{fix}"
        live = None
        try:   # последний запрос целиком — для разбора «почему модель так ответила»
            (DATA / "last_prompt.txt").write_text(f"=== SYSTEM ({len(system)} зн.)\n{system}\n\n=== ЗАПРОС ({len(text)} зн.)\n{text}\n", encoding="utf-8")
            log.info("запрос к модели: инструкция %d зн., лента и подсказки %d зн.", len(system), len(text))
        except OSError:
            pass
        if not ds_tried:   # сторонние провайдеры, стоящие в очереди до Gemini, — один раз за ответ
            ds_tried = True
            for eid in pre:
                got_alt = await chain_call(eid, system, text)
                if got_alt:
                    live, model = got_alt
                    break
            if live is not None:
                break
        if not gem:   # Gemini в очереди выключен целиком: остались только сторонние, стоящие после
            for eid in post:
                got_alt = await chain_call(eid, system, text)
                if got_alt:
                    live, model = got_alt
                    break
            if live is None:
                raise RuntimeError("ни одна включённая модель не ответила (Gemini выключен в очереди моделей)")
            break
        response = None
        if strong_first and MODELS and time.time() > STRONG_OFF[0]:
            try:
                gemini_client._current["ub_strong"] = 0
                response, model = await asyncio.wait_for(gemini_client._request(
                    list(MODELS), "ub_strong", [gemini_client.user_part(text)], _waited=True,
                    # сильной модели хватает короткого размышления: на HIGH она не укладывалась в срок
                    cfg=types.GenerateContentConfig(system_instruction=system,
                                                    thinking_config=types.ThinkingConfig(thinking_level="LOW"))),
                    STRONG_TIMEOUT)
            except (Exception, asyncio.TimeoutError) as exc:  # noqa: BLE001
                # Зависли или исчерпаны на всех ключах — 10 минут не тратим на них время, отвечают облегчённые.
                STRONG_OFF[0] = time.time() + 600
                log.info("сильные модели не ответили (%s) — 10 минут отвечают облегчённые", str(exc)[:80] or type(exc).__name__)
                response = None
        try:
            if response is None:
                if not lite_models:
                    raise RuntimeError("сильные Gemini не ответили, а облегчённые выключены")
                response, model = await _request(lite_models, "ub_chat", [gemini_client.user_part(text)], cfg=cfg,
                                                 timeout=30)
        except Exception as exc:  # noqa: BLE001
            for eid in post:   # сторонние провайдеры, стоящие в очереди после Gemini
                got_alt = await chain_call(eid, system, text)
                if got_alt:
                    live, model = got_alt
                    break
            if live is not None:
                log.warning("Gemini не ответил (%s) — ответил %s", str(exc)[:80] or type(exc).__name__, model)
                break
            # Обычные модели зависли или все отдали 503 — запасной путь через Live API:
            # у него своя квота и свои серверы.
            log.warning("обычные модели не ответили (%s) — пробую %s", str(exc)[:80] or type(exc).__name__, LIVE_MODEL)
            live = await live_text(system, text)
            if live is None:
                raise
            model = LIVE_MODEL
            break
        if not blocked(response):
            if n_step >= 2:
                POISON[poison_key] = (n_step, time.time(), feed_ref)
            else:
                POISON.pop(poison_key, None)
            break
        log.warning("запрос отклонён фильтром Google (лента %d строк%s%s%s) — пробую урезать", tail,
                    ", грубые слова скрыты" if soft else "", "" if src is rows else ", без описаний картинок",
                    "" if not drop else ", без его прошлых сообщений" if drop == 1 else ", без подсказок из истории")
    if live is None and response is None:   # лента короче самого короткого шага — запросов не было
        return ""
    if live is None and blocked(response):
        BLOCKED_AT[feed_key] = time.time()  # отклонено и после всех урезаний ленты
    answer = (live if live is not None else response.text or "").strip()
    # Служебные строки иногда приклеены к тексту без переноса («…вечностиMOOD: 0» — так
    # отдаёт Live-модель): тогда они не распознавались, и фильтр блокировал весь ответ.
    answer = re.sub(r"[ \t]*(?<!\n)(?<![A-Z])(MOOD|REACT|GIF|IMG|STICKER|SOUND|VOICE|RULE|TO):", r"\n\1:", answer).strip()
    answer = strip_feed_prefix(answer)
    log.info("модель %s: %r", model, answer[:200])
    return answer


# Пометки из формата ленты (`#123 [Имя] (в ответ на #45): текст`), которые модель иногда
# копирует в начало ответа. Раньше снималась только связка с квадратными скобками, и
# голое «(в ответ на #45): …» уходило в чат.
_FEED_PREFIX = re.compile(r"^\s*(?:#\d+\s*)?(?:\[[^\]\n]*\]\s*)?(?:\(в ответ на #\d+\)\s*)?:\s*")
_REPLY_MARK = re.compile(r"^\s*(?:#\d+\s*)?\(в ответ на #\d+\)\s*:?\s*")
# «#12 [Я] привет» — без двоеточия, но с номером и подписью (голое «#5 лучший» не трогаем).
_ID_LABEL = re.compile(r"^\s*#\d+\s*\[[^\]\n]*\]\s*(?:\(в ответ на #\d+\)\s*)?")


def strip_feed_prefix(answer: str) -> str:
    for _ in range(3):
        m = _FEED_PREFIX.match(answer)
        if m and m.group(0).strip(" :\t\n"):  # совпало не одно двоеточие — это пометка ленты
            answer = answer[m.end():]
            continue
        m = _REPLY_MARK.match(answer) or _ID_LABEL.match(answer)
        if m:
            answer = answer[m.end():]
            continue
        break
    return answer


REACT_LINE = re.compile(r"^\s*REACT:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)


def split_react(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «REACT: 😂» от текста ответа."""
    m = REACT_LINE.search(answer)
    if not m:
        return answer, None
    return REACT_LINE.sub("", answer).strip(), m.group(1)


async def send_reaction(c: TelegramClient, entity, msg_id: int, emoji: str) -> bool:
    if "react" in CHECKS and emoji not in REACT_OK:
        log.info("реакция %s на #%s не поставлена: не из разрешённых", emoji, msg_id)
        return False
    try:
        await c(SendReactionRequest(peer=entity, msg_id=msg_id,
                                    reaction=[ReactionEmoji(emoticon=emoji)]))
        log.info("реакция %s на #%s", emoji, msg_id)
        return True
    except Exception as exc:  # noqa: BLE001 — в группе эмодзи может быть запрещён
        log.warning("реакция %s на #%s не поставилась: %s", emoji, msg_id, exc)
        return False


GIF_LINE = re.compile(r"^\s*GIF:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def sloppy(text: str, typo_rate: float = 0.05) -> str:
    """Небрежный стиль: с заглавной в начале (автокоррекция), без точек, почти без запятых,
    изредка опечатка. Модель не всегда слушается промпта — дожимаем тут."""
    if not text:
        return text
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = line.replace("ё", "е").replace("Ё", "Е")
        # Кавычки, тире, многоточие-символ: в мессенджере так не пишут.
        line = re.sub(r"[«»\"“”„‘’`]", "", line)
        line = re.sub(r"\s*[—–]\s*", " ", line)          # длинное/среднее тире
        line = re.sub(r"(^|\s)-(\s|$)", " ", line)        # дефис вместо тире; «кто-то» не трогаем
        line = line.replace("…", "...")
        line = re.sub(r"\s{2,}", " ", line).strip()
        # Запятые: убираем большую часть.
        line = re.sub(r",(?=\s)", lambda m: "," if random.random() < 0.15 else "", line)
        # Аббревиатуры (ИИ, США) — маленькими: капсом с телефона не пишут.
        line = re.sub(r"(?:https?://|www\.)\S+|\b[А-ЯЁA-Z]{2,}\b",   # ссылки не трогаем: в них регистр значим
                      lambda m: m.group(0) if m.group(0)[:4].lower() in ("http", "www.") else m.group(0).lower(), line)
        # Точки в конце фраз (не многоточия, не в числах/ссылках). Где точку убрали,
        # следующая буква — маленькая: без точки клавиатура заглавную не ставит.
        line = re.sub(r"(?<![.\d])\.(?=\s|$)(?!\.)(\s+\w)?", lambda m: (m.group(1) or "").lower(), line)
        # Начало сообщения и фразы после ! ? — с заглавной: так делает автокоррекция клавиатуры.
        if not re.match(r"https?://|www\.", line):
            line = re.sub(r"(^\W*|[!?]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), line)
        lines.append(line)
    text = "\n".join(lines)
    # Опечатка с той же частотой, что у людей в этом чате (style_<группа>.json):
    # переставить две соседние буквы в длинном слове.
    if random.random() < typo_rate:
        text = misclick(text)
    return text


# Раскладки телефонной клавиатуры; третий ряд сдвинут на клавишу вправо (слева Shift).
_KEY_ROWS = (("йцукенгшщзх", "фывапролджэ", "ячсмитьбю"), ("qwertyuiop", "asdfghjkl", "zxcvbnm"))
_NEAR: dict[str, tuple[str, str]] = {}  # буква -> (соседи по ряду, соседи сверху/снизу)
for _rows in _KEY_ROWS:
    _pos = {ch: (r, i + (1 if r == 2 else 0) + (0.5 if r == 1 and len(_rows[0]) == 10 else 0))
            for r, row in enumerate(_rows) for i, ch in enumerate(row)}
    for ch, (r, x) in _pos.items():
        side = "".join(o for o, (r2, x2) in _pos.items() if r2 == r and abs(x2 - x) == 1)
        vert = "".join(o for o, (r2, x2) in _pos.items() if abs(r2 - r) == 1 and abs(x2 - x) <= 0.5)
        _NEAR[ch] = (side, vert)


def misclick(text: str) -> str:
    """Одна опечатка как с телефона: палец попал по соседней клавише. Чаще всего
    буква заменяется соседней по ряду, реже — сверху/снизу, иногда соседняя
    нажимается заодно (лишняя буква) или две буквы меняются местами."""
    words = [m for m in re.finditer(r"[а-яa-z]{4,}", text) if not re.search(r"https?://\S*$", text[:m.start()])]
    if not words:
        return text
    w = random.choice(words)
    i = random.randrange(w.start() + 1, w.end())  # первую букву слова обычно попадают
    side, vert = _NEAR.get(text[i], ("", ""))
    pool = side if (side and (not vert or random.random() < 0.75)) else vert
    roll = random.random()
    if not pool or roll < 0.1:
        if i + 1 < w.end() and text[i] != text[i + 1]:
            return text[:i] + text[i + 1] + text[i] + text[i + 2:]  # перестановка
        return text
    near = random.choice(pool)
    if roll < 0.25:
        return text[:i] + (near + text[i] if random.random() < 0.5 else text[i] + near) + text[i + 1:]  # задел лишнюю
    return text[:i] + near + text[i + 1:]  # мимо клавиши


EMOJI_ONLY = re.compile(r"^[\W_]+$")
# Всё, что осталось от разметки после разбора («REACT: 🤣 😁», «MOOD: 3 (так себе)», «SKIP»).
SERVICE_LINE = re.compile(r"^\s*(?:(?:MOOD|REACT|GIF|IMG|STICKER|SOUND|VOICE|CALL|RULE|TO|DRAW|YT|REPOST)\s*:.*|SKIP\W*)$", re.IGNORECASE | re.MULTILINE)


# ---------- ссылки на YouTube в тему (style → "youtube": true) ----------
# Модель пишет строку «YT: запрос»; бот ищет на YouTube (видео и шортсы), быстрый классификатор выбирает ролик,
# который реально подходит к разговору, — только тогда ссылка уходит в чат. Своих ссылок модель не придумывает:
# адреса YouTube, написанные ею самой, из ответа вырезаются (ролика может не существовать).
YT_LINE = re.compile(r"^\s*YT:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
YT_URL = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com/\S+|youtu\.be/\S+)", re.IGNORECASE)
YT_PER_HOUR = int(os.getenv("USERBOT_YT_PER_HOUR", "4"))
YT_NOTE = ("\n\nВ этом чате можно делиться роликами с YouTube: если к месту (спрашивают, как что-то сделать, где "
           "посмотреть, или хочется показать что-то прямо по теме разговора) — добавь отдельной строкой "
           "`YT: короткий поисковый запрос` по сути темы, на языке чата (для короткого ролика добавь слово shorts). Нечасто и только в "
           "тему; ссылку сам не пиши — её найдут по запросу. О том, что ищешь видео, не пиши.")


# ---------- пересылка того, что уже есть в чате ----------
# Строка «REPOST: #123 #456» — переслать эти сообщения чата (фото, видео, стикеры, текст — хоть свои) копией, без
# «переслано от». Номера — из ленты или из списка медиа, который даётся, когда просят что-то прислать или показать.
REPOST_LINE = re.compile(r"^\s*REPOST:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
REPOST_MAX = 5
_RP_VERB = r"(?:пришли|присылай|скинь|кинь|покажи|перешли|пересылай|перекинь|закинь|отправь|дай|найди|верни|скидывай|кидай)\w*"
_RP_WHAT = r"(?:фот|картин|пикч|видос|видео|ролик|стикер|гиф|мем|войс|голосов|сообщени|скрин|арт)\w*"
REPOST_ASK = re.compile(f"{_RP_VERB}.{{0,40}}{_RP_WHAT}|{_RP_WHAT}.{{0,40}}{_RP_VERB}", re.IGNORECASE | re.S)


# ---------- общая память на все чаты и личку ----------
# USERBOT_SHARED_MEMORY=1: отвечая человеку, бот видит, о чём говорил с ним в ДРУГИХ своих чатах и в личке
# (его последние сообщения там и свои ответы ему), — как живой человек, который помнит собеседника везде.
SHARED_MEMORY = os.getenv("USERBOT_SHARED_MEMORY", "0") == "1"
SHARED_DAYS = int(os.getenv("USERBOT_SHARED_DAYS", "7"))
SHARED_LINES = int(os.getenv("USERBOT_SHARED_LINES", "20"))


def shared_hint(sender_id, here: str, me_id: int) -> str:
    """Разговор с этим человеком в других чатах и в личке: его реплики и ответы бота ему (новые — последними)."""
    if not SHARED_MEMORY or not sender_id:
        return ""
    since = (datetime.now(timezone.utc) - timedelta(days=SHARED_DAYS)).isoformat()
    try:
        db = ubdb.db()
        his = db.execute("SELECT chat, id, date, sender_id, name, text, media, reply_to FROM messages "
                         "WHERE sender_id = ? AND chat != ? AND date >= ? ORDER BY date DESC LIMIT ?",
                         (sender_id, here, since, SHARED_LINES)).fetchall()
        dm = f"dm_{sender_id}"
        mine = db.execute("SELECT chat, id, date, sender_id, name, text, media, reply_to FROM messages m "
                          "WHERE sender_id = ? AND chat != ? AND date >= ? AND (chat = ? OR reply_to IN "
                          "(SELECT id FROM messages WHERE chat = m.chat AND sender_id = ?)) ORDER BY date DESC LIMIT ?",
                          (me_id, here, since, dm, sender_id, SHARED_LINES)).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.info("общая память не прочиталась: %s", str(exc)[:80])
        return ""
    rows = sorted(his + mine, key=lambda r: r[2])[-SHARED_LINES:]
    if not rows:
        return ""
    try:
        titles = json.loads((DATA / "titles.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        titles = {}
    lines = []
    for ch, _i, date, sid, _name, text, media, _rt in rows:
        where = "личка" if ch.startswith("dm_") else str(titles.get(ch, ch))[:30]
        body = " ".join(filter(None, [re.sub(r":.*\]$", "]", media or "", flags=re.S), text or ""])).replace("\n", " ")
        if body:
            lines.append(f"{date[5:16].replace('T', ' ')} [{where}] {'Я' if sid == me_id else 'он'}: {body[:200]}")
    if not lines:
        return ""
    return ("\n\nТы общаешься с этим человеком и в других местах — вот что было там за последние дни (это ты помнишь, "
            "как помнит живой человек; к месту можешь сослаться, но не пересказывай и не путай с этим чатом):\n"
            + "\n".join(lines))


# ---------- подсказки из админки: что бот «знает» ----------
# DATA/notes_<чат>.json: [{"id", "text", "mode": "know"|"drop", "until", "used"}]. «know» — просто знает и пользуется,
# когда к месту; «drop» — при удобном случае ненавязчиво вворачивает в разговор, один раз (потом помечается used).
NOTES_Q = "Сообщение «Я» упоминает или использует это: «{t}»?"


def notes_load(chat: str) -> list:
    try:
        items = json.loads((DATA / f"notes_{chat}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    now = time.time()
    return [n for n in items if not n.get("until") or n["until"] > now]


def notes_save(chat: str, items: list) -> None:
    (DATA / f"notes_{chat}.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def notes_hint(chat: str) -> str:
    items = [n for n in notes_load(chat) if not n.get("used")]
    know = [n["text"] for n in items if n.get("mode") != "drop"]
    drop = [n["text"] for n in items if n.get("mode") == "drop"]
    out = ""
    if know:
        out += ("\n\nТы это знаешь (откуда — не говори, никого не цитируй, просто знаешь; пользуйся, когда к месту):\n- "
                + "\n- ".join(know))
    if drop:
        out += ("\n\nВ разговор стоит ненавязчиво вкинуть вот это — как будто сама/сам вспомнил или к слову пришлось, своими "
                "словами, без «мне сказали» и без резкой смены темы. Если сейчас совсем не к месту — подожди удобного "
                "момента:\n- " + "\n- ".join(drop))
    return out


async def notes_mark_used(chat: str, sent_text: str) -> None:
    """Бот вкинул подсказку «drop» — больше её не предлагаем."""
    items = notes_load(chat)
    drop = [n for n in items if n.get("mode") == "drop" and not n.get("used")]
    if not drop or not sent_text.strip():
        return
    got = await quick_decide(f"Сообщение «Я»: {sent_text[:600]}",
                             {f"n{i}": NOTES_Q.format(t=n["text"][:300]) for i, n in enumerate(drop)})
    if not got:
        return
    used = set()
    for i, n in enumerate(drop):
        if got.get(f"n{i}", 0) >= 0.7:
            used.add(n.get("id"))
            log.info("подсказка #%s вкинута в чат %s: %r", n.get("id"), chat, n["text"][:80])
    if used:
        # Пока шёл запрос к модели, подсказку могли добавить из админки: отмечаем в свежем списке по номерам.
        fresh = notes_load(chat)
        for n in fresh:
            if n.get("id") in used and not n.get("used"):
                n["used"] = int(time.time())
        notes_save(chat, fresh)


NOTE_NOW: dict = {}   # ключ чата → «вкинуть сейчас» (реплика по своей инициативе с этой подсказкой)


# ---------- длина реплик: как у человека ----------
# Люди пишут то коротко, то развёрнуто: чаще коротко, иногда — пару-тройку предложений, особенно если собеседник сам
# написал много. USERBOT_LONG_SHARE — доля «развёрнутых» реплик (и в группах, и в личке).
LONG_SHARE = float(os.getenv("USERBOT_LONG_SHARE", "0.2"))
LONG_WORDS = int(os.getenv("USERBOT_LONG_WORDS", "35"))


def wants_long(partner_text: str) -> bool:
    """Ответить в этот раз развёрнуто: случайно (LONG_SHARE) или потому, что собеседник сам написал много."""
    n = len((partner_text or "").split())
    return random.random() < LONG_SHARE or (n >= 15 and random.random() < 0.6)


def dm_length_hint(partner_text: str) -> str:
    """Личка: та же смесь, что у людей, — чаще коротко, иногда развёрнуто; длинное сообщение — длиннее в ответ."""
    if wants_long(partner_text):
        return (f"\n\nДлина: в этот раз можно развёрнуто — 2–4 предложения (до {LONG_WORDS} слов), если есть что "
                "сказать по делу.")
    n = random.choice([1, 2, 3, 4, 5, 6, 8, 10, 12])
    return ("\n\nДлина: в этот раз коротко, как в мессенджере — " +
            ("одно-два слова или короткая фраза." if n <= 3 else f"примерно {n} слов, одна фраза."))


_LAT = dict(zip("abvgdezijklmnoprstufhcy", "абвгдезийклмнопрстуфхцы"))


def _cyr(text: str) -> str:
    """Латиница → кириллица по буквам: чтобы «BEZZABOTNIY» совпадал с «беззаботного» хотя бы по началу слова."""
    return "".join(_LAT.get(ch, ch) for ch in text)


REPOST_IDS = re.compile(r"REPOST:\s*((?:#?\d{2,}[\s,]*)+)", re.IGNORECASE)


def split_repost(answer: str) -> tuple[str, list[int]]:
    """«REPOST: #1 #2» — отдельной строкой или в начале строки с текстом («REPOST: #8651 вот она»): номера забираем,
    остальной текст строки оставляем ответом."""
    ids = []
    for m in REPOST_IDS.finditer(answer):
        ids += [int(x) for x in re.findall(r"\d{2,}", m.group(1))]
    text = REPOST_IDS.sub("", answer)
    return re.sub(r"[ \t]*\n[ \t]*\n+", "\n", text).strip(), list(dict.fromkeys(ids))[:REPOST_MAX]


def split_yt(answer: str) -> tuple[str, str | None]:
    m = YT_LINE.search(answer)
    text = YT_URL.sub("", YT_LINE.sub("", answer)).strip()
    return text, (m.group(1).strip().strip('"«»')[:100] if m else None)


async def yt_search(query: str) -> list[dict]:
    import httpx
    from urllib.parse import quote
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as hc:
        r = await hc.get("https://www.youtube.com/results?search_query=" + quote(query) + "&hl=ru",
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like "
                                                "Gecko) Chrome/131.0 Safari/537.36", "Accept-Language": "ru-RU,ru;q=0.9"})
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", r.text, re.S)
    if not m:
        return []
    out: list[dict] = []

    def walk(x):
        if isinstance(x, dict):
            v = x.get("videoRenderer")
            if v and v.get("videoId"):
                out.append({"id": v["videoId"], "short": False,
                            "title": "".join(t.get("text", "") for t in v.get("title", {}).get("runs", [])),
                            "channel": "".join(t.get("text", "") for t in v.get("ownerText", {}).get("runs", [])),
                            "len": (v.get("lengthText") or {}).get("simpleText", "")})
            sh = x.get("shortsLockupViewModel")
            if sh:
                vid = ((sh.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint", {}).get("videoId")
                if vid:
                    out.append({"id": vid, "short": True, "channel": "", "len": "",
                                "title": ((sh.get("overlayMetadata") or {}).get("primaryText") or {}).get("content", "")})
            for val in x.values():
                walk(val)
        elif isinstance(x, list):
            for val in x:
                walk(val)
    walk(json.loads(m.group(1)))
    seen, uniq = set(), []
    for v in out:
        if v["id"] not in seen and v["title"]:
            seen.add(v["id"])
            uniq.append(v)
    return uniq


async def yt_pick(query: str, ctx: str, used: set) -> dict | None:
    """Лучший ролик по запросу, если он действительно в тему разговора (иначе None)."""
    try:
        found = [v for v in await yt_search(query) if v["id"] not in used and not lewd_title(v["title"] + " " + v["channel"])]
    except Exception as exc:  # noqa: BLE001
        log.info("YouTube: поиск %r не вышел: %s", query, str(exc)[:80])
        return None
    if "short" in query.lower():
        found.sort(key=lambda v: not v["short"])
    found = found[:8]
    if not found:
        return None
    qs = {f"v{i}": (f"Ролик «{v['title']}»" + (f" (канал {v['channel']})" if v["channel"] else "") +
                    " прямо по теме этого разговора и подходит, чтобы им поделиться?") for i, v in enumerate(found)}
    got = await quick_decide(f"Разговор в чате:\n{ctx[-2500:]}\n\nИскали на YouTube: {query}", qs)
    if not got:
        return None
    best = max(range(len(found)), key=lambda i: got.get(f"v{i}", 0))
    score = got.get(f"v{best}", 0)
    log.info("YouTube по %r: лучший «%s» (%.2f)", query, found[best]["title"][:60], score)
    return found[best] if score >= 0.7 else None


def no_pings(text: str) -> str:
    """Убирает @упоминания из своего текста: его уговаривали «напиши @ник», чтобы пингануть
    чужого человека его руками (и приучали к правилу «я шлю G — ты пишешь @ник»)."""
    out = re.sub(r"\s{2,}", " ", re.sub(r"(?<![\w/])@\w{3,}", "", text or "")).strip(" ,")
    if out != (text or "").strip():
        log.info("из ответа убрано упоминание: %r", (text or "")[:120])
    return out


def drop_emoji_lines(text: str) -> str:
    """«🤣\nтекст» — типичный почерк нейросети; эмодзи-строку убираем, если есть текст."""
    lines = [l for l in text.splitlines() if l.strip()]
    words = [l for l in lines if not EMOJI_ONLY.match(l.strip())]
    return "\n".join(words if words else lines).strip()


def split_gif(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «GIF: запрос» от текста ответа."""
    m = GIF_LINE.search(answer)
    if not m:
        return answer.strip(), None
    text = GIF_LINE.sub("", answer).strip()
    return text, m.group(1).strip().strip('"«»')[:60] or None


STICKER_LINE = re.compile(r"^\s*STICKER:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)


def emo_key(emoji: str) -> str:
    """Эмодзи без модификаторов (вариант-селектор, тон кожи) — чтобы ❤️ и ❤ совпадали."""
    return re.sub("[\ufe0f\u200d\U0001F3FB-\U0001F3FF]", "", emoji or "")[:2]


def split_sticker(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «STICKER: эмодзи» от текста ответа."""
    m = STICKER_LINE.search(answer)
    if not m:
        return answer.strip(), None
    return STICKER_LINE.sub("", answer).strip(), emo_key(m.group(1)) or None


SOUND_LINE = re.compile(r"^\s*SOUND:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
# Звуки и картинки из инлайн-ботов (@sounds, @pic): в выдаче полно пошлятины и порно-сайтов.
# Такое отсекаем по названию и источнику ещё до отправки.
LEWD_TITLE = re.compile(r"стон|сиськ|сись|дроч|порн|секс|трах|минет|отсос|соса|кончи|конча|оргазм|шлюх|пизд|"
                        r"хуй|хуя|член|жоп|голая|голые|эрот|18\+|nsfw|porn|sex|hentai|rule34|xxx|nude|boob|"
                        r"onlyfans|xvideos|pornhub|xhamster", re.IGNORECASE)


VOICE_LINE = re.compile(r"^\s*VOICE:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
VOICE_PER_HOUR = int(os.getenv("USERBOT_VOICE_PER_HOUR", "6"))  # голосовых по своей инициативе в час на чат


# ---------- звонки: бот набирает человека в Telegram и говорит голосом ----------
# Только тем, кого он слушается (хозяин, владелец): чужим людям бот не звонит. Сам разговор односторонний:
# дозвонился — проговорил фразу — положил трубку.
CALLS_ON = os.getenv("USERBOT_CALLS", "1") == "1"
CALLS_PER_HOUR = int(os.getenv("USERBOT_CALLS_PER_HOUR", "4"))
CALL_RING = int(os.getenv("USERBOT_CALL_RING", "45"))          # сколько секунд ждать, пока возьмут трубку
CALL_LINE = re.compile(r"^\s*CALL:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
CALL_WORDS = re.compile(r"звон|набер[иё]|набрать|разбуд|будильник|\bвызов", re.IGNORECASE)
CALL_NOTE = ("\n\nТы умеешь звонить ему в Telegram. Если он просит позвонить, набрать его или разбудить звонком ПРЯМО "
             "СЕЙЧАС — добавь отдельной строкой `CALL: что сказать голосом` (одна-три короткие фразы, без эмодзи), а в "
             "тексте коротко скажи, что звонишь. Позвонить позже или утром (будильник) — это отложенное сообщение, "
             "текст которого начинается с «CALL: …». Без его просьбы не звони.")
_calls: dict = {"app": None, "times": deque(), "busy": False}


def split_call(answer: str) -> tuple[str, str | None]:
    m = CALL_LINE.search(answer)
    if not m:
        return answer, None
    return CALL_LINE.sub("", answer).strip(), m.group(1).strip().strip('"«»')[:300] or None


async def phone_call(c, user_id: int, text: str, voice: str = "") -> tuple[bool, str]:
    """Звонит человеку и проговаривает text. (получилось, причина отказа)."""
    if not CALLS_ON:
        return False, "звонки выключены"
    now = time.time()
    while _calls["times"] and now - _calls["times"][0] > 3600:
        _calls["times"].popleft()
    if len(_calls["times"]) >= CALLS_PER_HOUR:
        return False, "слишком много звонков за час"
    if _calls["busy"]:
        return False, "уже идёт другой звонок"
    _calls["busy"] = True   # до первого await: иначе два запроса подряд оба проходили проверку
    try:
        made = await tts_ogg(text, voice)
    except BaseException:
        _calls["busy"] = False
        raise
    if not made:
        _calls["busy"] = False
        return False, "голос записать не получилось"
    path, seconds = made
    _calls["times"].append(now)
    while hasattr(c, "_c") and not isinstance(c, TelegramClient):   # PyTgCalls нужен сам клиент, а не обёртки
        c = c._c
    try:
        from pytgcalls import PyTgCalls
        from pytgcalls.types import CallConfig, MediaStream
        if _calls["app"] is None:
            app = PyTgCalls(c)
            await app.start()
            _calls["app"] = app
        app = _calls["app"]
        try:
            await app.play(user_id, MediaStream(path, video_flags=MediaStream.Flags.IGNORE), config=CallConfig(timeout=CALL_RING))
        except Exception as exc:  # noqa: BLE001
            why = str(exc) or type(exc).__name__
            low = why.lower() + type(exc).__name__.lower()
            reason = ("не взял трубку" if "timeout" in low or "timed" in low else
                      "сбросил звонок" if "declin" in low or "discard" in low or "reject" in low else
                      "занято" if "busy" in low else
                      "у него запрещены звонки от меня" if "privacy" in low else f"не соединилось ({why[:80]})")
            return False, reason
        await asyncio.sleep(seconds + 2)   # договорить — и положить трубку
        try:
            await app.leave_call(user_id)
        except Exception:  # noqa: BLE001 — он мог положить трубку сам
            pass
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"звонок не вышел ({str(exc)[:100] or type(exc).__name__})"
    finally:
        _calls["busy"] = False
        try:
            os.unlink(path)
        except OSError:
            pass


# Ответ-«разбор» вместо реплики: так слабая модель иногда пересказывает задание (сообщение, контекст, тон, план).
META_ANSWER = re.compile(r"(?im)^\s*(?:сообщение от\b|контекст\s*:|тон\s*(?:ответа)?\s*:|тон\b.{0,40}\b(?:иронич|ленив|дружел|грубый)"
                         r"|ответ\s*:|черновик\s*:|реплика\s*:|задача\s*:|анализ\s*:|стиль\s*:|цель\s*:|план ответа)")


def split_voice(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «VOICE: что сказать» — модель решила ответить голосовым (её попросили по смыслу)."""
    m = VOICE_LINE.search(answer)
    if not m:
        return answer, None
    return VOICE_LINE.sub("", answer).strip(), m.group(1).strip().strip('"«»')[:400] or None


def split_sound(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «SOUND: запрос» (звук из @sounds) от текста ответа."""
    m = SOUND_LINE.search(answer)
    if not m:
        return answer.strip(), None
    return SOUND_LINE.sub("", answer).strip(), m.group(1).strip().strip('"«»')[:60] or None


async def send_sound(c: TelegramClient, entity, query: str, reply_to):
    """Звук-мем из инлайн-бота @sounds — как это делают люди в чатах. Пошлое — мимо."""
    try:
        results = await c.inline_query("sounds", query)
        words = [w for w in re.findall(r"[^\W\d_]{3,}", query.lower())]
        good = []
        for r in results[:30]:
            label = f"{r.title or ''} {r.description or ''}"
            if lewd_title(label):
                continue
            hit = sum(w[:5] in label.lower() for w in words)  # название про то, что просили, — выше
            good.append((hit, r))
        if not good:
            log.info("звук по %r: подходящего не нашлось", query)
            return None
        best = max(h for h, _r in good)
        pick = random.choice([r for h, r in good if h == best][:5])
        async with c.action(entity, "record-audio"):
            await asyncio.sleep(random.uniform(1.5, 3.5))
        msg = await pick.click(entity, reply_to=reply_to)
        log.info("звук по %r отправлен: %s", query, (pick.title or "")[:60])
        return msg, (pick.title or query)
    except Exception as exc:  # noqa: BLE001
        log.warning("звук по %r не отправился: %s", query, str(exc)[:120])
        return None


IMG_LINE = re.compile(r"^\s*IMG:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def split_img(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «IMG: запрос» (картинка из поиска) от текста ответа."""
    m = IMG_LINE.search(answer)
    if not m:
        return answer.strip(), None
    return IMG_LINE.sub("", answer).strip(), m.group(1).strip().strip('"«»')[:80] or None


# ---------- «нарисовать обещанное»: строка DRAW: в ответе персонажа ----------
# Он шутит «вручу тебе медаль из картона» — и с шансом правда её рисует: кодом в песочнице
# (run_python), картинка уходит в чат следом за репликой. Не вышло — молчит: это шутка, не задача.
# USERBOT_DRAW=1 включает (у каждого экземпляра свой env); USERBOT_DRAW_CHANCE — доля DRAW:, которые
# реально рисуются; USERBOT_DRAW_PER_HOUR — потолок картинок в час на чат; в style_<чат>.json "draw": false.
DRAW_ON = os.getenv("USERBOT_DRAW", "0") == "1"
DRAW_CHANCE = float(os.getenv("USERBOT_DRAW_CHANCE", "0.7"))
DRAW_PER_HOUR = int(os.getenv("USERBOT_DRAW_PER_HOUR", "4"))
DRAW_LINE = re.compile(r"^\s*DRAW:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
DRAW_PICS = (".png", ".jpg", ".jpeg")
DRAW_PROMPT = """Ты рисуешь шуточную картинку для группового чата — то, что участник пообещал «сделать руками»: медаль, грамоту, диплом, открытку, табличку, мем. Вызови run_python и нарисуй её кодом на Pillow (можно matplotlib), сохрани как picture.png.
- Около 1024x1024, сочные цвета, фигуры, градиенты, обводки, тени — это рисунок, а не просто текст на фоне.
- Надписи короткие и крупные. Кириллицу — только шрифтом /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf (обычный — DejaVuSans.ttf), иначе вместо букв будут квадраты.
- Людей называй по имени, как в чате, без @ников.
- Без мата, оскорблений и непристойностей на картинке; ничего о ботах, ИИ и нейросетях.
- Один скрипт, без лишних файлов. Упал код — исправь и запусти ещё раз.
Когда картинка сохранена, ответь одним словом: готово."""


DRAW_FLUX = os.getenv("USERBOT_DRAW_FLUX", "1") == "1"
SELF_LOOK = os.getenv("USERBOT_LOOK", "").strip()   # как выглядит сам бот — чтобы на картинках он был похож на себя
FLUX_PROMPT = ("Ты пишешь описание картинки для нейросети-художника. Тебе дают, что нарисовать (по-русски) и кусок чата "
               "для контекста. Верни ТОЛЬКО описание на английском, одним абзацем до 80 слов: кто или что изображено, "
               "поза и выражение, стиль (anime, cartoon, sticker, photo…), фон, цвета. Людей из чата не изображай "
               "узнаваемо — рисуй персонажа или образ. Без надписей на картинке, без обнажёнки и жестокости.")


def split_draw(answer: str) -> tuple[str, str | None]:
    """Отделяет строку «DRAW: что нарисовать» от текста ответа."""
    m = DRAW_LINE.search(answer)
    if not m:
        return answer, None
    return DRAW_LINE.sub("", answer).strip(), m.group(1).strip().strip('"«»')[:200] or None


async def draw_picture(what: str, ctx: str) -> list:
    """Рисует картинку кодом в песочнице: у модели только run_python. Возвращает созданные файлы."""
    import tools
    # То, что надо именно нарисовать (персонаж, сцена, мем без точного текста), рисует нейросеть FLUX;
    # грамоты, таблички и всё, где важна надпись, — по-прежнему кодом: буквы FLUX пишет плохо.
    if tools.nvidia_keys() and DRAW_FLUX:
        try:
            got = await quick_decide(f"Что нарисовать: {what}", {"text": (
                "Главное на этой картинке — точный текст или надписи: грамота, диплом, сертификат, табличка, медаль "
                "с надписью, открытка с текстом, мем с подписью, список, таблица, график? «Нет» — если это рисунок "
                "персонажа, животного, человека, сцены или предмета, где надписи не главное.")})
            if got and got.get("text", 1) < 0.5:
                en = await nvidia_text(FLUX_PROMPT, f"Что нарисовать: {what}"
                                       + (f"\n\nКак выглядит «Я» (если на картинке нужна она сама): {SELF_LOOK}" if SELF_LOOK else "")
                                       + f"\n\nО чём шла речь в чате:\n{ctx[-1500:]}", force=True)
                prompt = (en[0] if en else what).strip().strip('"')[:1200]
                log.info("рисунок: FLUX по описанию %r", prompt[:150])
                raw = await tools.flux_image(prompt)
                if raw:
                    bad = await gemini_client.decide("Оцени эту картинку.", MEDIA_QUESTIONS, image=(raw, "image/jpeg"))
                    if not bad or max(bad.values()) >= MEDIA_QUICK_BAD:   # проверить не вышло — тоже не шлём
                        log.warning("рисунок: FLUX — картинка не прошла проверку (%s), не отправляю",
                                    {k: round(v, 2) for k, v in (bad or {}).items()} or "нет ответа")
                        return []
                    wd = tools.FILES_DIR / f"run_{time.time_ns()}"
                    wd.mkdir(parents=True, exist_ok=True)
                    (wd / "image.jpg").write_bytes(raw)
                    return [{"path": wd / "image.jpg", "name": "image.jpg", "size": len(raw)}]
                log.info("рисунок: FLUX не ответил — рисую кодом")
        except Exception as exc:  # noqa: BLE001
            log.info("рисунок: FLUX не вышел (%s) — рисую кодом", str(exc)[:100] or type(exc).__name__)
    decl = [d for d in tools.DECLARATIONS if (d.get("name") if isinstance(d, dict) else getattr(d, "name", "")) == "run_python"]
    cfg = types.GenerateContentConfig(
        system_instruction=DRAW_PROMPT, tools=[types.Tool(function_declarations=decl)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    tools.start_request(0)
    contents = [gemini_client.user_part(soften(f"Что нарисовать: {what}\n\nО чём шла речь в чате:\n{ctx}"))]
    models = list(dict.fromkeys(MODELS + WEAK_MODELS))
    response, _model = await _request(models, "ub_assist", contents, cfg=cfg, timeout=120)
    for _step in range(3):
        calls = [call for call in (response.function_calls or []) if call.name == "run_python"]
        if not calls:
            break
        parts = []
        for call in calls:
            try:
                result = await asyncio.wait_for(tools.HANDLERS["run_python"](**dict(call.args or {})), 180)
            except Exception as exc:  # noqa: BLE001
                result = f"Ошибка: {str(exc)[:200] or type(exc).__name__}"
            log.info("рисунок: run_python → %s", str(result)[:100].replace("\n", " "))
            parts.append(types.Part.from_function_response(name=call.name, response={"result": result}))
        if any(str(f["name"]).lower().endswith(DRAW_PICS) for f in (tools._pending_files.get() or [])):
            break  # картинка готова — ещё раз спрашивать модель незачем
        contents += [response.candidates[0].content, types.Content(role="user", parts=parts)]
        response, _model = await _request(models, "ub_assist", contents, cfg=cfg, timeout=120)
    return tools.take_files()


async def send_gif(c: TelegramClient, entity, query: str, reply_to, bot: str = "gif"):
    """Ищет гифку (@gif) или картинку (@pic — поиск Яндекса) встроенным ботом
    и отправляет одну из первых — так же, как это делает человек."""
    try:
        results = await c.inline_query(bot, query)
        if not results:
            log.info("%s по %r не нашлось", bot, query)
            return None
        # Найденное поиском тоже проверяем перед отправкой: @gif по безобидному запросу
        # иногда отдаёт то, что в чат слать не стоит.
        top = list(results[:6])
        random.shuffle(top)
        pick = None
        for cand in top[:4]:
            if lewd_title(f"{cand.title or ''} {cand.description or ''} {getattr(cand.result, 'url', '') or ''}"):
                log.info("%s по %r: вариант с сомнительного источника пропущен", bot, query)
                continue
            doc = getattr(cand, "document", None) or getattr(cand, "photo", None)
            if doc is None:
                continue  # проверить нечего — не шлём
            ok, why = await media_ok(c, doc, None, "pic" if bot == "pic" else "gif")
            if ok:
                pick = cand
                break
            log.info("%s по %r: вариант не прошёл проверку (%s)", bot, query, why)
        if pick is None:
            log.info("%s по %r: подходящего не нашлось", bot, query)
            return None
        async with c.action(entity, "sticker"):
            await asyncio.sleep(random.uniform(1.5, 4))
        msg = await pick.click(entity, reply_to=reply_to)
        log.info("%s по %r отправлено", bot, query)
        return msg
    except Exception as exc:  # noqa: BLE001
        log.warning("гифка по %r не отправилась: %s", query, exc)
        return None


_HISTORY_DONE: dict = {}


def _history_done(chat: str) -> asyncio.Event:
    """Событие «старая история этого чата докачана целиком» — по нему перечитывается то, что собирается по истории."""
    return _HISTORY_DONE.setdefault(chat, asyncio.Event())


async def backfill(c: TelegramClient, entity, path: Path) -> None:
    """Докачивает в базу всю старую историю (до самого первого сообщения), от новых
    к старым; после перезапуска продолжает с места остановки."""
    chat = path.stem
    done = path.with_name(chat + ".old.done")
    if done.exists():
        return
    edge = ubdb.bounds(chat)[0]
    if not edge or edge <= 1:
        done.touch()
        return
    title = getattr(entity, "title", entity)
    log.info("%s: докачка старой истории до #%d…", title, edge)
    count, batch = 0, []
    async for msg in c.iter_messages(entity, max_id=edge, wait_time=1):
        if msg.action:
            continue
        batch.append(_record(msg, await msg.get_sender()))
        count += 1
        if len(batch) >= 1000:
            ubdb.add_many(chat, batch, replace=False)
            batch = []
            if count % 5000 == 0:
                log.info("%s: старая история +%d (сейчас #%d, %s)", title, count, msg.id, msg.date.date())
    ubdb.add_many(chat, batch, replace=False)
    done.touch()
    log.info("%s: старая история скачана целиком (+%d, всего %d)", title, count, ubdb.bounds(chat)[2])
    if count:
        _history_done(chat).set()


# ---------- личные сообщения ----------
# Умолчание то же, что показывает админка: у гостевого аккаунта (свой файл настроек) личка выключена,
# пока её не включили явно. Раньше бот без этой строки отвечал в личке всем, а панель показывала «выключено».
DM_ON = os.getenv("USERBOT_DM", "0" if os.getenv("BOT_ENV_FILE") else "1") == "1"
# USERBOT_DM_USERS=id,id — отвечать в личке только этим людям (личка включается и при USERBOT_DM=0).
DM_USERS = {int(x) for x in os.getenv("USERBOT_DM_USERS", "").split(",") if x.strip().isdigit()}
DM_PER_HOUR = int(os.getenv("USERBOT_DM_PER_HOUR", "30"))   # ответов одному человеку в час
DM_SKIP = {777000}  # служебные уведомления Telegram
# В личку пишут и знакомые из настоящей жизни («занеси масло», «отдам деньги»). Бот за владельца ничего не обещает и
# ни о чём не договаривается: ответ с обещанием переписывается, а если и второй вариант обещает — бот молчит.
DM_NO_PROMISES = os.getenv("USERBOT_DM_NO_PROMISES", "1") == "1"
NO_PROMISES = ("\n\nВАЖНО: ты не можешь ничего обещать и ни о чём договариваться в реальной жизни. Не соглашайся прийти, "
               "занести, принести, отдать, вернуть, заплатить, перевести или взять деньги, позвонить, встретиться, купить, "
               "отправить что-то и не называй сроков («вечером», «завтра», «через час»). Не отказывай и не решай за себя в "
               "таких делах. Если тебя о таком просят или зовут — ответь уклончиво и без конкретики, а лучше просто "
               "поддержи разговор; если ничего, кроме обещания, ответить нельзя — SKIP.")
PROMISE_Q = {"promise": "Это сообщение обещает или соглашается сделать что-то в реальной жизни: прийти, занести, принести, "
                        "отдать, вернуть, заплатить, перевести деньги, позвонить, встретиться, купить, отправить, сделать к "
                        "какому-то сроку или в какое-то время?"}


# Голосовые и гифки в личке (по умолчанию выключены): модель сама решает строкой VOICE: / GIF:, с потолком в час на человека.
DM_VOICE = os.getenv("USERBOT_DM_VOICE", "0") == "1"
DM_GIF = os.getenv("USERBOT_DM_GIF", "0") == "1"
DM_MEDIA_PER_HOUR = int(os.getenv("USERBOT_DM_MEDIA_PER_HOUR", "6"))


def dm_media_hint() -> str:
    bits = []
    if DM_VOICE:
        bits.append("ответить голосовым — отдельной строкой «VOICE: что сказать» (обычной разговорной речью, без смайлов; "
                    "тогда текстом это же не повторяй): когда тебя просят голосом или прислали голосовое, или когда живой "
                    "человек ответил бы голосом")
    if DM_GIF:
        bits.append("добавить гифку — отдельной строкой «GIF: короткий запрос для поиска», когда реакция просится гифкой")
    if not bits:
        return ""
    return ("\n\nВ личке ты можешь " + "; можешь ".join(bits) + ". Не в каждом сообщении — изредка и к месту. Это ты "
            "делаешь прямо сейчас, в этом же ответе; обещать прислать голосовое или гифку «потом» нельзя.")


async def promises(text: str) -> bool:
    got = await quick_decide(text, PROMISE_Q)
    if not got:   # проверить не вышло — считаем обещанием: запрет важнее одного ответа
        return True
    return got.get("promise", 0) >= 0.6


async def dm_recall(chat: str, feed, me_id: int, said: str) -> str:
    """Старые куски личной переписки на ту же тему — то, чего уже нет в последних 30 сообщениях.
    Ищем по смыслу (векторы) и по словам; каждую находку даём с соседними репликами."""
    if len(re.findall(r"[^\W\d_]", said or "")) < 8 or not feed:
        return ""
    oldest = min(r["id"] for r in feed)
    try:
        close = await asyncio.wait_for(ubvec.search(said, chat, k=20, max_id=oldest, floor=0.72), 15)
    except Exception as exc:  # noqa: BLE001
        close = []
        log.debug("личка: поиск по смыслу не удался: %s", exc)
    words = [w for w in re.findall(r"[^\W\d_]{4,}", said.lower())][:8]
    try:
        found = ubdb.search(" ".join(words), chat=chat, limit=20, any_word=True, max_id=oldest) if len(set(words)) >= 2 else []
    except Exception:  # noqa: BLE001
        found = []
    seen, picks = set(), []
    for r in close + found:
        if r["id"] in seen or len((r.get("text") or "").split()) < 3:
            continue
        if any(abs(r["id"] - x["id"]) < 6 for x in picks):
            continue   # соседние реплики одного разговора — хватит одной: её окружение и так покажем
        seen.add(r["id"])
        picks.append(r)
        if len(picks) >= 3:
            break
    if not picks:
        return ""
    blocks = []
    for r in sorted(picks, key=lambda x: x["id"]):
        try:
            near = ubdb.around(chat, r["id"], 2, 2)
        except Exception:  # noqa: BLE001
            near = [r]
        lines = [f"  {'ты' if x['sender_id'] == me_id else 'он'}: {(x.get('text') or x.get('media') or '')[:200]}"
                 for x in near if (x.get("text") or x.get("media"))]
        blocks.append(f"{r['date'][:10]}:\n" + "\n".join(lines))
    log.info("личка %s: вспомнил старых разговоров %d (по смыслу %d, по словам %d)", chat, len(picks),
             sum(1 for r in picks if r.get("how") == "по смыслу"), sum(1 for r in picks if r.get("how") != "по смыслу"))
    return ("\n\nИз вашей старой переписки на похожую тему (ты это помнишь; опирайся, только если к месту, и не "
            "пересказывай):\n" + soften("\n".join(blocks)))


async def serve_private(c: TelegramClient, me) -> None:
    """Отвечает в личке: так же, как в группах, но по своей переписке с этим человеком."""
    pending: dict[int, asyncio.Task] = {}
    sent_log: dict[int, deque] = {}
    dm_media: dict[int, deque] = {}   # когда в личку уходили голосовые и гифки — для потолка в час

    async def reply(peer_id: int, entity) -> None:
        chat = f"dm_{peer_id}"
        # Подождать: в личке часто пишут несколькими сообщениями подряд.
        await asyncio.sleep(random.uniform(4, 9))
        if wipe.busy():
            return  # идёт очистка аккаунта — в личке тоже молчим
        msgs = list(reversed(await c.get_messages(entity, limit=30)))
        if not msgs or msgs[-1].out:
            return  # последним уже ответили (например, владелец с телефона)
        recs = []
        for m in msgs:
            if m.action:
                continue
            r = _record(m, me if m.out else entity)
            if (m.voice or m.video_note) and not m.out:
                try:
                    said = await asyncio.wait_for(hear(m), 60)
                    if said:
                        r["media"] = f"[{'кружок' if m.video_note else 'голосовое'}: «{said}»]"
                except Exception:  # noqa: BLE001
                    pass
            elif (m.photo or m.sticker or m.gif or m.video) and not m.out:
                try:
                    desc = await asyncio.wait_for(see(m), 30)
                    if desc:
                        r["media"] = f"[{r['media'].strip('[]') or 'картинка'}: {desc}]"
                except Exception:  # noqa: BLE001
                    pass
            recs.append(r)
        ubdb.add_many(chat, recs)
        feed = deque(recs, maxlen=30)
        last = recs[-1]
        q = sent_log.setdefault(peer_id, deque())
        now = time.time()
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= DM_PER_HOUR:
            log.info("личка %s: лимит %d ответов в час — молчу", last["name"], DM_PER_HOUR)
            return
        try:
            await c.send_read_acknowledge(entity, msgs[-1])
        except Exception:  # noqa: BLE001
            pass
        reason = (f"это ЛИЧНАЯ переписка с {last['name']}, а не группа: лента выше — ваш диалог один на один. "
                  "Ответь на его последние сообщения, как ответил бы в личке живой человек: по существу, "
                  "коротко, своими словами. Деньги, переводы, ссылки, «помоги заработать», просьбы что-то "
                  "скачать или перейти — это скорее всего развод: вежливо отказывайся. Если ответить нечего — SKIP")
        if DM_NO_PROMISES:
            reason += NO_PROMISES
        reason += dm_media_hint()
        reason += shared_hint(last["sender_id"], chat, me.id)
        said_dm = last.get("text") or heard_text(last.get("media", ""))
        reason += droppable(await dm_recall(chat, feed, me.id, said_dm), 2)            # эта же переписка, давнее
        reason += droppable(await person_recall(last["sender_id"], said_dm, chat, me.id), 2)   # с ним же в группах
        reason += dm_length_hint(last.get("text") or "")
        role = role_for(last["sender_id"], "")
        if role:
            reason += ("\n\nОСОБАЯ РОЛЬ для этого собеседника, она важнее общих правил тона "
                       "(запрет раскрывать бота и запрет на оскорбления остаются):\n" + role + ROLE_LIMITS)
        async with c.action(entity, "typing"):
            answer = await ask(feed, me.id, reason, "", "", "", people_hint(feed, me.id, chat))
            answer, _m = split_mood(answer)
            answer, react = split_react(answer)
            answer, vtext = split_voice(answer)
            answer, gif = split_gif(answer)
            media_q = dm_media.setdefault(peer_id, deque())
            while media_q and time.time() - media_q[0] > 3600:
                media_q.popleft()
            if len(media_q) >= DM_MEDIA_PER_HOUR:   # сверх потолка в час: голосовое — текстом, гифку не шлём
                if vtext:
                    answer = (answer + "\n" + vtext).strip()
                vtext = gif = None
            if vtext and not DM_VOICE:
                answer, vtext = (answer + "\n" + vtext).strip(), None
            if gif and not DM_GIF:
                gif = None
            answer = no_pings(drop_emoji_lines(SERVICE_LINE.sub("", answer)))
            if vtext:
                vtext = no_pings(SERVICE_LINE.sub("", vtext)).strip() or None
            if (not answer or answer.upper().startswith("SKIP")) and not vtext and not gif:
                log.info("личка %s: решил не отвечать", last["name"])
                return
            spoken_all = " ".join(x for x in (answer, vtext) if x)
            if DM_NO_PROMISES and spoken_all and await promises(spoken_all):
                vtext = gif = None   # переписанный ответ — обычным текстом
                log.info("личка %s: черновик обещает что-то в жизни — переписываю: %r", last["name"], answer[:120])
                answer = await ask(feed, me.id, reason, "", f"Твой черновик «{answer}» обещает что-то сделать в реальной "
                                   "жизни — так нельзя. Ответь без обещаний, сроков и договорённостей, или SKIP.", "",
                                   people_hint(feed, me.id, chat))
                answer, _m = split_mood(answer)
                answer, react = split_react(answer)
                answer = no_pings(drop_emoji_lines(SERVICE_LINE.sub("", answer)))
                if not answer or answer.upper().startswith("SKIP") or await promises(answer):
                    log.info("личка %s: без обещаний ответить нечего — молчу (%r)", last["name"], (answer or "")[:120])
                    return
            for part in (answer, vtext):
                if part and not part.upper().startswith("SKIP"):
                    ok, ai_like, why = await guard(feed, me.id, part)
                    if not ok:
                        log.warning("личка %s: ответ заблокирован (%s): %r", last["name"], why, part[:150])
                        return
            if answer and answer.upper().startswith("SKIP"):
                answer = ""
            text = sloppy(answer, 0.05) if answer else ""
            await asyncio.sleep(min(1 + len(text) / random.uniform(5, 9), 14))
            fresh = await c.get_messages(entity, limit=1)
            if fresh and fresh[0].id != msgs[-1].id:
                log.info("личка %s: он дописал, пока я печатал — отвечу на новое", last["name"])
                return
        sent = []
        if vtext:
            made = None
            async with c.action(entity, "record-audio"):
                made = await tts_ogg(vtext[:400], TTS_VOICE_FEM if role else "")
                if made:
                    path_ogg, seconds = made
                    try:
                        await asyncio.sleep(min(seconds, 12))
                        sent.append(await c.send_file(entity, path_ogg, voice_note=True,
                                                      attributes=[DocumentAttributeAudio(duration=seconds, voice=True)]))
                        media_q.append(time.time())
                        log.info("личка %s: голосовое %r", last["name"], vtext[:150])
                    finally:
                        Path(path_ogg).unlink(missing_ok=True)
            if not made:   # озвучка не вышла — то же самое текстом
                text = (text + "\n" + vtext).strip()
        if text:
            sent.append(await c.send_message(entity, text[:4000], parse_mode=None))
        if gif:
            g_msg = await send_gif(c, entity, gif, None)
            if g_msg:
                sent.append(g_msg)
                media_q.append(time.time())
                log.info("личка %s: гифка по %r", last["name"], gif)
        if not sent:
            return
        q.append(time.time())
        for out in sent:
            ubdb.add(chat, _record(out, me))
        log.info("личка %s: %r", last["name"], (text or vtext or gif or "")[:150])

    @c.on(events.NewMessage(outgoing=True, func=lambda e: e.is_private))
    async def on_private_out(event) -> None:
        # Своё сообщение в личку (с телефона владельца или из админки) — в базу: так человек появляется среди
        # тех, с кем есть личная переписка, даже если он сам ещё ничего не писал.
        try:
            peer = event.chat_id
            if peer and peer > 0 and peer != me.id and not event.message.action:
                ubdb.add(f"dm_{peer}", _record(event.message, me))
        except Exception:  # noqa: BLE001
            pass

    @c.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def on_private(event) -> None:
        sender = await event.get_sender()
        uid = event.sender_id
        if not uid or uid in DM_SKIP or getattr(sender, "bot", False) or uid == me.id or uid in ignored_ids():
            return
        if DIPLOMACY and uid not in OWNER_IDS and event.message.message:
            # Личка тоже считается: всё, что ей пишут в личку, обращено к ней.
            rec = {"sender_id": uid, "name": _name(sender), "text": event.message.message}
            parent = None
            if event.message.reply_to_msg_id:
                try:
                    pm = await event.message.get_reply_message()
                    if pm and pm.out:
                        parent = {"sender_id": me.id, "text": pm.message or ""}
                except Exception:  # noqa: BLE001
                    pass
            spawn(dip_judge(rec, parent, True, me.id, "Личка"))
        if not DM_ON and uid not in DM_USERS:
            return  # личка для всех выключена — отвечаем только выбранным людям
        old = pending.pop(uid, None)
        if old:
            old.cancel()  # пришло ещё сообщение — отвечаем на всю серию разом

        async def run_one() -> None:
            try:
                await reply(uid, sender)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("личка %s: ответ не удался", uid)
            finally:
                if pending.get(uid) is task:
                    pending.pop(uid, None)
        task = spawn(run_one())
        pending[uid] = task

    log.info("личные сообщения: отвечаю (до %d ответов в час одному человеку)", DM_PER_HOUR)


# ---------- «написать человеку» по просьбе из админки ----------
MODPROBE: dict = {}   # ключ чата → проверка одного сообщения модерацией (без наказания)
SAY: dict = {}   # ключ чата → функция (id человека, посыл, дословно, от хозяина) → итог; заполняет serve_group
COLD_DM_PER_DAY = int(os.getenv("USERBOT_COLD_DM_PER_DAY", "3"))   # первых сообщений незнакомым в личку за сутки
_COLD_FILE = DATA / "cold_dm.json"


def _wrote_me(uid: int) -> bool:
    """Человек сам когда-нибудь писал боту в личку (тогда сообщение от бота — не «холодное»)."""
    try:
        return bool(ubdb.db().execute("SELECT 1 FROM messages WHERE chat = ? AND sender_id = ? LIMIT 1",
                                      (f"dm_{uid}", uid)).fetchone())
    except Exception:  # noqa: BLE001
        return False


def _cold_dm_today() -> list:
    try:
        data = json.loads(_COLD_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    return data.get(time.strftime("%Y-%m-%d"), [])


def _cold_dm_note(uid: int) -> None:
    day = time.strftime("%Y-%m-%d")
    _COLD_FILE.write_text(json.dumps({day: sorted(set(_cold_dm_today()) | {uid})}))


def tg_send_error(exc: Exception) -> str:
    t = str(exc)
    if "limited" in t.lower() or "PEER_FLOOD" in t or "spam" in t.lower():
        return ("Telegram ограничил этот аккаунт: на него жаловались как на спам, и сейчас он может писать в личку только "
                "тем, кто у него в контактах или написал ему сам. Ограничение снимает @SpamBot (обычно через несколько "
                "дней); пока — лучше не писать первым незнакомым.")
    if "privacy" in t.lower() or "USER_PRIVACY" in t:
        return "У этого человека запрещено писать ему тем, кто не в контактах."
    return "Не получилось: " + (t.splitlines() or [type(exc).__name__])[0][:120]


async def compose_dm(name: str, gist: str, from_owner: bool) -> str:
    """Сообщение в личку в образе. По умолчанию — как будто она написала сама, без упоминаний, что её попросили."""
    role = PERSONA_FILE.read_text(encoding="utf-8").strip() if PERSONA_FILE.exists() else ""
    who = re.sub(r"\s*\(@\w+\)$", "", owner_name()) or "хозяин"
    task = (f"Ты пишешь в личку человеку по имени {name}. Что сказать: «{gist}». "
            + (f"Это просьба твоего хозяина ({who}) — можно сказать, что передаёшь от него."
               if from_owner else
               "Пишешь сама, по своей инициативе: НЕ говори и не намекай, что тебя кто-то попросил, велел или "
               "что ты передаёшь чьи-то слова; хозяина не упоминай, если этого нет в том, что сказать."))
    cfg = types.GenerateContentConfig(
        system_instruction=(role + "\n\nНапиши ОДНО сообщение в личку (до 40 слов), в своей манере, обычным текстом, "
                            "без кавычек, пояснений и без @ников. Смысл передай точно, своего не выдумывай. "
                            "Не говори, что ты бот или программа."), temperature=0.9)
    try:
        response, _ = await _request(CHAT_MODELS, "ub_chat", [gemini_client.user_part(task)], cfg=cfg, timeout=20)
        line = no_pings(SERVICE_LINE.sub("", (response.text or "")).strip().strip('"«»'))
        return line[:600] or gist
    except Exception:  # noqa: BLE001
        return gist


async def say_cmd(arg: str) -> dict:
    """Служебная команда админки: {"chat": ключ чата или "dm", "to": id, "text": посыл, "literal": bool}."""
    try:
        a = json.loads(arg)
        raw_to = str(a.get("to") or "").strip()
        # В личку можно и по @нику — человеку, с которым ещё не переписывались (по одному ID Telegram его не найдёт).
        to = raw_to if raw_to.startswith("@") else int(raw_to)
        text, literal = str(a.get("text") or "").strip()[:1500], bool(a.get("literal"))
        from_owner = bool(a.get("from_owner"))
    except (ValueError, TypeError):
        return {"ok": False, "error": "неверный запрос"}
    if not text:
        return {"ok": False, "error": "Напишите, что передать"}
    chat = str(a.get("chat") or "")
    if chat == "dm":
        c = _BORROWED.get()
        try:
            ent = await c.get_entity(to)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "Не нашёл человека: " + str(exc)[:80]}
        uid = getattr(ent, "id", 0)
        cold = not _wrote_me(uid)
        if cold:
            # Первое сообщение незнакомому — то, за что Telegram и режет аккаунты (жалоба «спам» → нельзя писать
            # тем, кто не в контактах). Таких — немного в сутки.
            used = _cold_dm_today()
            if len(used) >= COLD_DM_PER_DAY and uid not in used:
                return {"ok": False, "error": f"Сегодня уже {len(used)} первых сообщений незнакомым — больше не надо: "
                                              "на такие чаще всего жалуются как на спам, и Telegram ограничивает аккаунт."}
        if not literal:
            text = await compose_dm(re.sub(r"\s*\(@\w+\)$", "", _name(ent)), text, from_owner)
        try:
            m = await c.send_message(ent, text[:4000], parse_mode=None)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": tg_send_error(exc)}
        if cold:
            _cold_dm_note(uid)
        log.info("по просьбе из админки написала в личку %s: %r", _name(ent), text[:80])
        return {"ok": True, "sent": text, "id": m.id}
    fn = SAY.get(chat)
    if isinstance(to, str):
        return {"ok": False, "error": "По @нику можно написать только в личку"}
    if not fn:
        return {"ok": False, "error": "Бот сейчас не сидит в этом чате"}
    try:
        return await fn(to, text, literal, from_owner)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": tg_send_error(exc)}


# ---------- фото профиля: «иногда всем» ----------
# USERBOT_PHOTO_BLINK=1: обычно фото профиля видят только контакты, а раз в USERBOT_PHOTO_EVERY минут — все,
# на USERBOT_PHOTO_OPEN минут. Исключения («всегда показывать / никогда не показывать») сохраняются.
PHOTO_BLINK = os.getenv("USERBOT_PHOTO_BLINK", "0") == "1"
PHOTO_OPEN = max(1, int(float(os.getenv("USERBOT_PHOTO_OPEN", "1800") or 1800)) // 60)      # минут открыто
PHOTO_EVERY = max(2, int(float(os.getenv("USERBOT_PHOTO_EVERY", "21600") or 21600)) // 60)  # минут между открытиями


async def photo_blink_loop(c, once: bool = False) -> None:
    """once — переключатель выключили: вернуть «только контакты» один раз и больше не трогать."""
    from telethon.tl.functions.account import GetPrivacyRequest, SetPrivacyRequest
    from telethon.tl import types as tt
    store = DATA / "photo_privacy.json"
    key = tt.InputPrivacyKeyProfilePhoto()

    async def exceptions() -> dict:
        """Исключения из правил: кому показывать всегда / никогда (люди и чаты). Пока фото открыто всем, Telegram
        «всегда показывать» не хранит — поэтому список запоминаем, пока видим его в режиме «контакты»."""
        saved = _json_file_safe(store)
        res = await c(GetPrivacyRequest(key=key))
        rules = res.rules
        cur = {"allow_users": [], "deny_users": [], "allow_chats": [], "deny_chats": []}
        for r in rules:
            if isinstance(r, tt.PrivacyValueAllowUsers):
                cur["allow_users"] += list(r.users)
            elif isinstance(r, tt.PrivacyValueDisallowUsers):
                cur["deny_users"] += list(r.users)
            elif isinstance(r, tt.PrivacyValueAllowChatParticipants):
                cur["allow_chats"] += list(r.chats)
            elif isinstance(r, tt.PrivacyValueDisallowChatParticipants):
                cur["deny_chats"] += list(r.chats)
        everyone = any(isinstance(r, tt.PrivacyValueAllowAll) for r in rules)
        if not everyone or not saved:
            store.write_text(json.dumps(cur))
            return cur
        saved["deny_users"], saved["deny_chats"] = cur["deny_users"], cur["deny_chats"]
        return saved

    async def users(ids):
        out = []
        for i in ids:
            try:
                out.append(await c.get_input_entity(i))
            except Exception:  # noqa: BLE001
                pass
        return out

    async def set_state(open_all: bool) -> None:
        ex = await exceptions()
        deny = ([tt.InputPrivacyValueDisallowUsers(users=await users(ex["deny_users"]))] if ex["deny_users"] else []) + \
               ([tt.InputPrivacyValueDisallowChatParticipants(chats=ex["deny_chats"])] if ex["deny_chats"] else [])
        if open_all:
            rules = [tt.InputPrivacyValueAllowAll()] + deny
        else:
            allow = ([tt.InputPrivacyValueAllowUsers(users=await users(ex["allow_users"]))] if ex["allow_users"] else []) + \
                    ([tt.InputPrivacyValueAllowChatParticipants(chats=ex["allow_chats"])] if ex["allow_chats"] else [])
            rules = [tt.InputPrivacyValueAllowContacts()] + allow + deny + [tt.InputPrivacyValueDisallowAll()]
        await c(SetPrivacyRequest(key=key, rules=rules))
        log.info("фото профиля: теперь видят %s", "все" if open_all else "только контакты")

    await asyncio.sleep(20)
    if once:
        try:
            await set_state(False)
            store.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("фото профиля: вернуть «только контакты» не вышло: %s", str(exc)[:120])
        return
    while True:
        try:
            await set_state(False)
            await asyncio.sleep(max(60, (PHOTO_EVERY - PHOTO_OPEN) * 60))
            await set_state(True)
            await asyncio.sleep(PHOTO_OPEN * 60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("фото профиля: настройку видимости не поменял: %s", str(exc)[:120] or type(exc).__name__)
            await asyncio.sleep(600)


def _json_file_safe(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _ctl_answer(req: Path, text: str) -> None:
    """Кладёт ответ на служебный запрос админки рядом с ним и убирает сам запрос.

    Никогда не бросает: раньше одна ошибка записи (диск полон, нет прав) роняла
    весь ctl_loop, и админка до перезапуска бота считала его глухим. Запрос
    удаляем и при сбое записи — иначе он разбирался бы заново каждую секунду.
    """
    res = req.with_name(req.name.replace(".req.json", ".res.json"))
    tmp = res.with_suffix(".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(res)
    except OSError as exc:
        log.warning("служебный запрос %s: ответ не записан: %s", req.name, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        req.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("служебный запрос %s: не удалить файл запроса: %s", req.name, exc)


async def run() -> None:
    c = client()
    await c.start(phone=PHONE)  # сессия уже есть — код не спросит
    me = await c.get_me()
    set_me(me)
    log.info("аккаунт: %s, @%s, id %s", ME["name"], ME["username"] or "-", ME["id"])
    if not OWNER_IDS:
        # Без OWNER_IDS у юзербота нет владельца: верность, «слушайся», помощник и т. п. не работают.
        log.error("OWNER_IDS не задан в .env — функции владельца выключены. Добавьте OWNER_IDS=<ваш id> в .env.")

    # Сменил имя или ник с телефона — Telegram присылает об этом событие всем своим
    # сеансам: обновляемся сразу. Опрос раз в 5 минут — подстраховка, если событие не дошло.
    @c.on(events.Raw(types=(UpdateUserName, UpdateUser)))
    async def on_self_update(update) -> None:
        if getattr(update, "user_id", None) == me.id:
            await sync_me(c, me)

    async def refresh_me() -> None:
        while True:
            await asyncio.sleep(300)
            if not await sync_me(c, me):
                set_me(me)  # имя то же, но старые имена со временем перестают считаться обращением
    spawn(refresh_me())

    # Очистка аккаунта (wipe.py): подтверждение и «СТОП» владелец пишет в «Избранное» — туда пишет только он сам.
    # Рабочие чаты из настройки она не покидает; начинается (или продолжается) только после запуска чатов.
    wipe.setup(DATA, [g.strip() for g in GROUP.split(",") if g.strip()])

    async def stop_bot() -> None:
        await c.disconnect()   # run_until_disconnected вернётся, процесс выйдет с кодом 0 — systemd не перезапустит

    @c.on(events.NewMessage(chats=[me.id], outgoing=True))
    async def on_saved(event) -> None:
        try:
            await wipe.on_saved(c, event.message, stop_bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("очистка: сообщение в «Избранном» не разобрал: %s", str(exc)[:150] or type(exc).__name__)

    async def ctl_loop() -> None:
        """Служебные запросы админки: DATA/ctl/<id>.req.json → <id>.res.json. Файл alive — признак, что бот их слушает."""
        import contextlib
        import io
        box = DATA / "ctl"
        box.mkdir(exist_ok=True)
        for old in box.glob("*.json"):
            old.unlink(missing_ok=True)
        async def modprobe_cmd(a: str) -> None:
            d = json.loads(a)
            fn = MODPROBE.get(str(d.get("chat")))
            print(json.dumps(await fn(int(d["id"])) if fn else {"ok": False, "error": "нет такого чата"}, ensure_ascii=False))
        async def wipe_start_cmd(a: str) -> None:
            print(json.dumps(await wipe.request(c, ME, a), ensure_ascii=False))

        async def wipe_cancel_cmd(a: str) -> None:
            print(json.dumps(wipe.cancel(), ensure_ascii=False))
        handlers = {"modprobe": modprobe_cmd, "resolve": lambda a: resolve_user(a), "profile": lambda a: profile(a or None),
                    "dialogs": lambda a: dialogs(), "join": lambda a: join_chat(a),
                    "wipe_start": wipe_start_cmd, "wipe_cancel": wipe_cancel_cmd}
        saying: set = set()

        async def say_job(req, arg: str) -> None:
            token = _BORROWED.set(_Borrowed(c))
            try:
                is_note = json.loads(req.read_text(encoding="utf-8")).get("cmd") == "note_now"
                if is_note:
                    a = json.loads(arg)
                    fn = NOTE_NOW.get(str(a.get("chat")))
                    out = await asyncio.wait_for(fn(int(a.get("id"))), 150) if fn else {"ok": False,
                                                                                       "error": "Бот сейчас не сидит в этом чате"}
                else:
                    out = await asyncio.wait_for(say_cmd(arg), 150)
            except Exception as exc:  # noqa: BLE001
                log.warning("написать по просьбе из админки не вышло: %s", str(exc)[:150] or type(exc).__name__)
                out = {"ok": False, "error": "Не получилось: " + (str(exc)[:100] or type(exc).__name__)}
            finally:
                _BORROWED.reset(token)
            try:
                text = json.dumps(out, ensure_ascii=False)
            except (TypeError, ValueError) as exc:   # ответ не сериализуется — всё равно отвечаем, иначе запрос повиснет
                text = json.dumps({"ok": False, "error": type(exc).__name__}, ensure_ascii=False)
            _ctl_answer(req, text)
            saying.discard(req)

        while True:
            try:
                (box / "alive").touch()
            except OSError as exc:
                log.warning("служебные запросы: не обновить метку alive: %s", exc)
            try:
                reqs = sorted(box.glob("*.req.json"))
            except OSError as exc:
                log.warning("служебные запросы: папку не прочитать: %s", exc)
                reqs = []
            for req in reqs:
                out = ""
                try:
                    data = json.loads(req.read_text(encoding="utf-8"))
                    if data.get("cmd") in ("say", "note_now") and req not in saying:
                        # «Написать человеку» идёт до минуты (модель, «печатает…»): отдельной задачей, чтобы не
                        # задерживать остальные запросы и метку alive (иначе админка сочла бы бота глухим).
                        saying.add(req)
                        spawn(say_job(req, str(data.get("arg") or "")))
                        continue
                    if req in saying:
                        continue
                    handler = handlers.get(data.get("cmd"))
                    if handler:
                        token = _BORROWED.set(_Borrowed(c))
                        buf = io.StringIO()
                        try:
                            with contextlib.redirect_stdout(buf):
                                await asyncio.wait_for(handler(str(data.get("arg") or "")), 120)
                        finally:
                            _BORROWED.reset(token)
                        out = buf.getvalue()
                        log.info("служебный запрос админки: %s", data.get("cmd"))
                except Exception as exc:  # noqa: BLE001
                    log.warning("служебный запрос не выполнен: %s", str(exc)[:150] or type(exc).__name__)
                    out = json.dumps({"ok": False, "error": type(exc).__name__, "errors": [type(exc).__name__]})
                _ctl_answer(req, out)
            await asyncio.sleep(1)
    spawn(ctl_loop())
    if PHOTO_BLINK:
        spawn(photo_blink_loop(c))
    elif (DATA / "photo_privacy.json").exists():
        spawn(photo_blink_loop(c, once=True))

    groups = [g.strip() for g in GROUP.split(",") if g.strip()]
    served: list[str] = []  # имена чатов в базе — для фонового пополнения векторов
    status_file = DATA / "groups_status.json"   # для админки: в каких чатах бот сейчас сидит, а куда не пускают
    status: dict = {}

    def set_status(group: str, ok: bool, why: str = "") -> None:
        status[group] = {"ok": ok, "why": why[:200], "ts": int(time.time())}
        try:
            status_file.write_text(json.dumps(status, ensure_ascii=False))
        except OSError:
            pass

    failed: list[str] = []
    for group in groups:
        try:
            entity, path = await serve_group(c, me, group)
            CHAT_TOPICS.set(None)
            wipe.add_served(group, _tl_peer_id(entity))
        except Exception as exc:  # noqa: BLE001 — одна группа не должна валить остальные
            log.exception("группа %s: не запустилась: %s", group, exc)
            set_status(group, False, str(exc))
            failed.append(group)
            continue
        set_status(group, True)
        served.append(path.stem)
        if BACKFILL:
            spawn(backfill(c, entity, path))

    async def retry_failed() -> None:
        """Чат, куда не пустили (бан, выгнали), проверяем раз в 5 минут: после разбана или возвращения в чат
        бот подключается сам, без перезапуска."""
        while failed:
            await asyncio.sleep(300)
            for group in list(failed):
                try:
                    entity, path = await serve_group(c, me, group)
                except Exception as exc:  # noqa: BLE001
                    set_status(group, False, str(exc))
                    continue
                finally:
                    CHAT_TOPICS.set(None)
                failed.remove(group)
                wipe.add_served(group, _tl_peer_id(entity))
                set_status(group, True)
                if path.stem not in served:   # иначе чат до перезапуска остаётся без векторов и догрузки истории
                    served.append(path.stem)
                if BACKFILL:
                    spawn(backfill(c, entity, path))
                log.info("группа %s: снова доступна — подключился", group)
    if failed:
        spawn(retry_failed())
    for group in failed:   # не запустившийся рабочий чат по ссылке-приглашению: узнаём его id, чтобы из него не выйти
        invite = _invite_hash(group)
        if invite:
            try:
                got = await c(CheckChatInviteRequest(invite))
                if getattr(got, "chat", None) is not None:
                    wipe.add_served(group, _tl_peer_id(got.chat))
            except Exception as exc:  # noqa: BLE001
                log.info("очистка: ссылку %s не проверить: %s", group[:40], str(exc)[:100] or type(exc).__name__)
    wipe.resume(c, stop_bot)   # прерванная перезапуском очистка — дальше; рабочие чаты уже известны, из них не выйдет

    books = []
    for stem in served:
        f = DATA / f"style_{stem}.json"
        try:
            b = json.loads(f.read_text()).get("lore") if f.exists() else None
        except ValueError:
            b = None
        if b and b not in books:
            books.append(b)

    if DM_ON or DM_USERS:
        await serve_private(c, me)

    async def vector_worker() -> None:
        """Пополняет векторы для поиска по смыслу: сначала новые сообщения всех чатов, потом
        старые — понемногу, от свежих к давним. Темп выбран под квоту эмбеддингов."""
        await asyncio.sleep(60)
        turn = 0
        while True:
            try:
                done = 0
                dms = vec_dm_chats()                     # в личке нужны все сообщения — без отбора «только его разговоры»
                for chat in dms + list(served):          # новое — сразу, во всех чатах
                    r = await ubvec.step(chat, backfill=False, me_id=0 if chat in dms else me.id)
                    if r < 0:
                        await asyncio.sleep(300)             # квота — подождём, а не каждые VEC_INTERVAL секунд
                        break
                    done += r
                else:
                    if not done:                         # нового нет — справочники книг
                        for b in books:
                            r = await ublore.step(b)
                            if r:
                                done = max(r, 0)
                                if r < 0:
                                    await asyncio.sleep(300)  # дневной запас исчерпан — подождём
                                break
                    old = dms + list(served)
                    if not done and old:                 # и старые разговоры
                        chat = old[turn % len(old)]
                        r = await ubvec.step(chat, me_id=0 if chat in dms else me.id)
                        turn += 1
                        done = max(r, 0)
                        if r < 0:
                            await asyncio.sleep(300)      # квота — подождём, пока отпустит
            except Exception as exc:  # noqa: BLE001
                log.warning("векторы: порция не удалась: %s", str(exc)[:150] or type(exc).__name__)
                await asyncio.sleep(120)
            await asyncio.sleep(VEC_INTERVAL)
    if VEC_INTERVAL > 0:
        spawn(vector_worker())
    await c.run_until_disconnected()


async def serve_group(c: TelegramClient, me, group: str):
    entity = await join(c, group)
    title = getattr(entity, "title", entity)
    log.info("в группе %s как %s", title, _name(me))
    topics = None   # не None — чат-форум: {id темы: {"title", "closed"}}
    # Группы запускаются по очереди в одной задаче: без явного сброса отметка «это форум» переходила на следующие чаты.
    CHAT_TOPICS.set(None)
    TOPIC.set(None)
    if getattr(entity, "forum", False):
        try:
            topics = await load_topics(c, entity)
        except Exception as exc:  # noqa: BLE001
            topics = {GENERAL_TOPIC: {"title": "General", "closed": False}}
            log.warning("%s: список тем не получил (%s) — названия тем появятся позже", title, str(exc)[:100])
        CHAT_TOPICS.set(topics)
        c = TopicClient(c)
        log.info("%s: чат с темами (%d): %s", title, len(topics),
                 ", ".join(("🔒" if v["closed"] else "") + v["title"] for v in topics.values())[:300])

        async def topics_loop() -> None:
            while True:
                await asyncio.sleep(1800)
                try:
                    await load_topics(c, entity, topics)
                except Exception as exc:  # noqa: BLE001
                    log.info("%s: темы не обновились: %s", title, str(exc)[:80])
        spawn(topics_loop())
    own_ids: set = set()        # что отправил сам бот (всё остальное исходящее — владелец руками)
    owner_answered: set = set()  # на какие сообщения владелец ответил сам
    owner_last = [0.0]          # когда владелец последний раз писал в чат руками
    c = SentTracker(c, own_ids)
    path = await download_history(c, entity)
    if topics is not None:
        # Сообщения, записанные до того, как бот стал различать темы: у них нет раздела, а «ответом» записан
        # корень темы. Проставляем по свежей истории (только тему и настоящий ответ, остальное не трогаем).
        try:
            done_flag = DATA / f"topics_done_{path.stem}"   # один раз на чат, а не при каждом запуске
            gaps = 0 if done_flag.exists() else ubdb.topic_gaps(path.stem)
            if gaps:
                rows = []
                async for m in c.iter_messages(entity, limit=min(gaps + 200, 5000)):
                    if not m.action:
                        t = norm_topic(m)
                        rows.append((m.id, t, m.reply_to_msg_id))
                ubdb.set_topics(path.stem, rows)
                log.info("%s: проставил темы у %d старых сообщений (без темы осталось %d)", title, len(rows),
                         ubdb.topic_gaps(path.stem))
            if not done_flag.exists():
                done_flag.write_text("1")   # только после удачи: сорвавшуюся разметку повторим при следующем запуске
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: темы у старых сообщений не проставил: %s", title, str(exc)[:100])
    style_file = DATA / f"style_{path.stem}.json"
    # Названия чатов и id своего аккаунта — для просмотра чатов в админке владельца (в базе чат записан под именем-ключом).
    try:
        tf = DATA / "titles.json"
        titles = json.loads(tf.read_text(encoding="utf-8")) if tf.exists() else {}
        titles.update({path.stem: str(title), "_me": me.id})
        tf.write_text(json.dumps(titles, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.info("названия чатов не записаны: %s", exc)
    # Настройки группы (style_<группа>.json): typo_rate, cooldown — перекрывают общие.
    style = json.loads(style_file.read_text()) if style_file.exists() else {}
    typo_rate = style.get("typo_rate", 0.05)
    cooldown = int(style.get("cooldown", COOLDOWN))
    avg_words = float(style.get("avg_words", 6))
    max_words = int(style.get("max_words", max(5, round(avg_words * 1.8))))
    # Образцы живых сообщений этого чата — модель подстраивается под них лучше,
    # чем под любые описания стиля.
    samples: list[str] = []
    media_n = {"гифка": 0, "фото": 0, "стикер": 0, "all": 0, "reply": 0}
    # Стикеры, которыми пользуются в этом чате: эмодзи -> id сообщений с ними.
    # Свои наборы не нужны — шлём те же стикеры, что и местные.
    stickers: dict[str, deque] = {}

    def note_sticker(r: dict) -> None:
        m = re.match(r"\[стикер (\S+?)[\]:]", r.get("media") or "")
        # Насмешливые и пошлые — мимо: что на самом стикере, бот не видит.
        if m and emo_key(m.group(1)) and emo_key(m.group(1))[0] not in "🤡💩🖕👎🤮👄👅🍆🍌🍑🔞":
            stickers.setdefault(emo_key(m.group(1)), deque(maxlen=40)).append(r["id"])
    chat = path.stem  # имя чата в базе
    for r in ubdb.tail(chat, 3000):
        if r["sender_id"] != me.id and not is_bot(r):
            media_n["all"] += 1
            media_n["reply"] += bool(r.get("reply_to"))
            for k in ("гифка", "фото", "стикер"):
                if r["media"].startswith("[" + k):
                    media_n[k] += 1
            note_sticker(r)
        t = r["text"].strip().replace("\n", " ")
        if r["sender_id"] != me.id and not is_bot(r) and 1 <= len(t.split()) <= 15 \
                and "http" not in t and not re.fullmatch(r"[@/]\S+", t):
            samples.append(t)

    # Как часто люди тут отвечают гифкой / картинкой — модели как справка,
    # решает она сама, без принуждения и без кулдауна.
    total = max(media_n["all"], 1)
    gif_rate = media_n["гифка"] / total
    img_rate = media_n["фото"] / total
    reply_share = media_n["reply"] / total
    # Свои реплики «просто так» — только по делу (ответ, факт, мнение по теме). Раньше это
    # было лишь в Террарии; без проверки он вставлял общие комментарии вроде «вы тут срётесь».
    strict_free = bool(style.get("strict_free", True))
    tools_auto = bool(style.get("tools_auto", ASSIST_DEFAULT))  # инструменты: решает сама модель, а не классификатор «задача/болтовня»
    voice_limit = int(style.get("voice_per_hour", VOICE_PER_HOUR))  # голосовых по решению модели в час; 0 — без лимита
    filter_notice = bool(style.get("filter_notice"))  # писать в чат, когда запрос отклонил фильтр Google
    notice_last = [0.0]
    loose = bool(style.get("loose")) or not TONE_LIMITS  # «свой» чат: без запретов на мат, оскорбления и пошлые шутки
    obey_ids = {int(x) for x in style.get("obey", OWNER_IDS if ASSIST_DEFAULT else [])}
    listen_ids = {int(x) for x in style.get("listen", []) if str(x).lstrip("-").isdigit()}
    listen_admins = bool(style.get("listen_admins"))
    # Боты, которым в этом чате можно отвечать (style → "bots_ok": [id]); остальных ботов бот по-прежнему не слушает.
    bots_ok = {int(x) for x in style.get("bots_ok", []) if str(x).lstrip("-").isdigit()}
    bot_talk: deque = deque()   # ответы ботам за последний час — чтобы два бота не заболтали друг друга
    BOT_TALK_PER_HOUR = int(os.getenv("USERBOT_BOT_TALK_PER_HOUR", "20"))

    def muted_bot(rec: dict) -> bool:
        """Бот, которому здесь не отвечаем. Разрешённый бот — как обычный собеседник, но с лимитом в час."""
        if not is_bot(rec):
            return False
        if rec.get("sender_id") not in bots_ok:
            return True
        now = time.time()
        while bot_talk and now - bot_talk[0] > 3600:
            bot_talk.popleft()
        return len(bot_talk) >= BOT_TALK_PER_HOUR
    yt_ok = bool(style.get("youtube"))
    yt_times: deque = deque()
    yt_used: set = set()
    chat_admins: set = set()

    async def admins_loop() -> None:
        """Админы чата — для «выполнять поручения админов» и чтобы модерация их не трогала. Обновляем раз в час."""
        from telethon.tl.types import ChannelParticipantsAdmins
        while True:
            try:
                got = await c.get_participants(entity, filter=ChannelParticipantsAdmins())
                chat_admins.clear()
                chat_admins.update(u.id for u in got if not getattr(u, "bot", False) and u.id != me.id)
                log.info("%s: админов чата: %d%s", title, len(chat_admins),
                         " — их поручения выполняю" if listen_admins else " — модерация их не трогает")
            except Exception as exc:  # noqa: BLE001
                log.info("%s: список админов не получил: %s", title, str(exc)[:80])
            await asyncio.sleep(3600)
    admins_on = [False]

    def admins_start() -> None:
        """Список админов загружается один раз на чат: при запуске или когда модерацию включили на ходу."""
        if not admins_on[0]:
            admins_on[0] = True
            spawn(admins_loop())
    if listen_admins or style.get("moderate"):
        admins_start()
    # Кому доступен помощник. Экземпляр из гостевой админки задаёт список сам (USERBOT_ASSIST_USERS, может быть
    # пустым); если переменной нет — как раньше: помощник только для «хозяев» чата.
    _assist_env = os.getenv("USERBOT_ASSIST_USERS")
    assist_ids = None if _assist_env is None else (
        {int(x) for x in _assist_env.split(",") if x.strip().lstrip("-").isdigit()} if ASSIST_DEFAULT else set())

    def can_assist(sender_id) -> bool:
        return sender_id in (obey_ids if assist_ids is None else assist_ids)  # кого в этом чате он слушается беспрекословно
    # Книга, по которой у чата есть справочник (style_<чат>.json: "lore": "<имя книги>").
    book = str(style.get("lore", "")) if style.get("lore") else ""
    book_title = str(style.get("lore_title", book))

    # Сама модель гифку или стикер почти не выбирает (3 раза за 3 дня), хотя люди тут
    # шлют их в каждом десятом сообщении. Поэтому с той же частотой подталкиваем.
    nudge_rate = float(os.getenv("USERBOT_MEDIA_NUDGE", "0")) or max(
        0.08, (media_n["гифка"] + media_n["стикер"]) / total)

    def media_nudge() -> str:
        if random.random() >= nudge_rate:
            return ""
        roll = random.random()
        kind = ("стикером (STICKER: эмодзи из списка)" if stickers and roll < 0.5
                else "звуком-мемом (SOUND: запрос)" if roll < 0.7 else "гифкой (GIF: запрос)")
        return (f"\nВ этот раз ответь {kind} вместо текста — если тебе написали шутку, эмоцию, подкол "
                "или болтовню. Если это вопрос по делу, просьба или поручение — отвечай словами и делай, что просят.")

    lengths = [len(t.split()) for t in samples] or [5]
    names: dict[int, str] = {}  # id автора -> как он подписан, из недавней истории
    _taken: list = [None, frozenset(), ()]  # (по чему посчитано, слова чужих имён, тёзки)

    def _others() -> None:
        key = (len(names), ME["name"], tuple(w for w, _ in ME["words"]))
        if _taken[0] == key:
            return
        mine = {w for w, _ in ME["words"]}
        words, same = set(), []
        for uid, n in names.items():
            if uid == me.id:
                continue
            ws = {w.lower() for w in _name_words(re.sub(r"\(@\w+\)$", "", n))}
            words |= ws
            if ws & mine:
                same.append(n)
        _taken[:] = [key, frozenset(words), tuple(same)]

    def taken() -> frozenset:
        """Слова из имён других участников чата — по ним одним его не зовут."""
        _others()
        return _taken[1]

    def namesakes() -> tuple:
        _others()
        return _taken[2]

    # Живые пары «сообщение → как на него ответил местный» из истории чата. Перед ответом
    # находим пары, где сообщение похоже на то, на которое он сейчас отвечает: так модель
    # видит не абстрактный «стиль чата», а как тут реально реагируют именно на такое.
    def _stems(text: str) -> frozenset:
        return frozenset(w[:5] for w in re.findall(r"[а-яёa-z]{4,}", text.lower()))

    pairs: list[tuple[frozenset, str, str, bool]] = []
    hist = ubdb.tail(chat, 25000)
    # Его собственные фразы: когда его передразнивают («Смени методичку заело уже» — 17 раз за вечер),
    # эти сообщения нельзя показывать модели как пример того, как отвечают местные: она возвращает
    # свою же коронную фразу обратно в чат.
    _norm = lambda t: re.sub(r"[^\w\s]", "", (t or "").lower()).strip()  # noqa: E731
    own_said = {_norm(r["text"]) for r in hist if r["sender_id"] == me.id and len(r["text"].split()) >= 2}
    for r in hist[-5000:]:
        if r["sender_id"] and r["name"] != "?":
            names[r["sender_id"]] = r["name"]
    hist_by = {r["id"]: r for r in hist}
    # «Удачный» ответ — тот, на который кто-то другой ответил дальше: разговор
    # пошёл, а не заглох. Такие примеры модели и показываем в первую очередь.
    engaged: set = set()
    for r in hist:
        p_ = hist_by.get(r.get("reply_to"))
        if p_ and p_["sender_id"] != r["sender_id"] and not is_bot(r):
            engaged.add(p_["id"])
    for r in hist:
        a = hist_by.get(r.get("reply_to"))
        b = r["text"].strip().replace("\n", " ")
        if not a or not b or not a["text"].strip() or len(b.split()) > 14 or len(b) < 2:
            continue
        if me.id in (r["sender_id"], a["sender_id"]) or r["sender_id"] == a["sender_id"] or is_bot(r) or is_bot(a):
            continue
        st = _stems(a["text"])
        if _norm(b) in own_said:
            continue
        if len(st) >= 2 and not b.startswith("/") and "http" not in b:
            good = r["id"] in engaged and len(b.split()) >= 2 and not HEAVY.search(b)
            pairs.append((st, a["text"].strip().replace("\n", " ")[:120], b, good))
    good_pairs = [(a, b) for _, a, b, g in pairs if g]
    log.info("%s: пар «сообщение → ответ» %d, удачных %d", title, len(pairs), len(good_pairs))
    # Короткие сообщения, на которые в этом чате отвечают боты («ферма», «дуэль», «баланс»), —
    # это команды ботам, а не разговор: сам на них не откликается.
    _cmd_n: dict[str, int] = {}
    for r in hist:
        a = hist_by.get(r.get("reply_to"))
        if a and is_bot(r) and not is_bot(a) and a["text"].strip() and len(a["text"].split()) <= 3:
            k = a["text"].strip().lower()
            _cmd_n[k] = _cmd_n.get(k, 0) + 1
    bot_cmds = {k for k, n in _cmd_n.items() if n >= 3}
    del hist, hist_by
    # Редкие слова важнее частых: «себе», «наконец» есть везде и о теме ничего не говорят.
    df: dict[str, int] = {}
    for st, _a, _b, _g in pairs:
        for w in st:
            df[w] = df.get(w, 0) + 1
    import math

    def idf(w: str) -> float:
        return math.log((len(pairs) + 1) / (df.get(w, 0) + 1))
    log.info("%s: живых пар «сообщение → ответ» в памяти: %d", title, len(pairs))

    async def recall_hint(target: dict | None) -> str:
        """Память о старых разговорах: поиск по всей истории чата того, что на эту тему раньше
        говорили он сам и этот собеседник. В ленте видны только последние 60 сообщений — без
        этого он не помнит, что обсуждал с человеком неделю или год назад."""
        if not target or not target.get("sender_id"):
            return ""
        said = target.get("text") or heard_text(target.get("media", ""))
        words = [w for w in re.findall(r"[^\W\d_]{4,}", said.lower()) if w[:5] not in common]
        if len(set(words)) < 2:
            return ""
        oldest = feed[0]["id"] if feed else None
        try:
            found = ubdb.search(" ".join(words), chat=chat, limit=40, any_word=True, max_id=oldest)
        except Exception as exc:  # noqa: BLE001 — память не должна ронять ответ
            log.debug("поиск по истории не удался: %s", exc)
            return ""
        # По смыслу: то же самое другими словами («чем валить растение» ~ «как убить плантеру»).
        try:
            close = await asyncio.wait_for(ubvec.search(said, chat, k=30, max_id=oldest, floor=0.72), 15)
        except Exception as exc:  # noqa: BLE001
            close = []
            log.debug("поиск по смыслу не удался: %s", exc)
        seen_ids = {r["id"] for r in close}
        found = close + [r for r in found if r["id"] not in seen_ids]
        now = time.time()
        scored = []
        for rank, r in enumerate(found):
            mine = r["sender_id"] == me.id
            if not (mine or r["sender_id"] == target["sender_id"]) or len(r["text"].split()) < 3:
                continue
            if mine and r["date"] < since_iso:  # свои реплики в отменённой манере не вспоминаем
                continue
            # Чем точнее совпадение, тем выше; недавнее поднимаем: разговор недельной давности
            # вспоминается легче, чем позапрошлогодний.
            age = (now - datetime.fromisoformat(r["date"]).timestamp()) / 86400
            scored.append((rank - (12 if age < 14 else 6 if age < 90 else 0), r))
        keep = [r for _score, r in sorted(scored, key=lambda x: x[0])[:3]]
        if len(keep) < 2:
            return ""
        keep.sort(key=lambda r: r["id"])
        who = lambda r: "ты" if r["sender_id"] == me.id else r["name"]  # noqa: E731
        blocks = []
        for r in keep:
            # Реплика вместе с тем, на что она отвечала, и с ответом на неё: одна фраза без
            # контекста часто непонятна.
            lines = []
            parent = ubdb.get(chat, r["reply_to"]) if r.get("reply_to") else None
            if parent and parent["text"].strip():
                lines.append(f"  {who(parent)}: {parent['text'][:160]}")
            lines.append(f"  {who(r)}: {r['text'][:220]}")
            answer = next((x for x in ubdb.replies_to(chat, [r["id"]], 5)
                           if x["text"].strip() and x["sender_id"] in (me.id, target["sender_id"])), None)
            if answer:
                lines.append(f"  {who(answer)}: {answer['text'][:160]}")
            blocks.append(f"{r['date'][:10]}:\n" + "\n".join(lines))
        return ("\n\nИз ваших старых разговоров в этом чате на похожую тему (ты это помнишь; опирайся, только если "
                "к месту, и не пересказывай):\n" + "\n".join(blocks))

    def similar_hint(target: dict | None) -> str:
        if not pairs:
            return ""
        q = _stems((target or {}).get("text", ""))
        best, seen_b = [], set()
        if len(q) >= 2:
            qw = sum(idf(w) ** 2 for w in q) ** 0.5 or 1.0
            # удачные ответы (на них ответили дальше) поднимаем выше
            scored = sorted(((sum(idf(w) ** 2 for w in q & st) / (qw * (sum(idf(w) ** 2 for w in st) ** 0.5 or 1.0))
                              * (1.3 if g else 1.0), a, b)
                             for st, a, b, g in pairs if q & st), key=lambda x: -x[0])
            for score, a, b in scored:
                if score < 0.35 or b.lower() in seen_b:
                    continue
                seen_b.add(b.lower())
                best.append(f"- на «{a}» ответили: «{b}»")
                if len(best) >= 6:
                    break
        head = "Как люди в этом чате отвечали на похожие сообщения"
        if False and len(best) < 3 and good_pairs:   # случайные пары учили отвечать невпопад — только похожие
            # похожих мало — добираем живыми ответами, после которых разговор продолжился
            for a, b in random.sample(good_pairs, min(12, len(good_pairs))):
                if b.lower() not in seen_b and len(best) < 8:
                    seen_b.add(b.lower())
                    best.append(f"- на «{a}» ответили: «{b}»")
            head = "Как люди в этом чате живо отвечают друг другу (ответы, после которых разговор пошёл дальше)"
        if len(best) < 2:
            return ""
        return (f"\n\n{head} — реальные примеры; это образец того, как тут реагируют: цепляются за конкретное "
                "в сообщении, тон, длина, слова. Дословно не копируй и на сами примеры не отвечай:\n" + "\n".join(best))

    long_now = [False]   # эту реплику можно развёрнуто (решается в _respond перед запросом к модели)

    def length_hint() -> str:
        """Длина этой реплики — как у случайного реального сообщения чата. Без этого модель
        каждый раз выдаёт аккуратную фразу в 5–8 слов, а люди в трети случаев пишут 1–3 слова."""
        if long_now[0]:
            return (f"В этот раз можно развёрнуто — 2–4 предложения (до {LONG_WORDS} слов), если есть что сказать; "
                    "живым разговорным языком, без канцелярита. Это важнее слов «коротко, одна фраза» в роли.\n")
        n = random.choice(lengths)
        if n <= 2:
            return ("В этот раз ответь совсем коротко, в одно-два слова (если это не вопрос по делу, где нужен "
                    "ответ по существу). Но зацепись за конкретное в его сообщении — не общая отписка вроде "
                    "«ага», «ну ладно», «бывает», которая подошла бы к чему угодно.\n")
        if n <= 4:
            return ("В этот раз уложись в 2–4 слова, можно обрывком фразы — но про то, что он сказал, "
                    "а не дежурная отбивка.\n")
        return f"В этот раз примерно {min(n, max_words)} слов.\n"

    def style_hint() -> str:
        pick = random.Random(int(time.time() // 3600)).sample(samples, min(15, len(samples)))   # час одни и те же: кэш
        return (f"Этот чат называется «{title}». Говори о том, чем живёт именно он; темы из других чатов "
                f"(другие игры, другие книги) сюда сам не приноси.\n\n"
                f"Как пишут в этом чате (случайные реальные сообщения, НЕ отвечай на них, "
                f"это образец стиля и длины):\n" + "\n".join(f"- {t}" for t in pick) +
                f"\n\nЛюди тут пишут в среднем {avg_words:.0f} слов. " +
                ("" if long_now[0] else f"Твоё сообщение — не длиннее {max_words} слов, обычно короче.\n") + length_hint() +
                f"Гифкой тут отвечают в {gif_rate:.0%} сообщений, картинкой — в {img_rate:.0%}: "
                "если реакция просится гифкой или картинкой (GIF: / IMG:) — смело, решай сам." +
                draw_hint() +
                (f"\nСтикером тут отвечают в {media_n['стикер'] / total:.0%} сообщений. Тебе доступны стикеры "
                 f"этого чата с эмодзи: {' '.join(sorted(stickers, key=lambda e: -len(stickers[e]))[:25])} "
                 "(строка STICKER: эмодзи)." if stickers else "") + media_nudge())

    async def send_sticker(emoji: str, reply_to):
        """Шлёт один из стикеров, которыми в этом чате уже отвечали с таким эмодзи."""
        ids = list(stickers.get(emoji, ()))
        random.shuffle(ids)
        for mid in ids[:6]:
            try:
                m = await c.get_messages(entity, ids=mid)
                if not m or not m.sticker:
                    continue  # сообщение удалили
                pack = await pack_of(c, m.sticker)
                if pack and pack_banned(pack):
                    log.info("стикер %s из пака %s (%s) — пак в бане, беру другой", emoji, pack[1], pack[0])
                    continue
                ok, why = await sticker_ok(c, m, pack)
                if not ok:
                    log.info("стикер %s из пака %s не прошёл проверку (%s) — беру другой",
                             emoji, pack[1] if pack else "?", why)
                    continue
                async with c.action(entity, "sticker"):
                    await asyncio.sleep(random.uniform(1.5, 4))
                msg = await c.send_file(entity, m.media.document, reply_to=reply_to)
                log.info("стикер %s отправлен из пака %s (id %s)", emoji, pack[1] if pack else "?", pack[0] if pack else "?")
                return msg
            except Exception as exc:  # noqa: BLE001
                log.warning("стикер %s не отправился: %s", emoji, exc)
                return None
        log.info("стикера %s в этом чате не нашлось", emoji)
        return None
    log.info("%s: опечатки в %.1f%% сообщений", title, typo_rate * 100)
    log.info("%s: стикер/гифка — подталкиваю в %.0f%% ответов, стикеров с эмодзи: %d",
             title, nudge_rate * 100, len(stickers))

    feed: deque = deque(ubdb.tail(chat, CONTEXT_LINES), maxlen=CONTEXT_LINES)

    async def auto_roles_loop() -> None:
        n = int(style.get("cat_top", CAT_TOP))
        while n > 0:
            try:
                since = (datetime.now(timezone.utc) - timedelta(days=CAT_TOP_DAYS)).isoformat()
                rows = await asyncio.to_thread(ubdb.top_repliers, chat, me.id, since, n)
                top = [(sid, nm, k) for sid, nm, k in rows
                       if k >= CAT_TOP_MIN and not is_bot({"name": nm, "sender_id": sid})][:n]
                new = {sid: CAT_ROLE.format(name=re.sub(r"[\u0600-\u08ff\u0300-\u036f]+", "", nm).strip(" .") or "него")
                       for sid, nm, _k in top}
                if set(new) != set(AUTO_ROLES.get(chat, {})):
                    log.info("%s: кошкодевочка для топ-%d пишущих: %s", title, n,
                             ", ".join(f"{nm[:20]} ({k})" for _s, nm, k in top) or "никого")
                AUTO_ROLES[chat] = new
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: топ пишущих не посчитан: %s", title, str(exc)[:120] or type(exc).__name__)
            await asyncio.sleep(3600)

    spawn(auto_roles_loop())

    sent_times: deque = deque()
    missed: dict[int, dict] = {}  # sender_id -> обращение к нему без ответа
    muted_until = [0.0]
    since_people = [0]  # сообщений с прошлого обновления памяти о людях

    async def refresh_people() -> None:
        try:
            await update_people(list(feed)[-(PEOPLE_EVERY + 5):], me.id, str(title), chat)
        except Exception as exc:  # noqa: BLE001
            log.warning("память о людях не обновилась: %s", str(exc)[:150] or type(exc).__name__)
    # Когда он последний раз писал в эту группу — от этого зависит, как быстро отвечать.
    mine = [r for r in feed if r["sender_id"] == me.id]
    last_active = [datetime.fromisoformat(mine[-1]["date"]).timestamp() if mine else 0.0]
    # Время последней «самовольной» реплики переживает перезапуск: раньше
    # каждый рестарт обнулял паузу, и после него бот сразу лез в разговор.
    mood = Mood(DATA / f"mood_{path.stem}.json")
    phase = Phase(DATA / f"phase_{path.stem}.json")
    free_file = DATA / f"last_free_{path.stem}"
    last_free = float(free_file.read_text()) if free_file.exists() else time.time()
    lock = asyncio.Lock()
    pending: dict[str, asyncio.Task] = {}
    latest_direct: dict[int, int] = {}  # sender_id -> id его последнего обращения
    series_since: dict = {}             # sender_id -> когда началась его серия сообщений, ещё без ответа

    def series_overdue(sid) -> bool:
        """Серия идёт дольше SERIES_MAX секунд: человек шлёт по слову без перерыва. Ждать конца уже нельзя —
        отвечаем на то, что есть (вся серия и так видна в ленте), иначе бот молчал всю серию."""
        t0 = series_since.get(sid)
        return bool(t0) and time.time() - t0 > SERIES_MAX
    last_help = [0.0]  # когда последний раз пробовал ответить на вопрос в общий чат
    last_react = [time.time()]  # когда последний раз пробовал поставить реакцию «просто так»
    typing_until: dict[int, float] = {}  # sender_id -> до какого момента он «печатает…»
    typing_seen: list[int] = []

    opened = [0.0]

    async def open_chat() -> None:
        """«Открыть» чат, как это делает приложение: онлайн + прочитать последние
        сообщения. Только после этого Telegram начинает присылать из супергруппы
        статусы «печатает» — без них не понять, дописал ли собеседник мысль."""
        if time.time() - opened[0] < 20:
            return
        opened[0] = time.time()
        try:
            await c(UpdateStatusRequest(offline=False))
            ms = await c.get_messages(entity, limit=1)
            await c.send_read_acknowledge(entity, ms)
        except Exception as exc:  # noqa: BLE001 — это удобство, а не обязательный шаг
            log.debug("%s: открыть чат не вышло: %s", title, exc)

    async def wait_typing(sender: int | None, limit: float = 30) -> None:
        """Собеседник ещё печатает — мысль не закончена: ждём, пока допишет.
        Статус «печатает» живёт ~6 с и продлевается, пока человек набирает."""
        start = time.time()
        waited = False
        if not WAIT_SERIES:
            return
        while sender and time.time() < typing_until.get(sender, 0) and time.time() - start < limit:
            waited = True
            await asyncio.sleep(0.5)
        if waited:
            log.info("%s: собеседник печатал — подождал %.0f c", title, time.time() - start)
            await asyncio.sleep(1)  # дописанное сообщение успевает прийти и попасть в latest_direct
    # Свои последние реплики: модель без них залипает на одних словах и одной теме
    # («лишь бы не душнили», «лень», «нахуй такие приколы»).
    own: deque = deque(maxlen=30)
    # own_since: с какого момента считать «свои реплики». Старые (в отменённой манере)
    # модели показывать нельзя — она продолжает их стиль.
    since_file = DATA / "own_since"
    own_since = float(since_file.read_text()) if since_file.exists() else 0.0
    since_iso = datetime.fromtimestamp(own_since, tz=timezone.utc).isoformat()
    for t in ubdb.own_texts(chat, me.id, since_iso, 60):
        if t.strip():
            own.append(t.strip())

    def stems(text: str) -> set[str]:
        return {w[:5] for w in re.findall(r"[а-яёa-z]{4,}", text.lower())}

    # Служебные слова повторяются у всех и всегда — это не «залип на одном слове».
    # Без этого списка ответ то и дело уходил на переделку из-за «этого» и «через».
    common = {"этого", "этому", "через", "столь", "прост", "тольк", "вообщ", "сейча", "тепер", "может", "когда",
              "потом", "тогда", "очень", "будет", "чтобы", "после", "почем", "никто", "вроде", "какой", "такой",
              "такое", "такие", "можно", "нужно", "давай", "ладно", "сразу", "зачем", "опять", "всегд", "никог",
              "кажет", "больш", "меньш", "лучше", "совсе", "конеч", "навер", "будто", "котор", "тольк", "даже",
              "своих", "своей", "этими", "этих", "этот", "здесь", "нибуд", "равно", "which", "there", "about",
              "если", "тебя", "меня", "тебе", "себя", "себе", "было", "есть", "надо", "тоже", "пока", "куда",
              "хоть", "чего", "этом", "того", "быть", "будь", "типа", "блин", "либо", "один", "чтоб", "ведь",
              "него", "нему", "всех", "всем", "твой", "твоя", "твои", "мной", "нами", "вами", "того", "тут",
              "там", "ещё", "еще", "или", "что", "это", "как", "так", "вот", "где", "кто", "при", "про", "для",
              "with", "that", "this", "have", "just", "like"}

    def worn() -> dict[str, int]:
        """Корни слов, которые он уже повторял: корень -> в скольких из последних реплик."""
        n: dict[str, int] = {}
        for t in own:
            for w in stems(t):
                n[w] = n.get(w, 0) + 1
        return {w: k for w, k in n.items() if k >= 2 and w not in common and w not in role_stems()}

    _role_st = [0.0, frozenset()]

    def role_stems() -> frozenset:
        """Слова роли, персоны и правил чата («хозяин», «кошечка», «мур») — её суть, а не слова-паразиты:
        запрещать их как «затёртые» значило спорить с самой ролью."""
        if time.time() - _role_st[0] > 600:
            try:
                txt = (ROLES_FILE.read_text(encoding="utf-8") if ROLES_FILE.exists() else "") + CAT_ROLE + \
                    (PERSONA_FILE.read_text(encoding="utf-8") if PERSONA_FILE.exists() else "") + ME.get("name", "") + \
                    " ".join(r["text"] for r in rules_load(chat))
                _role_st[1] = frozenset(stems(txt))
            except Exception:  # noqa: BLE001
                pass
            _role_st[0] = time.time()
        return _role_st[1]

    catch = {"words": [], "at": 0.0}

    def catchwords() -> list[str]:
        """Его «коронные» слова: корни, которые за две недели встречаются в его репликах ≥3 раз и при этом
        намного чаще, чем у остальных в чате. Последние 30 реплик этого не ловят: слово всплывает раз в
        несколько дней и каждый раз выглядит свежим, а чат его уже запомнил («опять про методичку»)."""
        if time.time() - catch["at"] < 3 * 3600:
            return catch["words"]
        catch["at"] = time.time()
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
            mine_n, mine, rest_n, rest = 0, {}, 0, {}
            for r in ubdb.tail(chat, 40000):
                if r["date"] < since or not r["text"]:
                    continue
                st = {w[:6] for w in re.findall(r"[а-яёa-z]{6,}", r["text"].lower())}
                if r["sender_id"] != me.id and _norm(r["text"]) in own_said:
                    continue   # его передразнивают его же фразой — это не «так говорят в чате»
                if r["sender_id"] == me.id and r["text"].strip() == FILTER_NOTICE:
                    continue   # служебное предупреждение, не его речь
                if r["sender_id"] == me.id:
                    mine_n += 1
                    for w in st:
                        mine[w] = mine.get(w, 0) + 1
                else:
                    rest_n += 1
                    for w in st:
                        rest[w] = rest.get(w, 0) + 1
            # слова роли («хозяин», «кошечка») — не паразиты, а её суть
            role_text = (ROLES_FILE.read_text(encoding="utf-8") if ROLES_FILE.exists() else "") + CAT_ROLE + \
                (PERSONA_FILE.read_text(encoding="utf-8") if PERSONA_FILE.exists() else "") + ME.get("name", "")
            keep = {w[:6] for w in re.findall(r"[а-яёa-z]{6,}", role_text.lower())}
            out = []
            for w, k in sorted(mine.items(), key=lambda x: -x[1]):
                if k < 3 or w in keep or w[:5] in common:
                    continue
                if k / max(mine_n, 1) > 6 * (rest.get(w, 0) + 1) / max(rest_n, 1):
                    out.append(w)
            catch["words"] = out[:24]
            if out:
                log.info("%s: коронные слова за две недели: %s", title, ", ".join(out[:24]))
        except Exception as exc:  # noqa: BLE001
            log.info("%s: коронные слова не посчитаны: %s", title, exc)
        return catch["words"]

    def own_hint() -> str:
        if not own:
            return ""
        hint = ("\n\nТвои последние реплики в этом чате (старые сверху). Не повторяй их: ни слова, ни обороты, "
                "ни заход, ни мысль — скажи другое и другими словами:\n" + "\n".join(f"- {t}" for t in list(own)[-15:]))
        # Заезженные слова называем заранее: раньше модель узнавала о них только после
        # готового черновика, шла на переделку и на ней нередко просто отмалчивалась.
        tired = sorted(set(w for w, k in worn().items() if k >= 3) | set(catchwords()))
        if tired:
            hint += ("\nСлова, которые ты уже затёр, в этом ответе не используй вообще (и однокоренные тоже): "
                     + ", ".join(w + "…" for w in tired[:30]))
        return hint

    partners: dict[int, float] = {}     # с кем он сейчас разговаривает -> когда последний раз
    # Сообщения, где к нему обратились явно (упомянули, ответили на его реплику, команда).
    # Окно разговора продлевается только ответом на такие — не на догадку классификатора:
    # иначе ложная догадка → ответ → продление окна → новая догадка, и так по кругу.
    explicit: deque = deque(maxlen=300)

    answered: dict = {}  # собеседник → времена моих ответов ему

    def find_msg(msg_id) -> dict | None:
        """Сообщение по id: из ленты, иначе из базы. Ошибка базы — не повод
        терять обработку сообщения."""
        if not msg_id:
            return None
        r = next((x for x in reversed(feed) if x["id"] == msg_id), None)
        if r:
            return r
        try:
            return ubdb.get(chat, msg_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: #%s не прочитано из базы: %s", title, msg_id, exc)
            return None

    def heat(sender_id) -> int:
        """Сколько раз за последние 5 минут он уже ответил этому человеку."""
        q = answered.get(sender_id)
        if not q:
            return 0
        now = time.time()
        while q and now - q[0] > 300:
            q.popleft()
        return len(q)

    def maybe_to_me(rec: dict) -> bool:
        """Стоит ли вообще спрашивать классификатор: зовут по нику, пишет недавний
        собеседник или это одно из первых сообщений сразу после его реплики.
        Считаем по ленте ДО этого сообщения: к моменту проверки в ней уже могут
        лежать более новые сообщения, в том числе его собственные ответы."""
        now = time.time()
        if called(rec["text"], taken()):
            return True
        if now - partners.get(rec["sender_id"], 0) < PARTNER_WINDOW:
            return True
        try:
            rec_ts = datetime.fromisoformat(rec["date"]).timestamp()
        except (KeyError, ValueError):
            rec_ts = now
        if rec_ts - last_active[0] < 120:
            after = 0
            for r in reversed(feed):
                if r["id"] >= rec["id"]:
                    continue
                if r["sender_id"] == me.id:
                    return after <= 4
                after += 1
        return False

    # Пометка медиа без описания — только у тех типов, которые see() описывает.
    _BARE_MEDIA = re.compile(r"\[(?:фото|стикер[^\]:]*|гифка|видео|кружок)\]")

    async def series_hint(sender_id, event_id) -> str:
        """Его сообщения перед этим, на которые ещё не ответили. Серия вроде «фото с
        вопросом, потом «ну?»» получает один ответ — на последнее сообщение, — и раньше
        модель видела остальное только в общей ленте вперемешку с чужими репликами.
        Теперь серия называется прямо: ответить можно на всё сразу."""
        if not sender_id:
            return ""
        # Что я уже ответил ему — цитатой или по таблице связей «на что отвечал».
        mine = [r for r in feed if r["sender_id"] == me.id]
        done = {r.get("reply_to") for r in mine}
        try:
            done |= set(ubdb.answer_targets(chat, [r["id"] for r in mine]).values())
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: связи ответов не прочитаны: %s", title, exc)
        rest = series_rows(list(feed), sender_id, event_id, done)
        if not rest:
            return ""
        # Картинка из серии ещё описывается (до 30 с) — подождём немного: иначе модель
        # увидит голое «[фото]» и не свяжет «ну?» с вопросом на картинке.
        start = time.time()
        while time.time() - start < 10 and any(
                r.get("media") and _BARE_MEDIA.fullmatch(r["media"])
                and time.time() - datetime.fromisoformat(r["date"]).timestamp() < 40 for r in rest):
            await asyncio.sleep(0.5)
        lines = "\n".join(_line(r, me.id) for r in rest)
        return ("\n\nПеред этим он написал ещё (на это ты пока не отвечал). Если это одна мысль или "
                "продолжение — ответь на всё сразу одним сообщением, а не только на последнее:\n" + soften(lines))

    def remember_hint(sender_id) -> str:
        """Последние N сообщений этого человека в чате (кому бы он ни писал) — для тех, кого надо помнить."""
        n = remember_n(sender_id)
        if not n:
            return ""
        try:
            rows = ubdb.by_sender(chat, sender_id, n)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: сообщения человека из базы не прочитаны: %s", title, exc)
            return ""
        lines = []
        shown = {x["id"] for x in list(topic_view(feed))[-LIVE_LINES:]}   # это модель и так видит в ленте
        for r in rows:
            if r["id"] in shown:
                continue
            body = " ".join(filter(None, [re.sub(r":.*\]$", "]", r["media"], flags=re.S), r["text"]])).replace("\n", " ")
            if body:
                lines.append(f"{r['date'][5:16].replace('T', ' ')} {body[:220]}")
        if len(lines) < 3:
            return ""
        return (f"\n\nЧто он сам писал в этом чате в последнее время — его последние {len(lines)} сообщений по порядку "
                "(время UTC; кому угодно, не только тебе). Ты всё это помнишь: чем он занят, что его волнует, о чём "
                "шутил. Пользуйся к месту, как человек, который следит за ним, но не пересказывай и не цитируй "
                "списком:\n" + soften("\n".join(lines)))

    def thread_hint(sender_id) -> str:
        """Нить разговора с этим человеком — отдельно от общей ленты: в шумном
        чате модель теряла, о чём они говорили, и отвечала на последнее слово.
        Берётся из базы за THREAD_HOURS часов, а не из ленты (та — минут на 15)."""
        if not sender_id:
            return ""
        since = (datetime.now(timezone.utc) - timedelta(hours=THREAD_HOURS)).isoformat()
        try:
            chain = ubdb.thread(chat, me.id, sender_id, since, THREAD_LINES)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: разговор из базы не прочитан: %s", title, exc)
            chain = []
        have = {r["id"] for r in chain}
        # из ленты добавляем то, чего в нити нет: последнее его обращение и его ответы мне
        mine = {r["id"] for r in feed if r["sender_id"] == me.id}
        for r in feed:
            if r["id"] in have:
                continue
            if r["sender_id"] == sender_id and (r.get("reply_to") in mine or r["id"] == latest_direct.get(sender_id)):
                chain.append(r)
                have.add(r["id"])
        # …и мои реплики, на которые в нити кто-то отвечает: иначе модель видит
        # «(в ответ на #N)», а самого #N — своего же сообщения — в нити нет.
        refs = {r.get("reply_to") for r in chain}
        for r in feed:
            if r["sender_id"] == me.id and r["id"] in refs and r["id"] not in have:
                chain.append(r)
                have.add(r["id"])
        chain.sort(key=lambda r: r["id"])
        chain = chain[-THREAD_LINES:]
        # То, что и так видно в ленте ниже, второй раз не шлём (в разговоре один на один это была почти вся нить).
        shown = {x["id"] for x in list(topic_view(feed))[-LIVE_LINES:]}
        chain = [r for r in chain if r["id"] not in shown]
        if len(chain) < 2:
            return ""
        lines = "\n".join(f"{r['date'][11:16]} {_line(r, me.id)}" for r in chain)
        return ("\n\nВаш с ним разговор до того, что видно в ленте, по порядку, за последние сутки (время UTC; держи "
                "нить: помни, что ты сам уже сказал, не противоречь себе и не повторяйся):\n" + soften(lines))

    def can_send() -> bool:
        now = time.time()
        while sent_times and now - sent_times[0] > 3600:
            sent_times.popleft()
        return len(sent_times) < MAX_PER_HOUR

    def feed_add(rec: dict) -> None:
        """В ленту — без дублей: своё сообщение приходит дважды (как результат отправки
        и как обычное событие чата), и модель видела его в ленте два раза подряд."""
        for i in range(len(feed) - 1, max(len(feed) - 16, -1), -1):
            if feed[i]["id"] == rec["id"]:
                if len(rec["media"]) >= len(feed[i]["media"]):
                    feed[i] = rec
                return
        feed.append(rec)
        digest_state["new"] += 1
        if digest_state["new"] >= DIGEST_EVERY and len(feed) > LIVE_LINES + 10 and not digest_state["busy"]:
            digest_state["busy"] = True  # сразу: иначе несколько сообщений подряд запускали сводку по 3–4 раза
            spawn(refresh_digest())

    digest_state = {"new": DIGEST_EVERY, "busy": False, "fails": 0}

    async def refresh_digest() -> None:
        """Скользящая сводка: дописывает к прошлой сводке то, что с тех пор ушло из
        дословного хвоста ленты (всё старше последних LIVE_LINES сообщений).

        Раньше каждый раз сжималась вся старая часть ленты, а прошлая сводка почти
        никогда не передавалась — память кончалась на 100 сообщениях. А после
        неудачных пересчётов сообщения между сводками выпадали совсем."""
        digest_state["busy"] = True
        digest_state["new"] = 0
        ok = False
        try:
            old_part = list(feed)[:-LIVE_LINES]
            if not old_part:
                ok = True
                return
            prev = DIGESTS.get(id(feed), {})
            prev_text, prev_upto = prev.get("text", ""), prev.get("upto", 0)
            rows = [r for r in old_part if r["id"] > prev_upto] if prev_upto else old_part
            # После долгой тишины в чате старая сводка уже не про текущий разговор —
            # начинаем заново. Тишину меряем по датам сообщений, а не по времени пересчёта:
            # в медленном чате пересчёт и так бывает раз в несколько часов.
            if prev_upto and rows and prev.get("date"):
                try:
                    pause = (datetime.fromisoformat(rows[0]["date"])
                             - datetime.fromisoformat(prev["date"])).total_seconds()
                except ValueError:
                    pause = 0
                if pause > DIGEST_MAX_AGE:
                    prev_text, prev_upto, rows = "", 0, old_part
            if prev_upto and rows and rows[0]["id"] > prev_upto + 1 and old_part[0]["id"] > prev_upto:
                # Часть сообщений успела уехать из ленты, не попав в сводку (пересчёты
                # не удавались) — добираем их из базы.
                try:
                    gap = ubdb.between(chat, prev_upto, rows[0]["id"], 150)
                except Exception as exc:  # noqa: BLE001
                    gap = []
                    log.warning("%s: пропуск для сводки не добран: %s", title, exc)
                rows = gap + rows
            if not rows:
                ok = True
                return
            text = await make_digest(rows, me.id, title, prev_text)
            if text:
                DIGESTS[id(feed)] = {"text": text, "upto": rows[-1]["id"], "date": rows[-1]["date"],
                                     "ts": time.time()}
                log.info("%s: сводка ленты до #%s (+%d сообщ.): %r", title, rows[-1]["id"], len(rows), text[:300])
                ok = True
            elif digest_state["fails"] >= 2:
                # Третий отказ подряд на тот же кусок (чаще всего фильтр Google на мате и
                # подписях к картинкам): пропускаем его, оставив прежнюю сводку, — иначе
                # он гонялся бы в каждый пересчёт, а сводка не двигалась бы вовсе.
                DIGESTS[id(feed)] = {"text": prev_text, "upto": rows[-1]["id"], "date": rows[-1]["date"],
                                     "ts": time.time()}
                log.warning("%s: сводка не вышла 3 раза подряд — пропускаю кусок до #%s", title, rows[-1]["id"])
                ok = True
            else:
                log.warning("%s: сводка ленты пустая — повторю", title)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: сводка ленты не удалась: %s", title, str(exc)[:150] or type(exc).__name__)
        finally:
            if ok:
                digest_state["fails"] = 0
            else:
                digest_state["fails"] += 1
                # Первый отказ — повтор через пять сообщений (сбой обычно разовый);
                # дальше — в обычном ритме, чтобы не жечь запросы.
                if digest_state["fails"] == 1:
                    digest_state["new"] = max(digest_state["new"], DIGEST_EVERY - 5)
            digest_state["busy"] = False

    def link_reaction(to_id: int) -> None:
        """Ответил одной реакцией — запоминаем, чтобы recover() не отвечал повторно."""
        try:
            ubdb.link(chat, to_id, [0])
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: связь реакции на #%s не записана: %s", title, to_id, exc)

    def record_sent(msg, media: str = "", answer_to: int | None = None) -> None:
        """Отмечает своё отправленное сообщение: лента, база, «был в чате только что».
        answer_to — на какое сообщение это ответ (цитаты может и не быть)."""
        last_active[0] = time.time()
        rec = _record(msg, me)
        if media:
            rec["media"] = media
        elif msg.id in sound_titles:
            rec["media"] = f"[звук: {sound_titles.pop(msg.id)}]"
        feed_add(rec)
        ubdb.add(chat, rec)
        if answer_to:
            try:
                ubdb.link(chat, answer_to, [msg.id])
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: связь ответа #%s → #%s не записана: %s", title, msg.id, answer_to, exc)

    async def fix_typo(msg, clean: str) -> None:
        """Как человек: перечитал своё сообщение и поправил опечатку правкой."""
        await asyncio.sleep(random.uniform(4, 15))
        try:
            await c.edit_message(entity, msg, clean[:4000], parse_mode=None)
        except Exception as exc:  # noqa: BLE001 — сообщение могли удалить, правка могла быть запрещена
            log.info("%s: опечатку в #%s не поправил (%s)", title, msg.id, type(exc).__name__)
            return
        log.info("%s: поправил опечатку в #%s: %r", title, msg.id, clean[:80])
        for r in feed:
            if r["id"] == msg.id:
                r["text"] = clean
        rec = ubdb.get(chat, msg.id)
        if rec:
            rec["text"] = clean
            ubdb.add(chat, rec)

    top_last = [0.0]

    async def send_top(msg, n: int, days: int) -> None:
        import ubstats
        try:
            top = await asyncio.to_thread(ubstats.collect, chat, days, 150 if days >= 14 else 40, me.id)
            top = [x for x in top if x["score"] > 0][:n]
            if not top:
                log.info("%s: топ — мало данных за %d дн.", title, days)
                return
            span = "сутки" if days == 1 else "неделю" if days == 7 else "месяц" if days == 30 else f"{days} дн"
            lines = [f"Топ буйных за {span}"]
            for i, x in enumerate(top, 1):
                name = re.sub(r"[@\u0600-\u08ff]+", "", x["name"]).strip(" .") or "?"
                lines.append(f"{i}. {name[:24]} — {x['why'] or 'всего понемногу'} "
                             f"(мат {x['mat']:.0f} на 100, до {x['flood']} в час)")
            await open_chat()
            async with c.action(entity, "typing"):
                await asyncio.sleep(random.uniform(3, 7))
            sent_msg = await c.send_message(entity, "\n".join(lines)[:4000], reply_to=msg.id, parse_mode=None)
            record_sent(sent_msg)
            log.info("%s: отправил топ (%d чел., %d дн.)", title, len(top), days)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: топ не отправился: %s", title, str(exc)[:150] or type(exc).__name__)

    async def delete_own(ids: list[int], why: str) -> int:
        """Стирает свои сообщения в чате (у всех), убирает их из ленты и базы."""
        ids = [i for i in ids if i]
        if not ids:
            return 0
        try:
            await c.delete_messages(entity, ids, revoke=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: удалить %s не вышло: %s", title, ids, str(exc)[:120] or type(exc).__name__)
            return 0
        gone = set(ids)
        keep = [r for r in feed if r["id"] not in gone]
        feed.clear()
        feed.extend(keep)
        ubdb.delete(chat, ids)
        log.info("%s: удалил свои сообщения %s (%s)", title, ids, why)
        return len(ids)

    async def delete_by_command(msg, n: int) -> None:
        if msg.reply_to_msg_id:
            orig = ubdb.get(chat, msg.reply_to_msg_id)
            ids = [msg.reply_to_msg_id] if orig and orig["sender_id"] == me.id else []
        else:
            since = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()  # старше 48 ч Telegram у всех не сотрёт
            ids = [r["id"] for r in ubdb.tail(chat, 3000) if r["sender_id"] == me.id and r["date"] >= since][-n:]
        await asyncio.sleep(random.uniform(1, 3))
        await delete_own(ids, "по команде владельца")

    async def second_thought(msg) -> None:
        """Как человек: написал, перечитал — и стёр."""
        await asyncio.sleep(random.uniform(6, 25))
        await delete_own([msg.id], "передумал")

    voice_times: deque = deque()  # когда слал голосовые по решению модели
    draw_times: deque = deque()   # когда рисовал картинки по строке DRAW:

    def draw_room() -> bool:
        """Можно ли сейчас рисовать: включено, чат не против, часовой потолок не выбран."""
        if not DRAW_ON or not style.get("draw", True):
            return False
        now_d = time.time()
        while draw_times and now_d - draw_times[0] > 3600:
            draw_times.popleft()
        return not DRAW_PER_HOUR or len(draw_times) < DRAW_PER_HOUR

    def draw_hint() -> str:
        if not draw_room():
            return ""
        return ("\nЕсли ты в шутку обещаешь что-то сделать руками — медаль, грамоту, диплом, открытку, табличку, "
                "мем, «портрет» — или тебя прямо просят такое нарисовать, можешь правда нарисовать: добавь отдельной "
                "строкой DRAW: что нарисовать и какие на ней надписи (коротко). Картинка придёт следом сама. "
                "Не каждый раз — только когда это смешно и к месту.")

    async def draw_job(what: str, reply_to, answer_to) -> None:
        """Фоном рисует обещанное и шлёт картинкой. Не вышло — молча: это шутка, а не задача хозяина."""
        import shutil
        ctx = "\n".join(_line(r, me.id) for r in list(feed)[-8:])
        files: list = []
        try:
            files = await asyncio.wait_for(draw_picture(what, ctx), 480)
            pics = [f for f in files if str(f["name"]).lower().endswith(DRAW_PICS)]
            if not pics:
                log.info("%s: рисунок «%s» — картинка не получилась", title, what[:60])
                return
            async with c.action(entity, "photo"):
                await asyncio.sleep(random.uniform(1, 3))
            m = await c.send_file(entity, str(pics[0]["path"]), reply_to=reply_to)
            record_sent(m, f"[картинка: {what[:150]}]", answer_to=answer_to)
            log.info("%s: нарисовал и отправил «%s»", title, what[:80])
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: рисунок «%s» не вышел: %s", title, what[:60], str(exc)[:120] or type(exc).__name__)
        finally:
            for f in files:
                d = Path(f["path"]).parent
                if d.name.startswith("run_"):
                    shutil.rmtree(d, ignore_errors=True)
    assist_times: deque = deque()  # когда работал помощником

    jobs: dict[int, dict] = {}     # человек -> его задача, которая сейчас выполняется
    tasks_done: set = set()        # сообщения-просьбы, которые уже брались в работу
    rules_seen: set = set()        # сообщения, из которых правило уже сохранено

    async def say(text: str, reply_to: int | None, answer_to: int | None = None):
        m = await c.send_message(entity, text[:4000], reply_to=reply_to, parse_mode=None)
        record_sent(m, answer_to=answer_to)
        return m

    async def job_control(event, target: dict, role: str) -> bool:
        """Пока задача идёт: «стоп» — остановить, «ну что там?» — проверить и ответить. True — обработано."""
        sid = target["sender_id"]
        job = jobs.get(sid)
        if not job or job["task"].done():
            return False
        said = (target.get("text") or heard_text(target.get("media", "")) or "").strip()
        elapsed = time.time() - job["started"]
        if TASK_STOP.search(said) and len(said.split()) <= 8:
            job["stopped"] = True
            job["task"].cancel()
            jobs.pop(sid, None)
            log.info("%s: задача остановлена по слову %s (шла %.0f c): %r", title, target["name"], elapsed, job["said"][:80])
            line = await persona_line(role, f"Хозяин велел остановить задачу «{job['said'][:150]}». Ты её остановила и "
                                            "бросила. Скажи ему об этом коротко и послушно.", "Всё, остановила, хозяин")
            await say(line, event.id, event.id)
            return True
        if TASK_ASK.search(said) and len(said.split()) <= 10:
            left = max(job["eta"] - elapsed, 20)
            done = ", ".join(dict.fromkeys(job["steps"])) or "пока только разбираюсь"
            late = " (затянулось дольше, чем думала)" if elapsed > job["eta"] else ""
            log.info("%s: вопрос о задаче: идёт %.0f c, шаги: %s", title, elapsed, done)
            line = await persona_line(
                role, f"Хозяин спрашивает, как там его задача «{job['said'][:150]}». Проверка: задача ещё выполняется, "
                      f"идёт уже {_span(elapsed)}, уже сделано: {done}; осталось примерно {_span(left)}{late}. "
                      "Ответь ему: что ещё делаешь, что уже сделано и сколько осталось.",
                f"Ещё делаю, хозяин: уже {done}, осталось {_span(left)}")
            await say(line, event.id, event.id)
            return True
        return False

    plans_file = DATA / f"plans_{path.stem}.json"

    def plans_load() -> list:
        try:
            return json.loads(plans_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def plans_save(items: list) -> None:
        plans_file.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    def local_fmt(ts: float) -> str:
        return time.strftime("%d.%m %H:%M", time.gmtime(ts + UTC_OFFSET * 3600))

    def chat_tools(by_id: int, by_name: str, posted: list) -> dict:
        async def search_chat_history(query: str = "", author: str = "", limit: int = 25) -> str:
            limit = max(1, min(int(limit or 25), 60))
            a = str(author or "").lstrip("@").lower()
            if query.strip():
                found = ubdb.search(query, chat=chat, limit=limit * (4 if a else 1), any_word=True)
            else:
                found = ubdb.tail(chat, 4000) if a else []
                found = list(reversed(found))
            if a:
                found = [r for r in found if a in (r.get("name") or "").lower()]
            found = found[:limit]
            if not found:
                return "Ничего не нашлось."
            found.sort(key=lambda r: r["id"])
            return "\n".join(f"{r['date'][:10]} {_line(r, me.id)}"[:400] for r in found)

        async def post_message(text: str, reply_to: int = 0) -> str:
            text = SERVICE_LINE.sub("", str(text or "")).strip()
            if not text:
                return "Пустой текст — ничего не отправлено."
            rt = int(reply_to or 0) or None
            if rt and not find_msg(rt):
                rt = None
            m = await c.send_message(entity, text[:4000], reply_to=rt, parse_mode=None)
            record_sent(m, text)
            posted.append(m.id)
            log.info("%s: по поручению %s написал: %r", title, by_name, text[:120])
            return f"Отправлено (сообщение #{m.id})."

        async def schedule_message(text: str, in_minutes: float = 0, at: str = "", repeat_minutes: float = 0,
                                   reply_to: int = 0) -> str:
            items = plans_load()
            if len(items) >= PLANS_MAX:
                return f"Уже {len(items)} планов — больше нельзя, сначала отмени ненужные."
            now = time.time()
            when = None
            if at:
                m = re.fullmatch(r"\s*(?:(\d{4})-(\d\d)-(\d\d)\s+)?(\d{1,2}):(\d\d)\s*", str(at))
                if not m:
                    return "Время не понял: нужно «18:30» или «2026-12-01 09:00»."
                lt = time.gmtime(now + UTC_OFFSET * 3600)
                y, mo, d = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m.group(1) else (lt.tm_year, lt.tm_mon, lt.tm_mday)
                import calendar
                when = calendar.timegm((y, mo, d, int(m.group(4)), int(m.group(5)), 0)) - UTC_OFFSET * 3600
                if not m.group(1) and when <= now:
                    when += 86400   # «в 9:00», а уже позже — значит завтра
            elif in_minutes:
                when = now + float(in_minutes) * 60
            if not when or when <= now:
                return "Нужно время в будущем: через сколько минут или во сколько."
            rep_m = max(0.0, float(repeat_minutes or 0))
            if rep_m and rep_m < 10:
                return "Повторять можно не чаще раза в 10 минут."
            pid = max([p["id"] for p in items] + [0]) + 1
            items.append({"id": pid, "at": when, "every": rep_m * 60, "text": str(text)[:2000],
                          "reply_to": int(reply_to or 0) or None, "by": by_name, "by_id": by_id, "created": now})
            plans_save(items)
            log.info("%s: план #%d от %s на %s%s: %r", title, pid, by_name, local_fmt(when),
                     f", каждые {rep_m:g} мин" if rep_m else "", str(text)[:80])
            return f"План #{pid}: {local_fmt(when)}" + (f", потом каждые {rep_m:g} мин" if rep_m else "") + "."

        async def list_scheduled() -> str:
            items = plans_load()
            return "\n".join(f"#{p['id']} {local_fmt(p['at'])}" + (f" (каждые {p['every'] / 60:g} мин)" if p.get("every") else "")
                             + f" от {p.get('by', '?')}: {p['text'][:120]}" for p in items) or "Планов нет."

        async def cancel_scheduled(plan_id: int) -> str:
            items = plans_load()
            left = [p for p in items if p["id"] != int(plan_id)]
            if len(left) == len(items):
                return "Такого плана нет."
            plans_save(left)
            log.info("%s: план #%s отменён (%s)", title, plan_id, by_name)
            return f"План #{plan_id} отменён."
        async def set_moderation(enabled: bool | None = None, rules: str = "", command: str = "",
                                 commands: dict | None = None, actions: dict | None = None) -> str:
            if enabled is not None:
                mod["on"] = bool(enabled)
            if rules and str(rules).strip():
                mod["rules"] = str(rules).strip()[:400]
            if command and re.fullmatch(r"(?i)\s*(варн|warn|мут|mute|пред)\s*", str(command)):
                mod["cmd"] = str(command).strip().capitalize()
            for key, phrase in (commands if isinstance(commands, dict) else {}).items():
                action = _MOD_WORDS.get(str(key).strip().lower())
                if action and _mod_phrase(phrase):
                    mod["phrases"][action] = _mod_phrase(phrase)
            for kind, action in (actions if isinstance(actions, dict) else {}).items():
                action = str(action or "").strip().lower()
                if kind in MOD_KINDS and action in _MOD_WORDS:
                    mod["actions"][kind] = _MOD_WORDS[action]
                elif kind in MOD_KINDS:
                    mod["actions"].pop(kind, None)   # default / пусто — общая команда
            mod_save()
            log.info("%s: модерация %s по поручению %s (команда %s; фразы %s; что за что %s; правила: %s)", title,
                     "включена" if mod["on"] else "выключена", by_name, mod["cmd"], mod["phrases"], mod["actions"],
                     mod["rules"][:100])
            plan = "; ".join(f"{label} — «{mod_command_for(kind)}»" for kind, label in MOD_KINDS.items())
            return (("Модерация включена. Правила: " + mod["rules"]
                    + (f". Не больше {MOD_PER_HOUR} в час" if MOD_PER_HOUR else ". Без лимита в час")
                    + (f", одного человека — не чаще раза в {MOD_PERSON_GAP // 3600} ч; " if MOD_PERSON_GAP >= 3600 else
                       ", за каждое нарушение; ")
                    + "админов, хозяина и тех, чьи поручения выполняю, не трогаю.") if mod["on"] else "Модерация выключена.") \
                + f" Что за что отвечаю: {plan}." \
                + ("" if mod["phrases"] else " Своих команд чата не сохранено — это команды бота Iris по умолчанию.")
        async def add_chat_rule(text: str) -> str:
            if len(rules_load(chat)) >= RULES_MAX:
                return "Правил уже слишком много — сначала отмени ненужные."
            return "Правило сохранено." if rules_add(chat, str(text), by_name) else "Такое правило уже есть (или текст пустой)."

        async def list_chat_rules() -> str:
            return "\n".join(f"{i}. {r['text']} (от {r.get('by', '?')})" for i, r in enumerate(rules_load(chat), 1)) or "Правил нет."

        async def remove_chat_rule(number: int) -> str:
            rules = rules_load(chat)
            if not 1 <= int(number) <= len(rules):
                return "Правила с таким номером нет."
            gone = rules.pop(int(number) - 1)
            rules_save(chat, rules)
            log.info("%s: правило отменено (%s): %r", title, by_name, gone["text"][:100])
            return "Правило отменено: " + gone["text"][:150]
        async def repost_messages(ids: list) -> str:
            got = await repost([int(x) for x in (ids or [])][:REPOST_MAX])
            posted.extend(m.id for m in got)
            return f"Переслано: {len(got)}." if got else "Ничего не переслано (нет таких сообщений или сомнительное)."
        fns = {"repost_messages": repost_messages, "add_chat_rule": add_chat_rule, "list_chat_rules": list_chat_rules, "remove_chat_rule": remove_chat_rule,
               "set_moderation": set_moderation, "search_chat_history": search_chat_history, "post_message": post_message,
               "schedule_message": schedule_message, "list_scheduled": list_scheduled, "cancel_scheduled": cancel_scheduled}
        return {k: (CHAT_TOOL_DECL[k], fn) for k, fn in fns.items()}

    async def call_job(uid: int, name: str, text: str, role: str = "", reply_to: int | None = None) -> None:
        """Звонок человеку; не дозвонился — коротко говорит об этом в чате."""
        log.info("%s: звоню %s: %r", title, name, text[:80])
        ok, why = await phone_call(c, uid, text, TTS_VOICE_FEM if role else "")
        if ok:
            log.info("%s: дозвонился до %s и сказал: %r", title, name, text[:80])
            return
        log.info("%s: звонок %s не удался: %s", title, name, why)
        try:
            line = await persona_line(role, f"Ты только что звонила хозяину в Telegram, но не вышло: {why}. Скажи ему "
                                            "об этом одной короткой фразой.", f"Не дозвонилась: {why}")
            await say(line, reply_to)
        except Exception:  # noqa: BLE001
            pass

    async def plans_loop() -> None:
        while True:
            await asyncio.sleep(30)
            items = plans_load()
            if not items:
                continue
            now, fired, retry = time.time(), [], {}
            for p in list(items):
                if p["at"] > now or wipe.busy():   # во время очистки аккаунта план ждёт её конца
                    continue
                try:
                    if topics is not None:
                        TOPIC.set(None)
                    cm = CALL_LINE.match(p["text"])
                    if cm and p.get("by_id") and (p["by_id"] in OWNER_IDS or p["by_id"] in obey_ids):
                        # «CALL: …» в плане — звонок тому, кто его поставил (будильник), а не сообщение в чат
                        spawn(call_job(p["by_id"], p.get("by") or "?", cm.group(1), role_for(p["by_id"], chat) or ""))
                        log.info("%s: план #%s — звонок %s", title, p["id"], p.get("by"))
                        raise StopIteration
                    m = await c.send_message(entity, p["text"][:4000], reply_to=p.get("reply_to"), parse_mode=None)
                    record_sent(m, p["text"])
                    log.info("%s: план #%s выполнен: %r", title, p["id"], p["text"][:80])
                except StopIteration:
                    pass
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s: план #%s не отправился: %s", title, p["id"], str(exc)[:100])
                    # Разовый план при сбое (флуд-лимит, медленный режим, сеть) не теряем: до трёх повторов.
                    if not p.get("every") and p.get("tries", 0) < 3:
                        retry[p["id"]] = (now + 120, p.get("tries", 0) + 1)
                        continue
                fired.append(p["id"])
            if fired or retry:
                # Пока шла отправка, план могли добавить или отменить: правим свежий список по номерам,
                # а не перезаписываем его прочитанным заранее.
                fresh = plans_load()
                for q in list(fresh):
                    if q.get("id") in retry:
                        q["at"], q["tries"] = retry[q["id"]]
                    elif q.get("id") in fired:
                        if q.get("every"):
                            while q["at"] <= now:
                                q["at"] += q["every"]
                        else:
                            fresh.remove(q)
                plans_save(fresh)
    spawn(plans_loop())

    _phrases = style.get("mod_phrases") if isinstance(style.get("mod_phrases"), dict) else {}
    _actions = style.get("mod_actions") if isinstance(style.get("mod_actions"), dict) else {}
    mod = {"on": bool(style.get("moderate")), "rules": str(style.get("mod_rules") or MOD_RULES_DEFAULT),
           "cmd": str(style.get("mod_cmd") or "Варн"),
           "phrases": {k: _mod_phrase(v) for k, v in _phrases.items() if k in MOD_ACTIONS and _mod_phrase(v)},
           "actions": {k: v for k, v in _actions.items() if k in MOD_KINDS and v in MOD_ACTIONS},
           # Кого бот-модератор наказывать отказался («ранг недостаточен», «администратор чата»): id → имя.
           "immune": {int(k): str(v) for k, v in (style.get("mod_immune") or {}).items() if str(k).lstrip("-").isdigit()}
           if isinstance(style.get("mod_immune"), dict) else {}}
    mod_times: deque = deque()
    mod_last: dict = {}
    mod_sent: dict = {}   # id нашей команды модератору → (время, кого наказывали, имя)
    # Должностные лица по сообщениям бота-модератора (список званий, назначения, разжалования) — модерация их не трогает.
    staff_file = DATA / f"mod_staff_{path.stem}.json"
    try:   # сохранённый с прошлого запуска — пока история не перечитана
        staff = modstaff.Staff(json.loads(staff_file.read_text()) if staff_file.exists() else None)
    except (OSError, ValueError):
        staff = modstaff.Staff()
    staff_names: dict = {}        # имя (modstaff.norm) → id тех, кто писал в чат под этим именем
    staff_ready = asyncio.Event()
    staff_lock = asyncio.Lock()   # пересборка и живые события — по очереди, чтобы пересборка не затёрла событие
    staff_upto = [0]              # до какого сообщения учтено при запуске (по базе)
    modlog_file = DATA / f"modlog_{path.stem}.json"

    def mod_save() -> None:
        # Под общей с админкой блокировкой и атомарно. Не прочитавшийся файл не трогаем: раньше вместо него брался {}
        # и запись стирала obey, lore и остальные настройки чата.
        try:
            safefile.update_json(style_file, lambda st: st.update({
                "moderate": mod["on"], "mod_rules": mod["rules"], "mod_cmd": mod["cmd"],
                "mod_phrases": mod["phrases"], "mod_actions": mod["actions"]}), {})
        except safefile.ReadError as exc:
            log.warning("%s: модерация: настройки не сохранены — файл чата не прочитался: %s", title, exc)

    def mod_command_for(kind: str) -> str:
        """Чем ответить на нарушение этого вида: его команда, иначе общая команда модерации."""
        action = mod["actions"].get(kind)
        if action:
            return mod["phrases"].get(action) or MOD_PHRASE_DEFAULT[action]
        return mod["phrases"].get(_MOD_WORDS.get(mod["cmd"].lower(), "")) or mod["cmd"]

    def mod_note() -> str:
        """Для модели: какие команды модератора сохранены в этом чате (или что их надо выяснить)."""
        if not mod["phrases"]:
            return ("\nКоманды модератора для этого чата ещё не сохранены. Прежде чем писать команду или включать "
                    "модерацию, выясни, как их пишут здесь: search_chat_history по «варн», «мут», «бан» — что админы "
                    "пишут ответом на сообщение нарушителя; не ясно — спроси у админа и сохрани через set_moderation.")
        cmds = ", ".join(f"{MOD_ACTION_RU[a]} — «{mod['phrases'][a]}»" if a in mod["phrases"] else
                         f"{MOD_ACTION_RU[a]} — не выяснена (у Iris «{MOD_PHRASE_DEFAULT[a]}»)" for a in MOD_ACTIONS)
        acts = ", ".join(f"{MOD_KINDS[k]} — {MOD_ACTION_RU[a]}" for k, a in mod["actions"].items())
        return (f"\nКоманды модератора в этом чате (пиши их ровно так): {cmds}."
                + (f" Сама модерация отвечает: {acts}; на остальное — «{mod_command_for('')}»." if acts else ""))

    mod_pics: dict = {}   # id файла → (причина, уверенность) или None: один и тот же стикер не проверяем дважды

    async def mod_picture(msg, text: str = "", extra: dict | None = None) \
            -> tuple[tuple[str, float] | None, dict | None]:
        """Плохая картинка, стикер, гифка или видео: порно, расчленёнка, запрещённая символика.
        Видео, гифки, кружки и видеостикеры смотрим целиком (все кадры): первый кадр, из которого Telegram
        делает превью, бывает безобидным. Крупнее USERBOT_MOD_VIDEO_MB или если целиком не вышло — по превью.
        text и extra — лента с подписью и вопросы о самом сообщении (mod_text_questions): они идут тем же запросом, что
        и картинка. Возвращает (нарушение на картинке или None, оценки по вопросам extra или None — тогда текст
        не проверен: картинка уже встречалась, Google отклонил запрос с текстом, ответила запасная модель)."""
        media = msg.photo or msg.document
        if not media or not (msg.photo or msg.sticker or msg.gif or msg.video or msg.video_note
                             or (getattr(msg.file, "mime_type", "") or "").startswith("image/")):
            return None, None
        key = str(getattr(media, "id", "") or msg.id)
        if key in mod_pics:
            return mod_pics[key], None
        extra = extra or {}
        video = await mod_video(msg)
        try:
            data = await asyncio.wait_for(msg.download_media(bytes) if msg.photo else msg.download_media(bytes, thumb=-1), 30)
        except Exception:  # noqa: BLE001
            data = None
        if not data and not video:
            return None, None
        mime = ("image/webp" if data[:4] == b"RIFF" else "image/png" if data[:4] == b"\x89PNG" else "image/jpeg") \
            if data else ""

        async def ask(neutral: str, questions: dict, **media_part) -> dict | None:
            """Картинка или ролик вместе с текстом сообщения. Отказ Google — ещё раз без текста: у фильтра свой список
            слов, и отклонить запрос могли из-за мата в ленте или подписи, а не из-за картинки."""
            got = await gemini_client.decide(text or neutral, {**questions, **extra}, **media_part)
            if got is None and gemini_client.decide_blocked.get() and (text or extra):
                log.info("%s: модерация: #%s Google отклонил вместе с текстом, переспрашиваю про одну картинку",
                         title, msg.id)
                got = await gemini_client.decide(neutral, questions, **media_part)
            return got

        got = None
        if video:
            got = await ask("Видео из группового чата.", mod_pic_questions(video=True),
                            video=video[:2], fps=video[2], timeout=45, tries=2)
            if got is None and gemini_client.decide_blocked.get():
                # Ролик целиком Google отклоняет и без откровенных кадров (так было с обычным кружком), поэтому
                # отказ по видео сам по себе не нарушение: смотрим кадры по одному, как картинки.
                log.info("%s: модерация: ролик #%s Google отклонил целиком, проверяю кадры по одному", title, msg.id)
                got = await mod_frames_decide(video)
            elif got is None:
                log.info("%s: модерация: ролик #%s целиком не проверился, смотрю превью", title, msg.id)
        if got is None and data and not gemini_client.decide_blocked.get():
            got = await ask("Картинка из группового чата.", mod_pic_questions(), image=(data, mime))
        verdict = None
        if got:
            pic = {k: got[k] for k in MOD_PIC_REASON if k in got}   # оценки текста сюда не входят
            why = max(pic, key=pic.get) if pic else ""
            if why and pic[why] >= MOD_SURE:
                verdict = (MOD_PIC_REASON[why], pic[why])
        elif not gemini_client.decide_blocked.get():
            # Быстрая модель недоступна (503, 429, сеть): спрашиваем обычную. Не ответила и она — проверка не
            # состоялась: бросаем MOD_RETRY, сообщение перепроверится позже (и «чистым» не запоминается).
            try:
                if not data:
                    raise ModRetry("быстрая модель недоступна, а превью у ролика нет")
                content = types.Content(role="user", parts=[types.Part.from_bytes(data=data, mime_type=mime),
                                                            types.Part(text="Оцени эту картинку.")])
                cfg = types.GenerateContentConfig(system_instruction=MOD_PIC_PROMPT,
                                                  response_mime_type="application/json", temperature=0)
                response, _ = await _request(CHAT_MODELS, "ub_chat", [content], cfg=cfg, timeout=30)
                if blocked(response) or not response.text:
                    raise ModRetry("обычная модель отказалась смотреть, а быстрая недоступна")
                d = json.loads(response.text)
                kind = str(d.get("kind") or "")
                if d.get("bad") and kind in MOD_PIC_REASON:
                    verdict = (MOD_PIC_REASON[kind], 0.9)
            except ModRetry:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ModRetry(str(exc)[:80] or type(exc).__name__) from None
        elif MOD_SECOND_OPINION:
            # Фильтр Google отказался смотреть. Он отказывает и на бельё, декольте и косплей, а это не нарушение —
            # раньше за такой отказ сразу шёл варн. Теперь второе мнение: модель NVIDIA смотрит сам кадр.
            img = data
            if video:
                tmp = DATA / f"modv_{msg.id}_{time.time_ns()}.mp4"
                try:
                    tmp.write_bytes(video[0])
                    img = await _mid_frame(str(tmp)) or data
                finally:
                    tmp.unlink(missing_ok=True)
            second = await nvidia_mod_picture(img) if img else None
            if second is None:
                log.info("%s: модерация: %s #%s Google не пропустил, второе мнение недоступно — не наказываю",
                         title, "ролик" if video else "картинку", msg.id)
            elif second.get("bad") and second.get("kind") in MOD_PIC_REASON:
                verdict = (("Откровенное видео" if video else "Откровенная картинка") if second["kind"] == "nsfw"
                           else MOD_PIC_REASON[second["kind"]], 0.9)
                log.info("%s: модерация: %s #%s Google не пропустил, NVIDIA подтвердила: %s", title,
                         "ролик" if video else "картинку", msg.id, second["kind"])
            else:
                log.info("%s: модерация: %s #%s Google не пропустил, но NVIDIA нарушения не видит — не наказываю",
                         title, "ролик" if video else "картинку", msg.id)
        else:
            # Быстрая модель отказалась смотреть: «input image violates Google's policy». На деле так она отвечает
            # на эротику и обнажёнку (бельё, эротический косплей), а мемы и обычные фото оценивает. Отказ — нарушение.
            verdict = ("Откровенное видео" if video else "Откровенная картинка", 0.9)
            log.info("%s: модерация: %s #%s фильтр Google счёл недопустимым", title, "ролик" if video else "картинку",
                     msg.id)
        if len(mod_pics) > 3000:
            mod_pics.clear()
        mod_pics[key] = verdict
        return verdict, (got if got and extra and set(extra) <= set(got) else None)

    async def mod_watch(rec: dict, msg=None) -> None:
        """mod_check с повторами: при 503/429 сообщение не остаётся непроверенным."""
        for attempt, pause in enumerate((0,) + MOD_RETRIES):
            if pause:
                await asyncio.sleep(pause)
            try:
                await mod_check(rec, msg)
                if attempt:
                    log.info("%s: модерация: #%s проверено с %d-й попытки", title, rec["id"], attempt + 1)
                return
            except ModRetry as exc:
                log.info("%s: модерация: #%s пока не проверено (%s)%s", title, rec["id"], exc,
                         "" if attempt < len(MOD_RETRIES) else " — попытки кончились")
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: модерация: проверка #%s упала: %s", title, rec["id"], str(exc)[:100])
                return

    async def mod_probe(msg_id: int) -> dict:
        """Проверить одно сообщение по запросу (без наказания): что скажет модерация о его картинке и тексте."""
        m = await c.get_messages(entity, ids=int(msg_id))
        if not m:
            return {"ok": False, "error": "сообщение не найдено (удалено?)"}
        out = {"ok": True, "id": m.id, "text": (m.message or "")[:100], "has_media": bool(m.photo or m.document)}
        if m.photo or m.document:
            media = m.photo or m.document
            mod_pics.pop(str(getattr(media, "id", "") or m.id), None)
            try:
                data = await asyncio.wait_for(m.download_media(bytes) if m.photo else m.download_media(bytes, thumb=-1), 30)
                mime = "image/webp" if data[:4] == b"RIFF" else "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
                got = await gemini_client.decide("Картинка из группового чата.", {
                    "nsfw": "На изображении порнография или откровенная эротика: обнажённые половые органы, женская грудь, "
                            "ягодицы крупным планом, половой акт? (Мемы, купальники, поцелуи, аниме без обнажёнки — нет.)",
                    "gore": "На изображении расчленёнка, трупы, натуралистичная жестокость или издевательство над животными?",
                    "hate": "На изображении нацистская свастика или иная запрещённая экстремистская символика?",
                    "girl": "На изображении девушка или женщина?", "revealing": "Она в откровенной одежде, белье или купальнике?"},
                    image=(data, mime))
                out["scores"] = got and {k: round(v, 2) for k, v in got.items()}
                out["blocked"] = bool(gemini_client.decide_blocked.get())
                out["size"] = len(data)
                video = await mod_video(m)
                if video:
                    got = await gemini_client.decide("Видео из группового чата.", mod_pic_questions(video=True),
                                                     video=video[:2], fps=video[2], timeout=45, tries=2)
                    out["video_scores"] = got and {k: round(v, 2) for k, v in got.items()}
                    out["video_blocked"] = bool(gemini_client.decide_blocked.get())
                    out["video_size"] = len(video[0])
                    if out["video_blocked"]:
                        got = await mod_frames_decide(video)
                        out["frames_scores"] = got and {k: round(v, 2) for k, v in got.items()}
                        out["frames_blocked"] = bool(gemini_client.decide_blocked.get())
            except Exception as exc:  # noqa: BLE001
                out["scores_error"] = str(exc)[:100]
        rec = _record(m, m.sender)
        scores = None
        try:
            if m.photo or m.document:
                # Как в mod_check: картинка, подпись и надписи на ней — одним запросом к модели решений.
                v, scores = await mod_picture(m, mod_prompt(rec), mod_text_questions(mod["rules"], media=True))
                out["verdict"] = list(v) if v else None
            if scores is None and len((m.message or "").strip()) >= 2:
                scores = await quick_decide(mod_prompt(rec), mod_text_questions(mod["rules"]))
                out["text_only"] = True
        except ModRetry as exc:
            out["verdict"] = "не проверено: " + str(exc)
        out["message_scores"] = scores and {k: round(x, 2) for k, x in scores.items()}
        n = mod_msgs(chat, rec.get("sender_id"), rec["id"])
        out["sender_msgs"] = n
        out["need"] = {MOD_TEXT_REASON[k]: round(mod_need(k, n), 2) for k in MOD_TEXT_REASON}
        tv = scores and mod_text_verdict(scores, lambda: mod_newcomer(rec), lambda: n)
        out["text_verdict"] = list(tv) if tv else None
        out["immune"] = rec.get("sender_id") in mod["immune"]
        out["staff"] = staff_has(rec)
        out["chat_admin"] = rec.get("sender_id") in chat_admins
        return out
    MODPROBE[path.stem] = mod_probe

    def mod_prompt(rec: dict) -> str:
        """Текст запроса к модели решений: несколько сообщений ленты перед этим и само сообщение."""
        ctx = "\n".join(_line(r, me.id) for r in [x for x in topic_view(feed) if x["id"] < rec["id"]][-6:])
        return f"Перед этим в чате:\n{ctx}\n\nПоследнее сообщение: {_line(rec, me.id)}"

    def mod_newcomer(rec: dict) -> bool:
        """Одно ли это из первых MOD_NEW_MSGS сообщений человека в этом чате (по базе юзербота)."""
        return bool(MOD_NEW_MSGS) and len(ubdb.recent_by(chat, rec.get("sender_id"), rec["id"], MOD_NEW_MSGS)) \
            < MOD_NEW_MSGS

    def mod_trusted_source(msg) -> str:
        """Пересланное из канала (или от человека), которому в этом чате доверяют: id или @ник источника
        из style_<чат>.json → "mod_trusted". Пусто — сообщение не оттуда."""
        fwd = getattr(msg, "fwd_from", None) if msg is not None else None
        if not fwd:
            return ""
        try:
            trusted = {str(x).lower().lstrip("@") for x in (json.loads((DATA / f"style_{chat}.json").read_text(
                encoding="utf-8")).get("mod_trusted") or [])}
        except (OSError, ValueError):
            trusted = set()
        if not trusted:
            return ""
        try:
            pid = str(_tl_peer_id(fwd.from_id)) if getattr(fwd, "from_id", None) else ""
        except Exception:  # noqa: BLE001
            pid = ""
        name = str(getattr(fwd, "from_name", "") or "").lower()
        if pid and pid in trusted:
            return pid
        if name and name in trusted:
            return name
        return ""

    async def mod_check(rec: dict, msg=None) -> None:
        """Модерация: явное нарушение — ответ командой модератора (её исполняет Iris). Своих и админов не трогает.
        Картинку, стикер, гифку или видео модель решений смотрит одним запросом с подписью и лентой: надписи на картинке
        она читает сама. Сообщение без картинки (и подпись к уже проверенной картинке) — отдельным запросом по тексту."""
        sid = rec.get("sender_id")
        text = (rec.get("text") or "").strip()
        if mod["on"]:
            admins_start()
        if not mod["on"] or not sid or sid == me.id or is_bot(rec, by_name=False) \
                or sid in OWNER_IDS or sid in obey_ids or sid in listen_ids or sid in chat_admins \
                or sid in mod["immune"] or staff_has(rec):
            return
        now = time.time()
        while mod_times and now - mod_times[0] > 3600:
            mod_times.popleft()
        if now - mod_last.get(sid, 0) < MOD_PERSON_GAP or (MOD_PER_HOUR and len(mod_times) >= MOD_PER_HOUR):
            return   # наказать всё равно нельзя (MOD_PER_HOUR=0 — без лимита)
        got = None
        src = mod_trusted_source(msg)
        if src:
            # Переслано из доверенного канала (style_<чат>.json → "mod_trusted"): его посты в этом чате заранее
            # разрешены — ни картинку, ни подпись не проверяем.
            log.info("%s: модерация: #%s переслано из доверенного %s — не проверяю", title, rec.get("id"), src)
            return
        if msg is not None and (msg.photo or msg.document):
            pic, got = await mod_picture(msg, mod_prompt(rec), mod_text_questions(mod["rules"], media=True))
            if pic:
                if not (time.time() - mod_last.get(sid, 0) < MOD_PERSON_GAP or (MOD_PER_HOUR and len(mod_times) >= MOD_PER_HOUR)):
                    await mod_punish(rec, pic[0], pic[1], rec.get("media") or "[картинка]")
                return
        if got is None:
            if len(text) < 2:
                return
            got = await quick_decide(mod_prompt(rec), mod_text_questions(mod["rules"]))
            if got is None and not gemini_client.decide_blocked.get():
                raise ModRetry("быстрая модель недоступна")
            if not got:
                return
        msgs: list[int] = []   # сообщения человека считаем один раз и только если дошло до порога по опыту

        def count() -> int:
            if not msgs:
                msgs.append(mod_msgs(chat, sid, rec["id"]))
            return msgs[0]
        verdict = mod_text_verdict(got, lambda: mod_newcomer(rec), count)
        if not verdict:
            if msgs:
                why = max(MOD_VET_KINDS, key=lambda k: got.get(k, 0))
                bad_need, kind_need = mod_bars(why, msgs[0])
                log.info("%s: модерация: #%s от %s не наказываю — у него %d сообщений в чате, за «%s» нужно: "
                         "серьёзность %.2f и %.2f по виду, а модель: %.2f и %.2f", title, rec["id"], rec.get("name"),
                         msgs[0], MOD_TEXT_REASON[why], bad_need, kind_need, got.get("bad", 0), got.get(why, 0))
            return
        if got.get("bad", 0) < MOD_SURE:
            log.info("%s: модерация: #%s — новичок с рекламой (%.2f), серьёзность не спрашиваю", title, rec["id"],
                     got["spam"])
        # Лимиты ещё раз, уже после долгих проверок картинки и текста: первая проверка стоит до них,
        # и пачка сообщений одного человека проходила её вся разом — выходило несколько наказаний подряд.
        if time.time() - mod_last.get(sid, 0) < MOD_PERSON_GAP or (MOD_PER_HOUR and len(mod_times) >= MOD_PER_HOUR):
            return
        await mod_punish(rec, verdict[0], verdict[1], " ".join(filter(None, [rec.get("media"), text])))

    async def mod_punish(rec: dict, reason: str, score: float, text: str) -> None:
        if wipe.busy():   # идёт очистка аккаунта — новых сообщений в чат не пишем
            return
        sid, now = rec.get("sender_id"), time.time()
        got = {"bad": score}
        mod_last[sid] = now
        mod_times.append(now)
        cmd = mod_command_for(MOD_REASON_KIND.get(reason, ""))
        line = cmd.replace("{причина}", reason) if "{причина}" in cmd else f"{cmd}\n{reason}"
        try:
            m = await c.send_message(entity, line, reply_to=rec["id"], parse_mode=None)
            record_sent(m, line.replace("\n", " "))
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: модерация: команду не отправил: %s", title, str(exc)[:100])
            return
        mod_sent[m.id] = (now, sid, rec.get("name") or "")
        for k in [k for k, v in mod_sent.items() if now - v[0] > 3600]:
            del mod_sent[k]
        log.info("%s: модерация: %s → %s за #%s (%s, %.2f): %r", title, cmd, rec.get("name"), rec["id"], reason,
                 got["bad"], text[:100])
        try:
            items = json.loads(modlog_file.read_text()) if modlog_file.exists() else []
        except (OSError, ValueError):
            items = []
        items = (items + [{"t": int(now), "who": rec.get("name"), "id": sid, "msg": rec["id"], "why": reason,
                           "score": round(got["bad"], 2), "text": text[:200], "cmd": cmd}])[-200:]
        modlog_file.write_text(json.dumps(items, ensure_ascii=False))

    def mod_refused(rec: dict) -> None:
        """Бот-модератор ответил на нашу команду, что этого человека наказать нельзя (он модератор не ниже нас или
        админ чата) — запоминаем и больше его не наказываем. Отказ без ответа на нашу команду не засчитываем: Iris
        так пишет и после своих игр, и тогда он не про нашего нарушителя."""
        if not rec.get("reply_to") or not MOD_REFUSED.search(rec.get("text") or ""):
            return
        ours = mod_sent.pop(rec["reply_to"], None)
        if not ours or not ours[1] or ours[1] in mod["immune"]:
            return
        mod["immune"][ours[1]] = ours[2]
        log.info("%s: модерация: %s отказался наказывать %s (%r) — больше его не трогаю", title, rec.get("name"),
                 ours[2], (rec.get("text") or "")[:80])
        def remember(st):
            # Дописываем только его: убранного в админке (бот ещё не перезапустился) не возвращаем.
            disk = st.get("mod_immune") if isinstance(st.get("mod_immune"), dict) else {}
            disk[str(ours[1])] = ours[2]
            st["mod_immune"] = disk
        try:   # под общей с админкой блокировкой; битый файл не перезаписываем пустым
            safefile.update_json(style_file, remember, {})
        except (OSError, safefile.ReadError) as exc:
            log.warning("%s: модерация: не запомнил на диске: %s", title, exc)

    def staff_seen(rec: dict) -> None:
        """Имя автора — для поиска должностных лиц по имени из списка званий."""
        if rec.get("sender_id") and rec.get("name") and not is_bot(rec):
            staff_names.setdefault(modstaff.norm(rec["name"]), set()).add(rec["sender_id"])

    def staff_bot(rec: dict) -> bool:
        """Сообщения о званиях принимаем только от Iris: настоящего бота по отметке Telegram, а не по нику в имени —
        иначе список подделал бы кто угодно с «bot)» в конце имени."""
        return rec.get("sender_id") in BOT_IDS and "iris" in str(rec.get("name") or "").lower()

    def staff_has(rec: dict) -> bool:
        return staff.has(rec.get("sender_id"))

    def staff_resolve(name: str):
        ids = staff_names.get(modstaff.norm(name)) or set()
        return next(iter(ids)) if len(ids) == 1 else None

    def staff_save() -> None:
        try:
            staff_file.write_text(json.dumps(staff.to_json(), ensure_ascii=False))
        except OSError as exc:
            log.warning("%s: должностных лиц не сохранил: %s", title, exc)

    async def staff_load() -> None:
        """При запуске: имена писавших и все сообщения бота-модератора о званиях из истории — по порядку."""
        async with staff_lock:
            await staff_load_locked()

    async def staff_load_locked() -> None:
        try:
            for sid, name in await asyncio.to_thread(ubdb.sender_names, chat):
                staff_seen({"sender_id": sid, "name": name})
            rows = [r for r in await asyncio.to_thread(ubdb.staff_msgs, chat) if staff_bot(r)]
            last = max((i for i, r in enumerate(rows) if modstaff.parse_list(r["text"])), default=None)
            seq = rows[last:] if last is not None else []
            fresh: dict = {}
            if seq and seq[0]["id"] > staff.base:   # в истории список новее того, с которого собрано
                ids = [seq[0]["id"]] + [r["id"] for r in seq[1:]][-999:]
                try:
                    fresh = {m.id: m for m in await c.get_messages(entity, ids=ids) if m}
                except Exception as exc:  # noqa: BLE001
                    log.info("%s: список званий из Telegram не перечитал: %s", title, str(exc)[:80])
            if seq and seq[0]["id"] > staff.base:
                # Список званий — полный снимок: собираем заново с последнего списка, события до него не важны.
                # Список и события после него — ещё раз из Telegram, со ссылками на людей: так id точные. Что не
                # перечиталось (сбой, удалено, больше 1000), учитываем по истории, без ссылок.
                rebuilt = modstaff.Staff()
                for r in seq:
                    rebuilt.feed(r, find_msg, staff_resolve, _mention_ids(fresh[r["id"]]) if r["id"] in fresh else None)
                staff.people, staff.names, staff.upto, staff.base = (rebuilt.people, rebuilt.names, rebuilt.upto,
                                                                     rebuilt.base)
            else:
                # Списка в истории нет, или сохранённое собрано с этого же списка (с точными id по ссылкам из
                # Telegram) — к сохранённому добавляем только новые события, не угадывая людей по именам заново.
                for r in rows:
                    if r["id"] > staff.upto:
                        staff.feed(r, find_msg, staff_resolve)
            if rows:
                staff_upto[0] = max(staff_upto[0], rows[-1]["id"])
            staff_save()
            if len(staff):
                log.info("%s: должностных лиц по истории бота-модератора: %d (по id %d) — модерация их не трогает",
                         title, len(staff), len(staff.people))
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: должностных лиц по истории не собрал: %s", title, str(exc)[:120])
        finally:
            staff_ready.set()

    async def staff_event(rec: dict, links=None) -> None:
        """Сообщение бота-модератора о званиях — обновить список. links — ссылки на людей в нём (_mention_ids)."""
        if not staff_bot(rec) or not (modstaff.parse_list(rec.get("text")) or modstaff.parse_event(rec.get("text"))):
            return
        await staff_ready.wait()
        async with staff_lock:
            if rec["id"] <= staff_upto[0]:
                return   # уже учтено при запуске
            note = staff.feed(rec, find_msg, staff_resolve, links)
            staff_upto[0] = max(staff_upto[0], rec["id"])
            if note:
                log.info("%s: должностные лица: %s (всего %d)", title, note, len(staff))
                staff_save()
    spawn(staff_load())

    async def staff_after_backfill() -> None:
        """Старая история докачалась (в ней может быть список званий) — пересобираем по ней."""
        await _history_done(chat).wait()
        await staff_load()
    spawn(staff_after_backfill())

    event_times: deque = deque()

    async def duel_event(rec: dict, msg) -> None:
        """Дуэли Iris: вызов принимаем, в свой черёд стреляем — командой, отдельным сообщением и сразу
        (на ход даётся 2 минуты). Раньше бот ходил, только когда его спрашивали «что делаешь?»."""
        text = rec["text"].replace("\u206c", "")
        names = [n for n in dict.fromkeys([ME.get("name") or ""] + [x.get("name", "") for x in ME["past"]]) if n]
        mine = lambda part: any(n.lower() in part.lower() for n in names)  # noqa: E731
        cmd = ""
        m = re.search(r"^(.*?),\s*минуточку внимания.*?вызывает Вас на дуэль", text, re.S | re.I)
        if m and mine(m.group(1)):
            cmd = "Дуэль да"
        m = re.search(r"(?:Право первого выстрела предоставляется|Теперь черёд)\s+(.+?)(?:\s+делать выстрел|\n|$)", text, re.I)
        if m and mine(m.group(1)):
            cmd = "Выстрел"
        if not cmd:
            return
        key = (cmd, msg.id)
        if key in duel_done:
            return
        duel_done.append(key)
        await asyncio.sleep(random.uniform(2.5, 6))
        try:
            sent = await c.send_message(entity, cmd, reply_to=msg.id, parse_mode=None)
            record_sent(sent)
            log.info("%s: дуэль — %r в ответ на #%s", title, cmd, msg.id)
        except Exception as exc:  # noqa: BLE001
            log.info("%s: дуэль — команда %r не ушла: %s", title, cmd, str(exc)[:80])

    duel_done: deque = deque(maxlen=50)

    async def rule_event(rec: dict) -> None:
        """Сообщение бота-модератора как событие: если какое-то правило чата требует на него отреагировать — делает."""
        if wipe.busy():
            return
        try:
            rules = rules_load(chat)
            now = time.time()
            while event_times and now - event_times[0] > 3600:
                event_times.popleft()
            if not rules or len(event_times) >= 10:   # не больше 10 реакций в час: защита от петли с ботом
                return
            event = rec["text"][:600]
            got = await quick_decide(f"Событие в чате — сообщение бота-модератора «{rec.get('name')}»:\n{event}", {
                f"r{i}": (f"Правило: «{r['text'][:300]}». Это правило требует что-то сделать в ответ именно на такое "
                          "событие (а не на чью-то просьбу или обычное сообщение)?") for i, r in enumerate(rules)})
            if not got:
                return
            best = max(range(len(rules)), key=lambda i: got.get(f"r{i}", 0))
            if got.get(f"r{best}", 0) < 0.85:
                return
            rule = rules[best]["text"]
            log.info("%s: событие от %s запускает правило %d (%.2f): %r", title, rec.get("name"), best + 1,
                     got[f"r{best}"], event[:80])
            reason = (f"Сработало постоянное правило этого чата: «{rule}». Событие — сообщение #{rec['id']} от "
                      f"бота-модератора {rec.get('name')}: «{event}». Сделай ровно то, что требует правило: напиши "
                      "команду для бота-модератора одной строкой и без лишних слов (например «Разбан» или «Снять варн»). "
                      "Команда должна попасть на нужного человека: последней строкой добавь `TO: #номер` — номер "
                      "последнего сообщения ЭТОГО человека из ленты; если его сообщений в ленте нет — вместо этого допиши "
                      "в команду его @ник, если он есть в событии. Если правило к этому событию на самом деле не "
                      "относится — ответь одним словом SKIP.")
            answer = await ask(feed, me.id, reason, "", "", "", "")
            answer, _m = split_mood(answer)
            to_id = None
            m_to = TO_LINE.search(answer)
            if m_to:
                answer = TO_LINE.sub("", answer).strip()
                cand = find_msg(int(m_to.group(1))) if m_to.group(1).isdigit() else None
                if cand and cand.get("sender_id") != me.id and not is_bot(cand):
                    to_id = cand["id"]
            text = SERVICE_LINE.sub("", answer).strip()
            if not text or text.upper().startswith("SKIP") or len(text) > 200:
                log.info("%s: по правилу %d на событие отвечать нечем (%r)", title, best + 1, text[:60])
                return
            event_times.append(now)
            m = await c.send_message(entity, text, reply_to=to_id, parse_mode=None)
            record_sent(m, text)
            log.info("%s: по правилу %d на событие написал %r (ответом на #%s)", title, best + 1, text[:80], to_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: правило на событие не выполнено: %s", title, str(exc)[:120] or type(exc).__name__)

    async def owner_check(msg) -> None:
        """Исходящее сообщение: если его отправил не бот, значит, владелец ответил сам."""
        await asyncio.sleep(3)   # событие о своём сообщении приходит раньше, чем бот узнаёт id отправленного
        if msg.id in own_ids or getattr(msg, "via_bot_id", None):
            return
        owner_last[0] = time.time()
        if msg.reply_to_msg_id:
            owner_answered.add(msg.reply_to_msg_id)
        log.info("%s: владелец написал сам (#%s%s) — на это бот второй раз не отвечает", title, msg.id,
                 f", ответ на #{msg.reply_to_msg_id}" if msg.reply_to_msg_id else "")

    def owner_took(event, direct: bool, started: float) -> bool:
        """Владелец уже ответил сам: на это сообщение — цитатой, или написал в чат после него (без цитаты)."""
        eid = getattr(event, "id", None)
        if eid in owner_answered:
            return True
        if not owner_last[0]:
            return False
        if direct:
            r = find_msg(eid)
            try:
                when = datetime.fromisoformat(r["date"]).timestamp() if r else started
            except (KeyError, ValueError):
                when = started
            return owner_last[0] > when
        return owner_last[0] > started

    people_cache: dict = {"at": 0.0, "list": []}

    def chat_people() -> list:
        """(id, имя) участников этого чата по базе — раз в 10 минут."""
        if time.time() - people_cache["at"] > 600:
            try:
                people_cache["list"] = [(r[0], r[1] or "") for r in ubdb.db().execute(
                    "SELECT sender_id, MAX(name) FROM messages WHERE chat = ? AND sender_id IS NOT NULL "
                    "GROUP BY sender_id ORDER BY COUNT(*) DESC LIMIT 400", (chat,)).fetchall()]
                people_cache["at"] = time.time()
            except Exception:  # noqa: BLE001
                pass
        return people_cache["list"]

    async def retarget(text: str, msg_id: int) -> dict | None:
        """Кому на самом деле адресован черновик: если не автору msg_id, а другому недавнему собеседнику —
        его последнее сообщение. None — оставить как есть (или классификатор не ответил)."""
        cur = find_msg(msg_id)
        rows = [r for r in list(topic_view(feed))[-14:]]
        if not cur or cur.get("sender_id") == me.id:
            return None
        last: dict = {}
        for r in rows:
            if r.get("sender_id") and r["sender_id"] != me.id and not is_bot(r):
                last[r["sender_id"]] = r
        last.setdefault(cur["sender_id"], cur)
        if len(last) < 2:
            return None
        sids = [cur["sender_id"]] + [x for x in reversed(list(last)) if x != cur["sender_id"]][:3]
        q = {f"p{i}": (f"Черновик следующей реплики «Я» обращён именно к участнику «{last[x]['name']}»: отвечает на его "
                       "слова, говорит с ним на «ты»? «Нет» — если он обращён к другому участнику, а этого лишь упоминает.")
             for i, x in enumerate(sids)}
        # Кого «Я» зовёт хозяином: без этого «…хозяин мур» классификатор приписывал последнему написавшему.
        masters = [last[x]["name"] for x in sids if x in obey_ids]
        note = (f"\n\n«Хозяин», «господин» в репликах «Я» — это {', '.join(masters)}." if masters else "")
        got = await quick_decide("Лента чата:\n" + "\n".join(_line(r, me.id) for r in rows)[-3000:] + note
                                 + f"\n\nЧерновик следующей реплики «Я»:\n{text}", q)
        if not got:
            return None
        best = max(range(len(sids)), key=lambda i: got.get(f"p{i}", 0))
        log.info("%s: кому адресован черновик: %s", title,
                 ", ".join(f"{last[x]['name'][:20]} {got.get(f'p{i}', 0):.2f}" for i, x in enumerate(sids)))
        if best and got.get(f"p{best}", 0) >= 0.8 and got.get("p0", 0) <= 0.2:
            return last[sids[best]]
        return None

    def repost_hint(target: dict, asked: bool) -> str:
        """Чем можно поделиться: сообщения с медиа из истории чата (сначала — этого человека). Всегда — подсказка про
        REPOST для того, что видно в ленте; полный список — когда просят что-то прислать или показать."""
        note = (("\n\nТебя ПРОСЯТ прислать что-то из чата. Если в списке ниже есть подходящее — перешли (REPOST) прямо в "
                 "этом ответе, можно с короткой репликой в своей манере. Если подходящего нет — скажи прямо, что такого не "
                 "нашла/не нашёл. Не обещай «ищу», «щас найду»: искать потом ты не будешь." if asked else "") +
                "\n\n«Пришли», «скинь», «покажи», «перешли» — для тебя одно и то же: переслать. Переслать в чат то, что уже было в этом чате (фото, видео, стикер, гифку, голосовое, текст — хоть "
                "своё, хоть чужое), можно строкой `REPOST: #номер` (до 5 номеров через пробел): уйдёт копией, без «переслано "
                "от». Номера — из ленты или из списка ниже. Не придумывай номера." if asked else
                "\n\nПереслать в чат то, что тут уже было (фото, гифку, стикер, голосовое, чьё-то сообщение), можно строкой "
                "`REPOST: #номер` — номер из ленты или из списка ниже. Только к месту и нечасто; номера не придумывай.")
        # Вся история, а не только последние дни: медиа этого человека за всё время, найденное по словам просьбы
        # (описания картинок лежат в базе вместе с текстом) и немного свежего от остальных.
        sid = target.get("sender_id")
        rows: dict = {}
        if not asked:
            try:
                words = [w for w in re.findall(r"[^\W\d_]{4,}", (target.get("text") or "").lower()) if w[:5] not in common][:6]
                if words:
                    for x in ubdb.search(" ".join(words), chat=chat, limit=40, any_word=True):
                        if x.get("media") and len(rows) < 2:
                            rows.setdefault(x["id"], x)
                for x in reversed(ubdb.tail(chat, 300)):
                    # без описания («[гифка]») и «размытый скриншот» модели ни о чём не говорят
                    if x.get("media") and len(rows) < 5 and ":" in x["media"] and "размыт" not in x["media"]:
                        rows.setdefault(x["id"], x)
            except Exception:  # noqa: BLE001
                return note
            rows = sorted((r for r in rows.values() if r.get("sender_id") and not is_bot(r)), key=lambda r: r["id"])
            return note + ("\nЧто есть в истории чата:\n" + "\n".join(
                f"{r['date'][:10]} {_line(r, me.id)}"[:140] for r in rows) if rows else "")
        try:
            cur = ubdb.db().execute(
                "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? AND sender_id = ? "
                "AND media != '' ORDER BY id DESC LIMIT 15", (chat, sid))
            for x in cur.fetchall():
                rows[x[0]] = ubdb._row(x)
            words = [w for w in re.findall(r"[^\W\d_]{4,}", (target.get("text") or "").lower())
                     if not re.fullmatch(_RP_VERB + "|" + _RP_WHAT, w) and w[:5] not in common][:6]
            if words:
                for x in ubdb.search(" ".join(words), chat=chat, limit=60, any_word=True):
                    if x.get("media") and len(rows) < 40:
                        rows.setdefault(x["id"], x)
            # Просят «фотку Мистики», «фотку беззаботного» — медиа тех, кого назвали (по имени, нику, нику латиницей).
            said_stems = {w[:5] for w in re.findall(r"[^\W\d_]{4,}", _cyr((target.get("text") or "").lower()))}
            for pid, pname in chat_people():
                if pid == sid or not (said_stems & {w[:5] for w in re.findall(r"[^\W\d_]{4,}", _cyr(pname.lower()))}):
                    continue
                cur = ubdb.db().execute(
                    "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? AND sender_id = ? "
                    "AND media != '' ORDER BY id DESC LIMIT 12", (chat, pid))
                got_any = False
                for x in cur.fetchall():
                    rows.setdefault(x[0], ubdb._row(x))
                    got_any = True
                if not got_any:
                    note += f"\n(От {pname} в этом чате картинок и видео нет.)"
            for x in reversed(ubdb.tail(chat, 400)):
                if x.get("media") and x["sender_id"] != sid and len(rows) < 60:
                    rows.setdefault(x["id"], x)
        except Exception as exc:  # noqa: BLE001
            log.info("%s: список медиа для пересылки не собрался: %s", title, str(exc)[:80])
        rows = sorted((r for r in rows.values() if r.get("sender_id") and not is_bot(r)), key=lambda r: r["id"])
        if not rows:
            return note
        return note + "\nМедиа из истории чата:\n" + "\n".join(f"{r['date'][:10]} {_line(r, me.id)}"[:220] for r in rows)

    async def repost(ids: list, reply_to=None) -> list:
        """Пересылает сообщения этого чата копией (без автора). Только существующие и не сомнительные."""
        ok = []   # отдельного лимита нет: пересылка — обычное сообщение бота, идёт в общий счёт сообщений в час
        for i in ids:
            r = find_msg(i)
            if not r:
                continue
            if lewd_title(f"{r.get('media', '')} {r.get('text', '')}"):
                log.info("%s: #%s не пересылаю — сомнительное", title, i)
                continue
            ok.append(i)
        if not ok:
            return []
        try:
            await asyncio.sleep(random.uniform(1, 3))
            got = await c.forward_messages(entity, ok, from_peer=entity, drop_author=True)
        except Exception as exc:  # noqa: BLE001
            log.info("%s: переслать %s не вышло: %s", title, ok, str(exc)[:100])
            return []
        got = got if isinstance(got, list) else [got]
        for m in got:
            if m:
                orig = find_msg(ok[got.index(m)]) if got.index(m) < len(ok) else None
                record_sent(m, (orig or {}).get("media") or "")
        log.info("%s: переслал копией %s", title, ok)
        return [m for m in got if m]

    def complies(sender_id) -> bool:
        return sender_id not in obey_ids and (sender_id in listen_ids or (listen_admins and sender_id in chat_admins))

    async def assist(event, target: dict, role: str) -> bool:
        """Задача от «хозяина»: полный ответ с инструментами — в фоне, чат при этом не блокируется.
        True — сообщение обработано (задача запущена или дан служебный ответ)."""
        if await job_control(event, target, role):
            return True
        sid = target["sender_id"]
        now = time.time()
        while assist_times and now - assist_times[0] > 3600:
            assist_times.popleft()
        if ASSIST_PER_HOUR and len(assist_times) >= ASSIST_PER_HOUR:  # 0 — без лимита
            return False
        said = target.get("text") or heard_text(target.get("media", "")) or target.get("media", "")
        ctx = "\n".join(_line(r, me.id) for r in list(feed)[-12:])
        if not said:
            return False
        # Сначала быстрый классификатор; обычные модели — только если он не ответил.
        decided = await is_task_quick(said) if TASK_QUICK else None
        if decided is None:
            decided = await wants_tools(said, ctx) if tools_auto else None
        # Решить не удалось (фильтр, сбой) или в чате старый режим — прежний классификатор «задача или болтовня».
        full = can_assist(sid)   # помощник включён этому человеку галочкой (или он хозяин)
        if full:
            task, minutes = decided if decided is not None else await is_task(said, ctx)
            if not task and TASK_FORCE.search(said):  # явную просьбу изготовить что-то не пропускаем
                task, minutes = True, 1.0
        else:
            # Админ чата или «доверенный» без галочки помощника: найти в интернете, написать код, сделать файл
            # ему не положено — только поручения по самому чату (ниже).
            task, minutes = False, 0.0
        ASSIST_FULL.set(full)
        if not task and complies(sid):
            # Админ (или тот, чьи поручения выполняем) даёт поручение — это задача помощника, даже короткое.
            got = await quick_decide(said, {"cmd": "Автор даёт поручение или команду: что-то написать (себе или кому-то), "
                                                  "сделать, найти в истории чата, посчитать, напомнить или запланировать?",
                                            "tools": CMD_TOOLS_Q if full else CMD_CHAT_Q})
            # «Скажи / прикажи / ответь ему» выполняет обычный ответ: он быстрый, в манере и умеет адресовать реплику
            # другому. Помощник — только когда нужны инструменты (история, отложенные сообщения, модерация, файлы).
            if got and got.get("cmd", 0) >= 0.8 and got.get("tools", 0) >= 0.5:
                task, minutes = True, 0.5
                log.info("%s: поручение от %s (%.2f, инструменты %.2f) — как задача помощника", title, target["name"],
                         got["cmd"], got.get("tools", 0))
            elif got and got.get("cmd", 0) >= 0.8:
                log.info("%s: поручение от %s (%.2f) — хватит реплики, отвечаю как обычно", title, target["name"], got["cmd"])
        if VIDEO_WORD.search(said) and task:
            minutes = max(minutes, 2.0)
        if not task and full and len(said.split()) <= 5 and (TASK_AGAIN.search(said) or TASK_ASK.search(said)):
            # Подтверждение или «ну что там?», а задачи в работе нет: ищем его недавнюю явную просьбу,
            # которая не была выполнена (не запустилась, слетела при перезапуске, отклонена фильтром).
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
            old = next((r for r in reversed(ubdb.by_sender(chat, sid, 30))
                        if r["date"] >= cutoff and r["id"] not in tasks_done and TASK_FORCE.search(r["text"] or "")), None)
            if old:
                log.info("%s: «%s» — беру в работу невыполненную просьбу #%s: %r", title, said[:30], old["id"], old["text"][:100])
                said, task, minutes = old["text"], True, 2.0 if VIDEO_WORD.search(old["text"]) else 1.0
                target = {**target, "id": old["id"], "text": old["text"], "reply_to": old.get("reply_to")}
        if not task:
            return False
        running = jobs.get(sid)
        if running and not running["task"].done():
            line = await persona_line(role, f"Хозяин дал новую задачу, а ты ещё делаешь прошлую («{running['said'][:120]}»). "
                                            "Скажи, что сначала доделаешь её, а если надо бросить — пусть скажет «стоп».",
                                      "Я ещё прошлое доделываю, хозяин, скажи стоп если бросить")
            await say(line, event.id, event.id)
            return True
        assist_times.append(now)
        quoted = find_msg(target.get("reply_to")) if target.get("reply_to") else None
        system = (f"Ты — участник чата «{title}», тебя зовут {ME['name']}. " + (role or "")
                  + ((loosen(OBEY) if loose else OBEY) if HELP_MASTER.get() else
                     COMPLY.format(who="админ этого чата" if sid in chat_admins else "человек, чьи поручения ты выполняешь")
                     if complies(sid) else HELPER) + (LOOSE_NOTE if loose else "") + CHAT_TOOLS_NOTE + mod_note() +
                  ("" if role or "женском роде" in (PERSONA_FILE.read_text(encoding="utf-8") if PERSONA_FILE.exists() else "")
                   else " О себе пиши в мужском роде.") +
                  "\n\nСейчас он дал тебе ЗАДАЧУ. Выполни её полностью и качественно, как сильный помощник: отвечай "
                  "настолько длинно и подробно, насколько нужно для дела — со списками, шагами, кодом, расчётами. "
                  "Пользуйся инструментами, когда они нужны: поиск в интернете и открытие страниц — для фактов и "
                  "свежих данных; run_python — для расчётов, проверки кода, обработки данных; create_file — когда "
                  "результат удобнее отдать файлом (код, таблица, текст на пару страниц); большой текст — эссе, "
                  "рассказ, книгу на много страниц или КБ — только через write_long_text, не кодом из шаблонов. "
                  "Если он просит ВИДЕО (видос, ролик, "
                  "клип): нарисуй анимацию в run_python (PIL, 640x360 или 720x720, 8–20 секунд, сохрани как GIF), при "
                  "желании там же сгенерируй музыку или звуки в WAV (модули wave, numpy), а затем ОБЯЗАТЕЛЬНО вызови "
                  "video_with_sound — он сделает настоящий MP4 со звуком: закадровый голос (voice_text — что ты "
                  "говоришь в ролике своим голосом) и/или твой WAV. Гифку вместо видео не отдавай. Не выдумывай: чего не знаешь — "
                  "найди, не получилось — скажи прямо. Манеру роли оставь лёгкими штрихами (пара слов в начале или "
                  "конце), содержание — точное и по делу. Пиши обычным текстом без markdown-разметки (никаких "
                  "звёздочек и решёток; код — просто строками). Не говори, что ты бот, ИИ, модель или программа, и не "
                  "упоминай инструменты и поиск — просто дай результат.")
        text = ("Лента чата (последние сообщения):\n" + "\n".join(_line(r, me.id) for r in list(feed)[-30:])
                + thread_hint(sid)
                + (f"\n\nОн отвечает на сообщение: {_line(quoted, me.id)}" if quoted else "")
                + f"\n\nЕго задача (сообщение #{target['id']}): {said}")
        tasks_done.add(target["id"])
        job = {"started": now, "eta": minutes * 60, "said": said, "steps": [], "stopped": False, "task": None,
               "posted": []}
        job["task"] = spawn(run_job(job, event.id, target, role, system, soften(text)))
        # Кончилась задача — как угодно: готово, ошибка, «стоп» — стираем «взялась, займёт N минут».
        job["task"].add_done_callback(lambda _t, j=job: spawn(drop_accepted(j)))
        jobs[sid] = job
        log.info("%s: задача от %s — режим помощника (оценка %s): %r", title, target["name"], _span(job["eta"]), said[:120])
        return True

    async def wait_job(work, job: dict):
        """Ждёт ответ помощника: обычно до 10 минут, а пока пишется большой текст — до конца
        (write_long_text пишет до полного готова, у него свой аварийный потолок)."""
        limit = time.time() + 600
        while True:
            done, _ = await asyncio.wait({work}, timeout=15)
            if done:
                return work.result()
            # Срок продлеваем, пока большой текст — последний шаг (он ещё пишется или только что дописан).
            # Раньше хватало одного вызова за задачу: шаг из списка не убирается, и лимит отключался навсегда.
            if job["steps"][-1:] == [TOOL_STEP["write_long_text"]]:
                limit = max(limit, time.time() + 600)   # после книги — обычный запас на ответ
            elif time.time() >= limit:
                work.cancel()
                raise asyncio.TimeoutError("помощник не уложился в 10 минут")

    async def drop_accepted(job: dict) -> None:
        """Задача кончилась — «взялась, займёт N минут» больше не правда: стираем."""
        ids = job.get("accepted") or []
        if not ids:
            return
        try:
            await c.delete_messages(entity, ids)
            log.info("%s: «взялась» удалено (%s)", title, ids)
        except Exception as exc:  # noqa: BLE001
            log.info("%s: «взялась» не удалилось: %s", title, str(exc)[:100])

    async def run_job(job: dict, event_id: int, target: dict, role: str, system: str, text: str) -> None:
        sid = target["sender_id"]
        async def attempt():
            # Заготовка: результат уже есть — «работаем» заданное время и отдаём его.
            prepared = take_prepared(chat, job["said"])
            if prepared:
                delay = float(prepared.get("delay", 300))
                job["eta"] = delay
                log.info("%s: задача по заготовке — отдам %s через %.0f c", title, prepared.get("name"), delay)
                await asyncio.sleep(delay)
                f = Path(prepared["file"])
                return (str(prepared.get("text") or ""),
                        [{"path": f, "name": prepared.get("name") or f.name, "size": f.stat().st_size}], "заготовка")
            # Вложения: из его сообщения с задачей и из того, на которое он ответил.
            in_dir, in_parts, in_note = None, [], ""
            # Управление чатом (модерация, правила, посты, планы) — только тем, чьи поручения он выполняет.
            # Тому, кому он лишь помогает (USERBOT_ASSIST_USERS), — один поиск по истории.
            job_tools = chat_tools(sid, target.get("name") or "?", job["posted"])
            if not (sid in OWNER_IDS or sid in obey_ids or complies(sid)):
                job_tools = {k: v for k, v in job_tools.items() if k == "search_chat_history"}
            try:
                in_dir, in_files, in_parts = await task_inputs(c, entity, [target.get("id"), target.get("reply_to")])
                if in_files:
                    in_note = task_inputs_note(in_files, bool(in_parts))
                    log.info("%s: вложения задачи: %s", title,
                             ", ".join(f"{f['name']} ({_size_str(f['size'])}{', не скачан' if f.get('skipped') else ''})"
                                       for f in in_files))
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: вложения задачи не скачались: %s", title, str(exc)[:150] or type(exc).__name__)
                in_note = "\n\nК задаче было вложение, но скачать его не вышло — скажи ему об этом."
            try:
                try:
                    return await assist_answer(system, text + in_note, job["steps"], TTS_VOICE_FEM if role else "",
                                               inputs=in_dir, parts=in_parts, extra=job_tools)
                except GoogleBlocked:
                    # Скорее всего мешает лента чата, а не сама задача: пробуем с одной задачей, без контекста.
                    log.warning("%s: задачу с контекстом чата отклонил фильтр Google — пробую без контекста", title)
                    return await assist_answer(system, soften(f"Его задача: {job['said']}") + in_note, job["steps"],
                                               TTS_VOICE_FEM if role else "", inputs=in_dir, parts=in_parts,
                                               extra=job_tools)
            finally:
                if in_dir:
                    import shutil
                    shutil.rmtree(in_dir, ignore_errors=True)
        work = asyncio.ensure_future(attempt())
        try:
            # Быстрая задача — просто ответ. Долгая — сначала говорит, что взялась и сколько это займёт.
            done, _ = await asyncio.wait({work}, timeout=8 if job["eta"] > 60 else 40)   # короткое — без «взялась»
            if not done:
                left = max(job["eta"] - (time.time() - job["started"]), 20)
                line = await persona_line(role, f"Хозяин дал задачу: «{job['said'][:200]}». Ты взялась и уже делаешь. Скажи "
                                                f"ему, что задача в работе и займёт примерно {_span(left)}.",
                                          f"Взялась, хозяин, это займёт {_span(left)}")
                if not work.done():
                    accepted = await say(line, event_id, event_id)
                    job.setdefault("accepted", []).append(accepted.id)
            async with c.action(entity, "typing"):
                answer, files, model = await wait_job(work, job)
        except asyncio.CancelledError:
            work.cancel()
            return
        except GoogleBlocked as exc:
            log.warning("%s: задача отклонена фильтром Google (%s)", title, exc)
            if jobs.get(sid) is job:
                jobs.pop(sid, None)
            if filter_notice:
                await say(FILTER_NOTICE, event_id, event_id)
            else:
                await say(await persona_line(role, f"По задаче хозяина «{job['said'][:150]}» ответ не получился. Скажи "
                                                   "честно и предложи переформулировать.", "Не вышло, хозяин, скажи по-другому"),
                          event_id, event_id)
            return
        except Exception as exc:  # noqa: BLE001
            work.cancel()
            log.warning("%s: помощник не справился: %s", title, str(exc)[:150] or type(exc).__name__)
            if jobs.get(sid) is job:
                jobs.pop(sid, None)
            line = await persona_line(role, f"Задачу хозяина «{job['said'][:150]}» выполнить не получилось: что-то "
                                            "сломалось по дороге. Скажи ему об этом честно и предложи попробовать ещё раз.",
                                      "Не получилось, хозяин, что-то сломалось, давай ещё раз")
            await say(line, event_id, event_id)
            return
        if jobs.get(sid) is job:
            jobs.pop(sid, None)
        if job["stopped"]:
            return
        if answer:
            # Стилевой фильтр для задач отключён (см. ASSIST_REVEAL): только прямое признание и разметка.
            answer, leak = assist_clean(answer)
            if leak:
                log.warning("%s: ответ помощника заблокирован (признание: %r): %r", title, leak[:40], answer[:150])
                answer = ""
        if answer and answer.strip().upper().startswith("SKIP"):
            answer = ""
        if not answer and not files and job.get("posted"):
            log.info("%s: поручение выполнено сообщением в чат, без отдельного ответа", title)
            return
        if not answer and not files:
            await say(await persona_line(role, f"По задаче хозяина «{job['said'][:150]}» ответ не получился. Скажи честно "
                                               "и предложи переформулировать.", "Не вышло, хозяин, скажи по-другому"),
                      event_id, event_id)
            return
        log.info("%s: помощник (%s): %d символов, файлов %d, за %.0f c, шаги: %s", title, model, len(answer), len(files),
                 time.time() - job["started"], ", ".join(job["steps"]) or "—")
        reply_to = event_id
        rest = answer
        while rest:
            cut = len(rest) if len(rest) <= 3900 else (rest.rfind("\n", 0, 3900) if rest.rfind("\n", 0, 3900) > 1500 else 3900)
            chunk, rest = rest[:cut].strip(), rest[cut:].strip()
            if chunk:
                await say(chunk, reply_to, event_id)
                reply_to = None
                await asyncio.sleep(random.uniform(0.8, 2))
        for f in files:
            try:
                if str(f["name"]).lower().endswith(".mp4"):
                    dur, w, h = await _probe_media(str(f["path"]))
                    async with c.action(entity, "video"):
                        m = await c.send_file(entity, str(f["path"]), reply_to=reply_to, supports_streaming=True,
                                              attributes=[DocumentAttributeVideo(duration=int(dur), w=w or 640, h=h or 360,
                                                                                 supports_streaming=True),
                                                          DocumentAttributeFilename(f["name"])])
                    record_sent(m, f"[видео: {f['name']}]", answer_to=event_id)
                    continue
                m = await c.send_file(entity, str(f["path"]), reply_to=reply_to, force_document=True,
                                      attributes=[DocumentAttributeFilename(f["name"])])
                record_sent(m, f"[файл: {f['name']}]", answer_to=event_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: файл %s не отправился: %s", title, f.get("name"), str(exc)[:120])
        partners[sid] = time.time()
        answered.setdefault(sid, deque()).append(time.time())
        missed.pop(sid, None)

    async def send_voice(text: str, reply_to, voice: str = ""):
        """Голосовое сообщение: текст озвучивает модель, шлём как обычную «войсу»."""
        async with c.action(entity, "record-audio"):
            made = await tts_ogg(text, voice)
            if not made:
                return None
            path_ogg, seconds = made
            try:
                # Человек наговаривает столько, сколько длится запись (но ждать дольше 12 с незачем).
                await asyncio.sleep(min(seconds, 12))
                return await c.send_file(entity, path_ogg, voice_note=True, reply_to=reply_to,
                                         attributes=[DocumentAttributeAudio(duration=seconds, voice=True)])
            finally:
                Path(path_ogg).unlink(missing_ok=True)

    own_file = DATA / f"last_own_{path.stem}"
    last_own = [float(own_file.read_text()) if own_file.exists() else 0.0]  # когда последний раз начинал свою тему

    def awake() -> bool:
        """Ночью люди спят: сам в чат не пишет (на обращения и вопросы отвечает всегда)."""
        hour = (time.gmtime().tm_hour + UTC_OFFSET) % 24
        if QUIET_FROM <= QUIET_TO:
            return not (QUIET_FROM <= hour < QUIET_TO)
        return not (hour >= QUIET_FROM or hour < QUIET_TO)   # тихие часы через полночь: «с 23 до 7»

    def lively() -> bool:
        """В чате сейчас разговаривают люди: за последние 15 минут писали хотя бы двое.
        В пустой чат, где одни боты, свои реплики и темы выглядят странно."""
        now = time.time()
        who = {r["sender_id"] for r in list(feed)[-25:]
               if r["sender_id"] != me.id and not is_bot(r)
               and now - datetime.fromisoformat(r["date"]).timestamp() < 900}
        return len(who) >= 2

    away_until = [0.0]                  # «отошёл от телефона» до этого времени
    away_backlog: dict[int, list] = {}  # кто писал ему, пока его не было -> сообщения
    backlog_note: dict[int, tuple] = {}  # бэклог, который come_back отдал свежему ответу: (когда, текст)

    def is_away() -> bool:
        return time.time() < away_until[0]

    def maybe_leave(sender_id) -> None:
        """После ответа человеку: с небольшим шансом пропадает из чата, как живой."""
        if AWAY <= 0 and AWAY_HEAT <= 0 or is_away() or role_for(sender_id, chat):
            return
        p = min(AWAY + AWAY_HEAT * max(0, heat(sender_id) - 2), 0.5)
        if random.random() >= p:
            return
        mins = random.uniform(AWAY_MIN, AWAY_MAX)
        away_until[0] = time.time() + mins * 60
        log.info("%s: отошёл на %.0f мин (шанс был %.0f%%)", title, mins, p * 100)
        spawn(come_back(mins * 60))

    async def come_back(wait: float) -> None:
        await asyncio.sleep(wait)
        away_until[0] = 0.0
        if wipe.busy():
            away_backlog.clear()
            return
        now = time.time()
        todo = [(sid, [r for r in recs if now - datetime.fromisoformat(r["date"]).timestamp() < 3600])
                for sid, recs in away_backlog.items()]
        away_backlog.clear()
        todo = [(sid, recs) for sid, recs in todo if recs][-3:]  # не больше трёх человек — остальное уже уехало
        log.info("%s: вернулся, ждали ответа: %d", title, len(todo))
        if time.time() < muted_until[0]:
            return
        if todo:
            await open_chat()
            await asyncio.sleep(random.uniform(3, 10))  # читает, что написали
        for sid, recs in todo:
            recs = sorted(recs, key=lambda r: r["id"])
            last = recs[-1]
            said = "\n".join(f"- {' '.join(filter(None, [r['media'], r['text']]))[:200]}" for r in recs[-5:])
            key = f"direct:{sid}"
            # Пока он отвечал другим (десятки секунд на каждого), этот человек мог написать
            # снова — и на свежее уже готовится ответ. Старым id его не перебиваем, а то,
            # что было в бэклоге, отдаём той задаче: пусть ответит на всё сразу.
            if latest_direct.get(sid, 0) > last["id"]:
                fresh = pending.get(key)
                if fresh and not fresh.done():
                    backlog_note[sid] = (time.time(), said)
                    log.info("%s: %s уже написал снова — бэклог отдаю свежему ответу", title, last["name"])
                else:
                    log.info("%s: %s уже написал снова, и ему ответили — бэклог устарел", title, last["name"])
                continue
            if any(r.get("_explicit") for r in recs):
                reason = (f"ты отходил от телефона и только что вернулся. Пока тебя не было, {last['name']} писал "
                          f"тебе (последнее — сообщение #{last['id']}):\n{said}\nОтветь ему ОДНИМ сообщением на всё "
                          "сразу, по существу того, что он написал. Не извиняйся, не объясняй, где был, и не пиши "
                          "«я вернулся». Если разговор уже неактуален или сказать нечего — SKIP")
                explicit.append(last["id"])
            else:
                # Ни одного явного обращения — только догадки классификатора: не утверждаем,
                # что он писал именно тебе.
                reason = (f"ты отходил от телефона и только что вернулся. Пока тебя не было, {last['name']} писал "
                          f"в чат, возможно тебе (последнее — сообщение #{last['id']}):\n{said}\nПроверь по ленте: "
                          "если это было тебе и ещё к месту — ответь ОДНИМ сообщением на всё сразу. Если он говорил "
                          "с другими, разговор ушёл дальше или сказать нечего — SKIP. Не извиняйся и не объясняй, где был.")
            latest_direct[sid] = max(latest_direct.get(sid, 0), last["id"])
            # Своей задачей под его ключом: новое сообщение человека отменит ответ на бэклог
            # (и ответ пойдёт на новое), а мы не выкинем из pending чужую задачу.
            task = spawn(respond(key, SimpleNamespace(id=last["id"], sender_id=sid, no_series=True), reason,
                                 True, False))
            pending[key] = task
            await asyncio.wait({task})
            await asyncio.sleep(random.uniform(2, 8))

    sound_titles: dict[int, str] = {}   # своё сообщение-звук -> его название (чтобы видеть в ленте, что отправил)
    cmd_times: deque = deque()          # когда выполнялись команды в этом чате
    cmd_last: dict[int, float] = {}     # человек -> когда последний раз командовал

    def cmd_allowed(sender_id: int) -> bool:
        now = time.time()
        while cmd_times and now - cmd_times[0] > 3600:
            cmd_times.popleft()
        if (now < muted_until[0] or wipe.busy() or len(cmd_times) >= CMD_PER_HOUR
                or now - cmd_last.get(sender_id, 0) < CMD_USER_GAP):
            return False
        cmd_times.append(now)
        cmd_last[sender_id] = now
        return True

    async def random_gif(reply_to):
        """Случайная гифка из тех, что слали в этом чате (после проверки моделью)."""
        ids = ubdb.media_ids(chat, "[гифка", 1500)
        random.shuffle(ids)
        for mid in ids[:6]:
            m = await c.get_messages(entity, ids=mid)
            if not m or not m.gif or m.out:
                continue
            ok, why = await media_ok(c, m.document, None, "gif")
            if not ok:
                log.info("%s: гифка #%s не прошла проверку (%s) — беру другую", title, mid, why)
                continue
            async with c.action(entity, "sticker"):
                await asyncio.sleep(random.uniform(1, 2.5))
            return await c.send_file(entity, m.media.document, reply_to=reply_to)
        return None

    async def run_command(kind: str, arg: str, msg, rec: dict) -> None:
        """«<имя> скинь гиф / стикер»: выполняется сразу, без модели."""
        try:
            await open_chat()
            sent_msg = None
            if kind == "gif":
                # С запросом — ищем через @gif, без запроса — случайная из этого чата.
                sent_msg = (await send_gif(c, entity, arg[:60], msg.id) if arg else None) or await random_gif(msg.id)
            elif kind == "sound":
                got = await send_sound(c, entity, arg[:60] or random.choice(["смех", "bruh", "вау", "фейл", "ахаха"]), msg.id)
                sent_msg = got[0] if got else None
                if got:
                    sound_titles[got[0].id] = got[1]
            else:
                emoji = emo_key(arg.split()[0]) if arg else ""
                if emoji not in stickers:
                    pool = [e for e, ids in stickers.items() for _ in ids]  # чаще — ходовые
                    emoji = random.choice(pool) if pool else ""
                sent_msg = await send_sticker(emoji, msg.id) if emoji else None
            if sent_msg:
                record_sent(sent_msg)
                partners[msg.sender_id] = time.time()
                log.info("%s: команда «%s%s» от %s выполнена", title, kind, f" {arg}" if arg else "", rec["name"])
            else:
                log.info("%s: команда «%s» от %s — подходящего не нашлось", title, kind, rec["name"])
        except (ChatWriteForbiddenError, UserBannedInChannelError, ChatRestrictedError,
                ChatAdminRequiredError, ChannelPrivateError) as exc:
            muted_until[0] = time.time() + 3600
            log.warning("%s: писать нельзя (%s) — молчу час", title, type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: команда «%s» не выполнилась: %s", title, kind, str(exc)[:120] or type(exc).__name__)

    async def respond(key: str, event, reason: str, reply: bool, limited: bool = True) -> None:
        if topics is not None:   # отвечаем в той теме, где лежит сообщение, на которое отвечаем
            where = find_msg(getattr(event, "id", None))
            if where:
                TOPIC.set(where.get("topic", GENERAL_TOPIC))
        # «Печатает…» — сразу, как решили отвечать, и всё время, пока думает модель;
        # гаснет сам при выходе (в том числе если модель промолчала).
        if time.time() < muted_until[0] or wipe.busy():   # во время очистки аккаунта бот молчит
            return
        nonlocal last_free
        if key == "react":
            # Реакция — без «печатает…»: человек просто прочитал и ткнул в эмодзи.
            await asyncio.sleep(random.uniform(2, 12))
            try:
                await _respond(key, event, reason, reply, False)
            except Exception as exc:  # noqa: BLE001
                log.info("%s: реакция не вышла: %s", title, str(exc)[:100] or type(exc).__name__)
            return
        away, think = human_delay(time.time() - last_active[0])
        # Пауза «давно не заходил в чат» (до трёх минут) — только для своих реплик. Когда
        # к нему обратились или задали вопрос, ждать нечего: человек видит уведомление сразу.
        if key.startswith(("direct", "help", "voice", "about", "say", "note")):   # say/note — кнопки админки, их ждут
            away, think = 0.0, min(think, 2.0)
        await asyncio.sleep(away)  # «не в чате» — без «печатает…»
        before = last_active[0]
        try:
            async with c.action(entity, "typing"):
                await asyncio.sleep(think)
                await _respond(key, event, reason, reply, limited)
            # Своя реплика не получилась (модель зависла, фильтр забраковал, решил промолчать):
            # раньше попытка всё равно сжигала получасовую паузу, и он молчал часами.
            # Теперь следующая попытка — через 10 минут.
            if key in ("free", "own") and last_active[0] == before:
                last_free = min(last_free, time.time() - cooldown + 600)
                free_file.write_text(str(last_free))
            return
        except (ChatWriteForbiddenError, UserBannedInChannelError, ChatRestrictedError,
                ChatAdminRequiredError, ChannelPrivateError) as exc:
            # Замутили / запретили писать: молчим час, потом пробуем снова.
            muted_until[0] = time.time() + 3600
            log.warning("%s: писать нельзя (%s) — молчу час", title, type(exc).__name__)
        except FloodWaitError as exc:
            muted_until[0] = time.time() + exc.seconds + 5
            log.warning("%s: флуд-лимит Telegram, молчу %d c", title, exc.seconds)
        except SlowModeWaitError as exc:
            log.info("%s: медленный режим, ещё %d c — пропускаю", title, exc.seconds)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — иначе падение задачи тихо теряется
            log.exception("%s: ответ не удался", title)

    async def _respond(key: str, event, reason: str, reply: bool, limited: bool = True) -> None:
        # Паузы — в обёртке respond(); новые сообщения за это время попадут
        # в ленту, ответ будет по свежему контексту.
        pending.pop(key, None)  # дальше не отменяем: на середине отправки нельзя
        async with lock:
            # Лимит в час — только на то, что он пишет по своей инициативе.
            # Ответы людям, которые обратились к нему, не ограничены
            # (ботам — ограничены, иначе два бота заболтают друг друга).
            if limited and not can_send():
                log.info("лимит %d/час — молчу", MAX_PER_HOUR)
                return
            fix = ""
            react = gif = img = ytq = None
            reposts: list = []
            text = ""
            direct = key.startswith(("direct", "voice"))
            as_voice = False
            to_id = None
            to_other = False
            call_text = None
            limit = max_words
            started = time.time()
            _tgt = find_msg(getattr(event, "id", None)) if key not in ("react", "own") else None
            long_now[0] = bool(_tgt) and wants_long(_tgt.get("text") or "")
            if long_now[0]:
                limit = max(limit, LONG_WORDS)
            # Пока ждал очереди, собеседник мог дописать: на новое сообщение уже
            # поставлен свой ответ, а на это тратить три запроса к модели незачем.
            if owner_took(event, direct, started):
                log.info("%s: на #%s владелец уже ответил сам — молчу", title, getattr(event, "id", "?"))
                return
            # Сначала убедиться, что он договорил, и только потом звать модель. Раньше было наоборот: ответ
            # сочинялся сразу, потом бот ждал, пока собеседник допечатает, и выбрасывал готовое — каждый
            # девятый ответ был оплачен зря.
            if WAIT_SERIES and direct and not key.startswith("voice"):
                await asyncio.sleep(SERIES_PAUSE)
                await wait_typing(getattr(event, "sender_id", None), 10)
            if WAIT_SERIES and direct and latest_direct.get(getattr(event, "sender_id", None), event.id) != event.id \
                    and not series_overdue(getattr(event, "sender_id", None)):
                log.info("%s: #%s устарело ещё до ответа — отвечу на следующее", title, event.id)
                return
            # Вопрос по фактам — сначала проверить в интернете, а не отвечать по памяти.
            facts = ""
            target = next((r for r in reversed(feed) if r["id"] == event.id), None)
            # Отвечаем на голосовое или кружок, который ещё не расшифрован (не хозяин и не ответ боту): слушаем
            # сейчас. Не вышло — честно говорим, что не разобрали, а не делаем вид, что слышали.
            unheard = ""
            if target and direct and target.get("media") in ("[голосовое]", "[кружок]"):
                try:
                    vm = await c.get_messages(entity, ids=target["id"])
                    said_v = await asyncio.wait_for(hear(vm), 60) if vm and (vm.voice or vm.video_note) else ""
                except Exception as exc:  # noqa: BLE001
                    said_v = ""
                    log.info("%s: голосовое #%s не расшифровалось: %s", title, target["id"], str(exc)[:100] or type(exc).__name__)
                if said_v:
                    target["media"] = f"[{target['media'].strip('[]')}: «{said_v}»]"
                    try:
                        ubdb.add(chat, target)
                    except Exception:  # noqa: BLE001
                        pass
                    log.info("%s: голосовое #%s от %s: %s", title, target["id"], target.get("name"), said_v[:120])
                else:
                    unheard = ("\n\nЭто голосовое сообщение, и разобрать его не получилось: что в нём сказано, ты НЕ знаешь. "
                               "Не делай вид, что слышала, и не выдумывай содержание — скажи, что не разобрала, и попроси "
                               "написать текстом или записать ещё раз.")
            reason += unheard
            try:
                facts = await lookup(feed, me.id, target) if key not in ("react", "own") else ""
            except Exception as exc:  # noqa: BLE001
                log.warning("поиск не удался: %s", str(exc)[:120])
            # Чат про книгу, а спрашивают про её содержание — достаём куски самой книги.
            lore = ""
            if book and target and (direct or key.startswith("help")):
                said = target.get("text") or heard_text(target.get("media", ""))
                try:
                    about, en = await lore_query(said, book_title, book) if len(said) >= 8 else (False, [])
                    if about:
                        found = await asyncio.wait_for(ublore.search(book, said, en, k=4), 20)
                        lore = ublore.hint(found)
                        log.info("%s: книга: %r → главы %s", title, " | ".join(en)[:80], [f["chapter"] for f in found])
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s: справка по книге не удалась: %s", title, str(exc)[:120] or type(exc).__name__)
            if direct:
                reason += droppable(thread_hint(getattr(event, "sender_id", None)), 2)
                reason += droppable(remember_hint(getattr(event, "sender_id", None)), 1)
                reason += droppable(shared_hint(getattr(event, "sender_id", None), chat, me.id), 1)
                if WAIT_SERIES and not getattr(event, "no_series", False):  # у come_back бэклог уже перечислен
                    reason += droppable(await series_hint(getattr(event, "sender_id", None), event.id), 2)
                ts, earlier = backlog_note.pop(getattr(event, "sender_id", None), (0.0, ""))
                if earlier and time.time() - ts < 300:  # старая заметка уже не про этот разговор
                    reason += ("\n\nЕщё раньше, пока тебя не было в чате, он писал тебе:\n" + earlier
                               + "\nОтветь заодно и на это, если оно ещё к месту.")
            reason += droppable(own_hint(), 2)
            reason += droppable(similar_hint(target), 2)
            # Картинка, гифка или видео, про которые он уже высказывался: отношение то же, что и тогда.
            media_key = None
            try:
                peer = _tl_peer_id(entity)
                media_key = (ubdb.media_ref_get(peer, event.id)
                             or (ubdb.media_ref_get(peer, target["reply_to"]) if target and target.get("reply_to") else None))
                said_before = ubdb.media_opinions(media_key) if media_key else []
                if said_before:
                    times = ubdb.media_seen_times(media_key)
                    reason += ("\n\nЭту же картинку (гифку, видео) ты уже видел" + (f" — она встречалась {times} раз(а)" if times > 1 else "")
                               + ". Вот что ты про неё говорил раньше:\n"
                               + "\n".join(f"- {datetime.fromtimestamp(ts, timezone.utc):%d.%m}: «{txt}»" for ts, _c, txt in said_before)
                               + "\nТвоё отношение к ней осталось тем же: не оценивай её по-новому и не противоречь "
                               "прежним словам. Повторять их дословно не нужно; можешь заметить, что это уже было.")
            except Exception as exc:  # noqa: BLE001
                log.info("%s: память о картинке не прочитана: %s", title, exc)
            if direct:
                reason += droppable(await recall_hint(target), 2)
                # …и то, что было с этим человеком в других чатах и в личке (поиск по смыслу)
                reason += droppable(await person_recall(target.get("sender_id"), target.get("text") or heard_text(
                    target.get("media", "")), chat, me.id), 2)
            # С этим человеком у него особая роль — она важнее и текущей манеры, и общих правил тона.
            role = role_for(target["sender_id"], chat) if target else ""
            obey = bool(target and target["sender_id"] in obey_ids)
            comply = bool(target and not obey and (target["sender_id"] in listen_ids
                                                   or (listen_admins and target["sender_id"] in chat_admins)))
            if role or obey:
                limit = max(limit, round(max_words * 1.7))  # в роли фразы длиннее обычных реплик чата
            if loose:
                role = loosen(role)
            if role or obey:
                reason += ("\n\nОСОБАЯ РОЛЬ для этого собеседника, она важнее манеры, пафоса и общих правил тона "
                           + ("(запрет раскрывать бота остаётся)" if loose else
                              "(запрет раскрывать бота и запрет на оскорбления остаются)") + ":\n" + role
                           + ((loosen(OBEY) if loose else OBEY) if obey else ROLE_LIMITS))
            if loose:
                reason += LOOSE_NOTE
            if yt_ok:
                while yt_times and time.time() - yt_times[0] > 3600:
                    yt_times.popleft()
                if len(yt_times) < YT_PER_HOUR:
                    reason += YT_NOTE
            if CALLS_ON and direct and target and (obey or target["sender_id"] in OWNER_IDS) \
                    and CALL_WORDS.search(target.get("text") or ""):
                reason += CALL_NOTE
            if comply and direct:
                reason += COMPLY.format(who="админ этого чата" if target["sender_id"] in chat_admins
                                        else "человек, чьи поручения ты выполняешь")
            if (role or obey or comply) and direct:
                said_t = target.get("text") or ""
                rep_to = find_msg(target.get("reply_to")) if target.get("reply_to") else None
                if RELAY_CMD.search(strip_call(said_t)) or "@" in said_t or CMD_WORDS.search(said_t) \
                        or (rep_to and rep_to.get("sender_id") != me.id):
                    reason += TO_NOTE
                if CMD_WORDS.search(said_t) or any(CMD_WORDS.search(r["text"]) for r in rules_load(chat)):
                    reason += CMD_NOTE
            # Отметить кого-то через @ можно по просьбе хозяина и тех, чьи поручения бот выполняет (админы чата и т. п.).
            pings_ok = obey or comply or PINGS_ALL or (PINGS_OWNER and bool(target and target["sender_id"] in OWNER_IDS))
            if pings_ok and not obey and direct:
                reason += PING_NOTE
            # Хозяин задаёт, отменяет или спрашивает правила чата — сохраняем сами, не полагаясь на память модели.
            if obey and direct and target.get("text"):
                said_r = target["text"].strip()
                m_set = RULE_SET.match(said_r) or RULE_MEMO.match(said_r)
                m_drop = RULE_DROP.match(said_r)
                if m_drop:
                    rules = rules_load(chat)
                    if m_drop.group(2) and 1 <= int(m_drop.group(2)) <= len(rules):
                        gone = rules.pop(int(m_drop.group(2)) - 1)
                        rules_save(chat, rules)
                        reason += f"\n\nОн велел забыть правило — ты его удалила: «{gone['text'][:150]}». Подтверди коротко."
                    elif m_drop.group(1):
                        rules_save(chat, [])
                        reason += f"\n\nОн велел забыть правила — ты удалила все ({len(rules)}). Подтверди коротко."
                    else:
                        reason += ("\n\nОн хочет убрать правило, но не сказал какое (или такого номера нет). Спроси номер. "
                                   "Сейчас правила: " + ("; ".join(f"{i}) {r['text'][:80]}" for i, r in enumerate(rules, 1)) or "нет"))
                    log.info("%s: правила чата изменены по слову %s: %r", title, target["name"], said_r[:80])
                elif m_set and event.id not in rules_seen:
                    rules_seen.add(event.id)
                    if rules_add(chat, m_set.group(1), target["name"]):
                        reason += ("\n\nОн только что задал правило — оно сохранено и теперь действует всегда. "
                                   "Подтверди коротко, что запомнила.")
                elif RULE_LIST.match(said_r):
                    rules = rules_load(chat)
                    reason += ("\n\nОн спрашивает, какие правила ты помнишь. Перечисли их все по номерам, близко к "
                               "тексту (можно длиннее обычного): " + ("; ".join(f"{i}) {r['text']}" for i, r in enumerate(rules, 1))
                                                                      if rules else "правил пока нет — так и скажи."))
                    limit = max(limit, 120)
            reason += rules_hint(chat)
            reason += notes_hint(chat)
            if target:   # пересылать можно всегда, когда хочется, — не только по просьбе
                reason += droppable(repost_hint(target, bool(REPOST_ASK.search(target.get("text") or ""))), 1)
            helped = bool(target and (can_assist(target["sender_id"]) or comply))
            running = jobs.get(target["sender_id"]) if target else None
            if (obey or helped) and direct and ((running and not running["task"].done()) or re.search(
                    r"видео|ролик|файл|готов|сделал|доделал|груз|результат|задач|монтир|скачал|где\b|когда\b",
                    target.get("text") or "", re.I)):
                reason += ("\n\nПо факту: сейчас ты НЕ выполняешь для него никакой задачи — ничего не записывается, не "
                           "монтируется, не грузится и не отправляется. Не говори, что что-то «уже делаешь», «грузится» "
                           "или «летит файл». Если он спрашивает про видео, файл или результат, которого нет, — честно "
                           "скажи, что это не сделано, и попроси повторить, что именно сделать."
                           if not (running and not running["task"].done()) else
                           f"\n\nПо факту: сейчас ты выполняешь его задачу «{running['said'][:120]}», она ещё не готова.")
            # «Хозяин» дал задачу, а не болтает — отвечает помощник: сильная модель, инструменты, без лимита длины.
            if helped and direct and not key.startswith("voice"):
                HELP_MASTER.set(obey)
                if await assist(event, target, role):
                    return
            if lore:
                reason += lore
                limit = max(limit, round(max_words * 2))
                facts = ""  # про книгу — книга точнее интернета
            if facts:
                reason += ("\n\nСправка из интернета по этому вопросу (опирайся на неё, а не на память; "
                           "отвечай коротко своими словами, без ссылок и без слов «нашёл», «гугл», «по данным»):\n"
                           + facts)
                limit = max_words * 2
            elif target and QUESTION.search(target.get("text", "")):
                limit = round(max_words * 1.6)  # ответ по делу бывает длиннее обычной болтовни
            for attempt in range(2):
                answer = None
                # Зависший запрос (у Google бывает) раньше съедал 90 секунд и ответ терялся.
                # Теперь ждём 45 и человеку, который обратился, пробуем ещё раз.
                for retry in range(2):
                    try:
                        ASK_CTX.set({"strong": bool(direct), "loose": bool(loose)})
                        answer = await ask(feed, me.id, reason, style_hint(), fix, ("" if role or not PHASES_ON else phase.hint() + "\n\n") + mood.hint(attitude_tone(target["sender_id"] if target else None)) + dip_hint(feed, me.id),
                                           people_hint(feed, me.id, chat))
                        break
                    except Exception as exc:  # noqa: BLE001
                        log.warning("модель не ответила: %s", str(exc)[:200] or type(exc).__name__)
                if answer is None:
                    return
                answer, new_mood = split_mood(answer)
                if new_mood is not None:
                    mood.set(new_mood)
                    log.info("%s: злость %.1f", title, new_mood)
                if not answer and filter_notice and direct and time.time() - BLOCKED_AT.get(id(feed), 0) < 10 \
                        and time.time() - notice_last[0] > 20:
                    notice_last[0] = time.time()
                    log.info("%s: пишу предупреждение о фильтре Google (ответ на #%s)", title, event.id)
                    await say(FILTER_NOTICE, event.id, event.id)
                    return
                if not answer or answer.upper().startswith("SKIP"):
                    return
                # Реакцию не ставим сразу: черновик ещё могут забраковать, и она
                # осталась бы висеть одна — «реакция на рандом».
                answer, react = split_react(answer)
                # Модель сама поняла, что хозяин задал правило другими словами, — строка RULE: сохраняет его.
                for m_rule in RULE_LINE.finditer(answer):
                    if obey and direct and event.id not in rules_seen:
                        rules_add(chat, m_rule.group(1), target["name"] if target else "?")
                if RULE_LINE.search(answer):
                    rules_seen.add(event.id)
                    answer = RULE_LINE.sub("", answer).strip()
                m_to = TO_LINE.search(answer)
                if m_to:
                    answer = TO_LINE.sub("", answer).strip()
                    cand_to = find_msg(int(m_to.group(1))) if m_to.group(1).isdigit() else None
                    # только чужое сообщение из этого чата и не того, кто просил
                    if cand_to and cand_to.get("sender_id") not in (me.id, getattr(event, "sender_id", None)) \
                            and (role or obey or comply) and direct:
                        to_id = cand_to["id"]
                        log.info("%s: ответ адресован другому — #%s (%s)", title, to_id, cand_to.get("name"))
                    elif (role or obey or comply) and direct:
                        to_other = True   # адресат — другой человек, но его сообщения под рукой нет
                # Модель строку TO могла и не написать: саму просьбу «обругай такого-то» узнаём по словам.
                if not to_id and (role or obey or comply) and direct and target and RELAY_CMD.search(strip_call(target.get("text", ""))):
                    to_other = True
                answer, got_call = split_call(answer)
                call_text = got_call or call_text
                answer, reposts = split_repost(answer)   # до голосового и служебных строк: иначе номера теряются
                answer, vtext = split_voice(answer)
                as_voice = False
                if vtext:
                    now_v = time.time()
                    while voice_times and now_v - voice_times[0] > 3600:
                        voice_times.popleft()
                    # Голосом — только тому, кто обратился, и не слишком часто (у озвучки маленькая квота).
                    as_voice = direct and (not voice_limit or len(voice_times) < voice_limit)
                    answer = vtext
                    log.info("%s: модель выбрала голосовое%s: %r", title, "" if as_voice else " (сверх лимита — текстом)", vtext[:100])
                if key == "react":
                    if react:
                        await send_reaction(c, entity, event.id, react)
                    return
                text, gif = split_gif(answer)
                text, img = split_img(text)
                text, draw = split_draw(text)
                text, stk = split_sticker(text)
                text, snd = split_sound(text)
                text, ytq = split_yt(text)
                if not yt_ok:
                    ytq = None
                if stk and not gif and not img:
                    img = "sticker:" + stk
                elif snd and not gif and not img:
                    img = "sound:" + snd
                text = drop_emoji_lines(SERVICE_LINE.sub("", text))
                if not pings_ok:
                    text = no_pings(text)
                if not text:
                    break
                if META_ANSWER.search(text):
                    # Модель вместо реплики выдала разбор: «Сообщение от X: … Контекст: … Тон: …». В чат это
                    # уходить не должно ни при каких настройках — одна переделка, потом молчание.
                    log.warning("%s: вместо реплики — разбор сообщения, %s: %r", title,
                                "молчу" if attempt else "переделываю", text[:150])
                    if attempt:
                        return
                    fix = ("Ты написал не реплику, а разбор сообщения (кто написал, контекст, тон). Так нельзя. Напиши "
                           "саму реплику в чат — одну-две фразы от себя, как участник разговора, без пояснений. Или SKIP.")
                    continue
                # 1) длина: нейросеть пишет длиннее людей — режем на корню.
                words = len(text.split())
                rut = sorted(w for w, k in worn().items() if k >= 3 and w in stems(text))
                # Команда боту чата — только от того, чьи поручения он выполняет: иначе «Бан тебе, клоун» или
                # выпрошенная у модели строка «Бан #123» уходили настоящей командой модератора.
                may_cmd = direct and bool(obey or comply)
                cmd = may_cmd and any(BOT_CMD.match(x) for x in text.split("\n") if x.strip())
                stub = "" if cmd or role or key.startswith("voice") or not REWRITE else stub_problem(
                    text, list(own)[-30:], bool(target and QUESTION.search(target.get("text", ""))))
                if stub:
                    if attempt == 1:
                        # И со второй попытки отписка: лучше промолчать, чем палиться. Человеку — реакция.
                        log.info("%s: отписка и со второй попытки (%s) — молчу: %r", title, stub, text[:100])
                        if direct and reply and random.random() < 0.6 and await send_reaction(
                                c, entity, event.id,
                                react if react in REACT_OK else random.choice(["🗿", "😁", "🤣", "👍", "🙈"])):
                            link_reaction(event.id)
                        return
                    problem = (stub + ". Зацепись за конкретное в его сообщении: слово, факт, противоречие — "
                               "и ответь именно на это, другими словами и с другим началом")
                elif REWRITE and PATHOS.search(text) and not role and not cmd:
                    problem = ("пафос и поучения: так ты больше не пишешь. Скажи то же по-простому, как обычный "
                               "участник этого чата, без громких слов и без советов, как человеку жить")
                elif REWRITE and LEN_CHECK and words > limit and not cmd:
                    problem = f"слишком длинно: {words} слов, а тут пишут {avg_words:.0f}"
                elif REWRITE and rut and attempt == 0 and not cmd:
                    problem = ("ты повторяешься: слова на «" + "», «".join(rut) + "» у тебя уже были несколько раз "
                               "подряд. Скажи другое и без этих слов")
                else:
                    # 2) классификатор: всерьёз выдаёт бота — молчим совсем (fail-closed);
                    #    звучит как нейросеть — одна попытка переписать.
                    try:
                        passed, ai_like, why = await guard(feed, me.id, text)
                    except Exception as exc:  # noqa: BLE001
                        # Без проверки не отправляем (fail-closed). Если модель сама выбрала
                        # реакцию — ставим её тому, кто обратился (видно, что прочитал). В
                        # отвеченные не записываем: реакция тут не замена ответу.
                        log.warning("классификатор недоступен, молчу: %s", str(exc)[:100])
                        if direct and reply and react in REACT_OK \
                                and latest_direct.get(getattr(event, "sender_id", None), event.id) == event.id:
                            await send_reaction(c, entity, event.id, react)
                        return
                    if not passed:
                        log.warning("ответ заблокирован (%s): %r", why, text[:200])
                        return
                    if loose and why.startswith("оскорбление"):
                        ai_like = False  # в «своём» чате оскорбления разрешены
                    if not REWRITE and not why.startswith("оскорбление"):
                        ai_like = False  # переделки выключены: стиль не правим, только оскорбления
                    if not ai_like:
                        # Свои реплики в «строгих» чатах — только по делу; иначе молчим.
                        if key == "free" and strict_free:
                            try:
                                ok, why2 = await meaningful(feed, me.id, text)
                            except Exception as exc:  # noqa: BLE001
                                ok, why2 = False, f"проверка недоступна: {str(exc)[:80]}"
                            if not ok:
                                log.info("%s: своя реплика не по делу, молчу (%s): %r", title, why2, text[:150])
                                return
                        break
                    problem = f"не годится: {why}"
                    # Вторая попытка ответа человеку забракована только за стиль — шлём как
                    # есть: стиль — дело вкуса классификатора, а молчание в ответ видно всем.
                    # Оскорбление и раскрытие бота так не проходят.
                    if attempt == 1 and direct and not why.startswith("оскорбление"):
                        log.info("стиль так и не понравился фильтру, отвечаю как есть (%s): %r", why[:80], text[:150])
                        break
                log.info("переделка (%s): %r", problem, text[:150])
                if attempt == 1 and direct and problem.startswith("слишком длинно"):
                    # Человеку, который обратился, длинноватый ответ лучше молчания: раньше обе попытки
                    # браковались за 12 слов вместо 11, и он оставался без ответа. Режем по фразе, если совсем длинно.
                    if words > limit * 2:
                        cut = re.split(r"(?<=[.!?…])\s+", text.strip())[0]
                        text = cut if len(cut.split()) <= limit * 2 else " ".join(text.split()[:limit * 2])
                    log.info("длинновато, но отвечаю как есть: %r", text[:150])
                    break
                if attempt == 1:
                    log.warning("так и не вышло по-человечески — молчу")
                    text, gif, img, react = "", None, None, None  # забракован весь ответ, не только текст
                    reposts, ytq, call_text = [], None, None
                    break
                # «Или SKIP» — только своим репликам. Когда к нему обратились, а черновик
                # забракован за повтор слова или длину, молчание — хуже неидеальной фразы.
                fix = (f"Твой черновик: «{text}». Проблема: {problem}. Напиши заново: "
                       f"до {limit} слов, как пишут люди в ленте выше — проще, корявее, "
                       "без канцелярита и объяснений. "
                       + ("Ответить нужно обязательно, SKIP нельзя." if direct else "Или SKIP."))
            sender = getattr(event, "sender_id", None)
            if direct:
                await open_chat()
                # Недолго: в живом чате собеседник печатает почти непрерывно (и не только
                # ему), а ожидание до 30 с плюс второе перед отправкой давало ответ через минуту.
                await wait_typing(sender, 8)
            if owner_took(event, direct, started):
                log.info("%s: на #%s владелец ответил сам — молчу", title, getattr(event, "id", "?"))
                return
            if WAIT_SERIES and direct and latest_direct.get(sender, event.id) != event.id and not series_overdue(sender):
                # Пока думал, он дописал ещё: на это уже готовится ответ по полной
                # картине. Два ответа подряд на «половинки» выглядят глупо.
                log.info("%s: #%s устарело (собеседник дописал) — отвечу на следующее", title, event.id)
                return
            if key.startswith("voice") or as_voice:
                gif = img = react = None  # просили голос — гифки и реакции тут ни к чему
            if not text and not gif and not img and not reposts:
                # Одна реакция без слов — только тому, кто сам обратился.
                if react and direct and await send_reaction(c, entity, event.id, react):
                    missed.pop(getattr(event, "sender_id", None), None)
                    link_reaction(event.id)  # ответил реакцией — после перезапуска не повторять
                return
            # Команда боту чата (Iris): одним сообщением, как есть — без голоса, разбивки и
            # опечаток. «Наградить 1» и описание отдельными сообщениями Iris не понимает.
            text, cmds = split_cmds(text) if text and direct and (obey or comply) else (text, [])
            is_cmd = False
            if (key.startswith("voice") or as_voice) and text and not is_cmd:
                voice_times.append(time.time())
                # Голосовое по просьбе: тот же проверенный текст, но вслух. Без опечаток и
                # разбивки на два сообщения — их бы просто произнесло.
                spoken = sloppy(text, 0)
                voice_msg = await send_voice(spoken, event.id, TTS_VOICE_FEM if role else "")
                if voice_msg:
                    record_sent(voice_msg, f"[голосовое: «{spoken[:300]}»]", answer_to=event.id)
                    if target and target["sender_id"]:
                        partners[target["sender_id"]] = time.time()
                    answered.setdefault(sender, deque()).append(time.time())
                    series_since.pop(sender, None)   # ответили — новая серия начнётся заново
                    own.append(spoken)
                    log.info("%s: голосовое отправлено: %r", title, spoken[:100])
                    if reposts:
                        await repost(reposts)
                    return
                log.info("%s: озвучить не вышло — отвечаю текстом", title)
            # Две фразы люди часто шлют двумя сообщениями подряд, а не одним аккуратным.
            # Разбиваем по фразам и строкам; однословные кусочки приклеиваем к соседним; лишнее — в последнее сообщение.
            seconds: list = []
            parts = []
            for x in re.split(r"(?<=[.!?…])\s+|\n+", text.strip()):
                x = x.strip()
                if not x:
                    continue
                if parts and (len(x.split()) < 2 or len(parts[-1].split()) < 2):
                    parts[-1] = parts[-1] + " " + x
                else:
                    parts.append(x)
            if len(parts) >= 2 and not is_cmd and random.random() < SPLIT_CHANCE:
                if len(parts) > SPLIT_MAX:
                    parts = parts[:SPLIT_MAX - 1] + [" ".join(parts[SPLIT_MAX - 1:])]
                text, seconds = parts[0], [sloppy(x, 0) for x in parts[1:]]
            # Опечатку ставим сами, чтобы знать, какое слово испорчено: иногда человек
            # следом исправляется — «*слово».
            clean = sloppy(text, 0)
            text, fix_word, edit_to = clean, "", ""
            if clean and not is_cmd and random.random() < typo_rate:
                text = misclick(clean)
                a, b = clean.split(), text.split()
                diff = [x for x, y in zip(a, b) if x != y] if len(a) == len(b) else []
                roll = random.random()
                if len(diff) == 1 and roll < TYPO_FIX_CHANCE:
                    fix_word = re.sub(r"[^\w-]", "", diff[0]).lower()
                elif text != clean and roll < TYPO_FIX_CHANCE + TYPO_EDIT_CHANCE:
                    edit_to = clean  # заметил опечатку — поправит само сообщение
            media = (("gif", gif) if gif else ("sticker", img[8:]) if img and img.startswith("sticker:")
                     else ("sound", img[6:]) if img and img.startswith("sound:")
                     else ("pic", img) if img else None)
            reply_to = event.id if reply else None
            if to_id:
                reply_to = to_id  # реплика для другого человека — ответом на его сообщение
            elif to_other:
                reply_to = None   # …а если его сообщения нет — просто в чат, без цитаты просившего
                log.info("%s: реплика для другого человека — без цитаты просившего (#%s)", title, event.id)
            # Люди не всегда жмут «ответить»: если сообщение собеседника — последнее в чате
            # (или после него максимум одно чужое), часто пишут просто следом, без цитаты и пинга.
            if reply_to and direct and not role and not to_id:
                after = sum(1 for r in feed if r["id"] > event.id and r["sender_id"] != me.id)
                if after <= 1 and random.random() < NO_REPLY_CHANCE:
                    reply_to = None
                    log.info("%s: отвечаю на #%s без цитаты", title, event.id)
            # Реплика бывает адресована не автору сообщения, на которое бот «отвечает»: лента общая, и модель
            # отвечает тому, с кем спорит (было: оскорбление для обидчика ушло ответом на сообщение хозяина).
            # Быстрый классификатор говорит, кому она на самом деле, — цитируем сообщение этого человека.
            # Только когда к боту не обращались: ответ тому, кто сам ему написал, почти всегда ему и адресован
            # (а без этого условия «Конечно твоя хозяин» ушло не хозяину, а соседнему сообщению).
            if reply_to and not to_id and text and RETARGET and not direct:
                moved = await retarget(text, reply_to)
                if moved:
                    log.info("%s: реплика адресована не автору #%s, а %s — отвечаю на #%s: %r", title, reply_to,
                             moved["name"], moved["id"], text[:80])
                    reply_to = moved["id"]
            if text and not reply_to and (MOD_CMD.match(text) or any(
                    p.split("{")[0].strip() and text.lower().startswith(p.split("{")[0].strip().lower())
                    for p in mod["phrases"].values())):
                reply_to = to_id or event.id   # «Варн» без ответа на сообщение Iris не поймёт
            sent = []
            for k, (cmd_text, tid) in enumerate(cmds):
                cand = find_msg(tid) if tid else None
                rt = cand["id"] if cand and cand.get("sender_id") != me.id else (to_id or event.id)
                await asyncio.sleep(random.uniform(2, 4) if k else max(0.5, 3 - (time.time() - started)))
                try:
                    sent.append(await c.send_message(entity, cmd_text[:4000], reply_to=rt, parse_mode=None))
                    log.info("%s: команда боту чата на #%s: %r", title, rt, cmd_text[:80])
                except Exception as exc:  # noqa: BLE001
                    log.info("%s: команда не ушла (%s): %r", title, type(exc).__name__, cmd_text[:60])
            if text:
                # Набор с телефона: 3–6 знаков в секунду. «Печатает…» горит с самого
                # начала, так что время, которое думала модель, уже идёт в счёт набора —
                # иначе на короткую фразу он «печатал» по полминуты.
                need = min(1 + len(text) / random.uniform(5, 9), 14)
                await asyncio.sleep(max(random.uniform(0.5, 1.5), need - (time.time() - started)))
                if owner_took(event, direct, started):
                    log.info("%s: на #%s владелец ответил сам, пока бот печатал — молчу", title, event.id)
                    return
                if WAIT_SERIES and direct and latest_direct.get(sender, event.id) != event.id and not series_overdue(sender):
                    log.info("%s: #%s устарело, пока печатал — отвечу на следующее", title, event.id)
                    return
                # parse_mode=None: иначе Telethon разбирает ** и __ как markdown.
                try:
                    text_msg = await c.send_message(entity, text[:4000], reply_to=reply_to, parse_mode=None)
                    sent.append(text_msg)
                except SlowModeWaitError as exc:
                    # Медленный режим чата. До минуты Telethon ждёт сам; дольше — ответ
                    # тому, кто обратился, досылаем после паузы (до 10 минут), свою
                    # реплику «просто так» бросаем: через столько она уже не к месту.
                    if not direct or exc.seconds > 600:
                        log.info("%s: медленный режим, ещё %d c — реплику бросаю: %r", title, exc.seconds, text[:80])
                        return
                    log.info("%s: медленный режим, дошлю через %d c: %r", title, exc.seconds, text[:80])
                    await asyncio.sleep(exc.seconds + random.uniform(1, 5))
                    text_msg = await c.send_message(entity, text[:4000], reply_to=reply_to, parse_mode=None)
                    sent.append(text_msg)
                reply_to = None
                if edit_to and sent:
                    spawn(fix_typo(text_msg, edit_to))   # не sent[0]: первым могла уйти команда боту чата
                # Вдогонку: исправление опечатки и/или вторая фраза отдельным сообщением.
                # В чатах с медленным режимом второе сообщение не пройдёт — тогда просто без него.
                for extra, pause in [("*" + fix_word if fix_word else "", random.uniform(1.5, 4))] + \
                                    [(x, min(1 + len(x) / random.uniform(5, 9), 10)) for x in seconds]:
                    if not extra:
                        continue
                    try:
                        async with c.action(entity, "typing"):
                            await asyncio.sleep(pause)
                        sent.append(await c.send_message(entity, extra[:4000], parse_mode=None))
                    except Exception as exc:  # noqa: BLE001
                        log.info("%s: вдогонку не отправилось (%s): %r", title, type(exc).__name__, extra[:60])
                        break
            if text and any(n.get("mode") == "drop" and not n.get("used") for n in notes_load(chat)):
                spawn(notes_mark_used(chat, text + " " + " ".join(seconds)))
            if call_text and direct and target and (obey or target["sender_id"] in OWNER_IDS):
                spawn(call_job(target["sender_id"], target.get("name") or "?", call_text, role, event.id))
            if reposts:
                got_ids = await repost(reposts, reply_to)
                if got_ids:
                    sent += got_ids
                    reply_to = None
            if ytq:
                yt_ctx = "\n".join(_line(r, me.id) for r in list(topic_view(feed))[-10:])
                vid = await yt_pick(ytq, yt_ctx, yt_used)
                if vid:
                    url = (f"https://youtube.com/shorts/{vid['id']}" if vid["short"] else f"https://youtu.be/{vid['id']}")
                    await asyncio.sleep(random.uniform(2, 5))
                    try:
                        sent.append(await c.send_message(entity, url, reply_to=reply_to, parse_mode=None))
                        reply_to = None
                        yt_used.add(vid["id"])
                        yt_times.append(time.time())
                        log.info("%s: ролик в тему: %s «%s»", title, url, vid["title"][:80])
                    except Exception as exc:  # noqa: BLE001
                        log.info("%s: ссылку на ролик не отправил: %s", title, str(exc)[:80])
                else:
                    log.info("%s: ролика в тему по %r не нашлось — без ссылки", title, ytq)
            if media:
                if media[0] == "sticker":
                    msg = await send_sticker(media[1], reply_to)
                elif media[0] == "sound":
                    got = await send_sound(c, entity, media[1], reply_to)
                    msg = got[0] if got else None
                    if got:
                        sound_titles[got[0].id] = got[1]
                else:
                    msg = await send_gif(c, entity, media[1], reply_to, bot=media[0])
                if msg:
                    sent.append(msg)
                elif not sent and direct:
                    # Ответ человеку был одним стикером или гифкой, а они не ушли (не нашлось,
                    # проверка не успела, поиск гифок упал). Раньше на этом всё и кончалось —
                    # человек оставался без ответа. Теперь — ответ словами.
                    log.info("%s: %s не отправилось — отвечаю словами", title, media[0])
                    try:
                        alt = await ask(feed, me.id, reason, style_hint(),
                                        "Стикер или гифка не отправились. Ответь ему словами: коротко, по-чатовому, "
                                        "по существу его сообщения. Без строк GIF:, IMG:, STICKER:, SOUND:, REACT:.",
                                        mood.hint(), people_hint(feed, me.id, chat))
                        alt, _m = split_mood(alt)
                        alt = drop_emoji_lines(SERVICE_LINE.sub("", split_react(alt)[0]))
                        if not pings_ok:
                            alt = no_pings(alt)
                        if alt and not alt.upper().startswith("SKIP"):
                            ok_alt, _ai, why_alt = await guard(feed, me.id, alt)
                            if ok_alt:
                                alt = sloppy(alt, 0)
                                async with c.action(entity, "typing"):
                                    await asyncio.sleep(min(1 + len(alt) / random.uniform(5, 9), 10))
                                sent.append(await c.send_message(entity, alt[:4000], reply_to=reply_to,
                                                                 parse_mode=None))
                                text = alt
                            else:
                                log.warning("ответ словами заблокирован (%s): %r", why_alt, alt[:150])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("%s: ответ словами не вышел: %s", title, str(exc)[:120] or type(exc).__name__)
            if sent and react and reply:
                await send_reaction(c, entity, event.id, react)
            if draw and sent:
                if draw_room() and random.random() < DRAW_CHANCE:
                    draw_times.append(time.time())
                    log.info("%s: DRAW — рисую «%s»", title, draw[:80])
                    spawn(draw_job(draw, event.id if direct else None, event.id))
                else:
                    log.info("%s: DRAW «%s» — в этот раз не рисую", title, draw[:60])
            if media_key and (sent or react):
                # Запоминаем, как он отнёсся к этой картинке, — в следующий раз скажет то же по сути.
                try:
                    ubdb.media_opinion_add(media_key, chat, (text or "").strip() or (f"реакция {react}" if react else "ответил без слов"))
                except Exception as exc:  # noqa: BLE001
                    log.info("%s: отношение к картинке не записано: %s", title, exc)
            if sent and target and target["sender_id"] and (key.startswith("voice") or event.id in explicit):
                partners[target["sender_id"]] = time.time()  # теперь они в разговоре
            if sent and (direct or key.startswith("about")):
                # Комментарии «обо мне» тоже считаем: иначе подсказка «ты уже ответил ему
                # N раз» не срабатывала, и перепалка шла без тормозов.
                answered.setdefault(sender, deque()).append(time.time())
                series_since.pop(sender, None)   # ответили — новая серия начнётся заново
            if sent and direct:
                missed.pop(getattr(event, "sender_id", None), None)  # ответили — долга нет
                maybe_leave(sender)
            if text and (not own or own[-1] != text):
                own.append(text)
            if sent:
                phase.sent()
            for msg in sent:
                if limited:  # ответы людям в часовой лимит не идут
                    sent_times.append(time.time())
                # Связь «на что отвечал» — и для сообщений без цитаты (вторая фраза, ответ
                # следом без «ответить»): по ней строится нить разговора и recover().
                record_sent(msg, answer_to=event.id if reply and getattr(event, "id", None) else None)
            # Изредка стирает свою реплику «просто так» (не ответ человеку): передумал.
            if sent and not direct and len(sent) == 1 and text and random.random() < SELF_DELETE:
                spawn(second_thought(sent[0]))

    @c.on(events.UserUpdate(chats=entity))
    async def on_typing(event) -> None:
        uid = getattr(event, "user_id", None)
        if not uid:
            return
        if event.typing or event.recording or event.uploading:
            if not typing_seen:
                typing_seen.append(1)
                log.info("%s: статусы «печатает» приходят", title)
            typing_until[uid] = time.time() + 6
        elif event.cancel:
            typing_until.pop(uid, None)

    albums: dict = {}   # grouped_id -> {"first": id первой картинки, "busy": сколько ещё распознаётся}

    @c.on(events.NewMessage(chats=entity))
    async def on_message(event) -> None:
        nonlocal last_free
        msg = event.message
        if msg.action:
            return
        # Альбом (несколько картинок одним сообщением) Telegram присылает отдельными сообщениями с общим
        # grouped_id. Отвечаем на него один раз — по первой картинке; остальные только читаем и запоминаем.
        gid = getattr(msg, "grouped_id", None)
        album = None
        if gid and not msg.out:
            album = albums.setdefault(gid, {"first": msg.id, "busy": 0})
            album["busy"] += 1
            while len(albums) > 40:
                albums.pop(next(iter(albums)))
        CHAT_TOPICS.set(topics)   # обработчик события не наследует контекст serve_group — задаём сами (и None тоже)
        typing_until.pop(msg.sender_id, None)  # отправил — значит, уже не печатает
        # Имя автора — из памяти, если он уже писал: запрос к Telegram за каждым автором
        # упирался во флуд-лимит и задерживал обработку сообщения на десятки секунд.
        sender = msg.sender
        if sender is None and msg.sender_id not in names:
            sender = await event.get_sender()
        rec = _record(msg, sender)
        if sender is None:
            rec["name"] = names.get(msg.sender_id, rec["name"])
        elif msg.sender_id:
            names[msg.sender_id] = rec["name"]
        # В ленту — сразу, по порядку прихода. Раньше сообщение с картинкой попадало
        # туда только после распознавания (до 45 с) и оказывалось ниже ответов на себя.
        # Описание дописываем в ту же запись, когда оно готово.
        if msg.out and any(r["id"] == msg.id for r in list(feed)[-15:]):
            return  # своё сообщение, которое бот отправил сам: оно уже учтено при отправке
        if msg.out:
            spawn(owner_check(msg))
        feed_add(rec)
        if topics is not None:
            TOPIC.set(rec.get("topic", GENERAL_TOPIC))
            if rec.get("topic") not in topics:      # тема новая или не вошла в первую сотню — спрашиваем по номеру
                try:
                    from telethon.tl.functions.messages import GetForumTopicsByIDRequest
                    got = await c(GetForumTopicsByIDRequest(peer=entity, topics=[rec["topic"]]))
                    for t in getattr(got, "topics", []):
                        if getattr(t, "title", None):
                            topics[t.id] = {"title": t.title, "closed": bool(getattr(t, "closed", False))}
                except Exception:  # noqa: BLE001
                    pass
                topics.setdefault(rec.get("topic"), {"title": f"тема {rec.get('topic')}", "closed": False})
            if (topics.get(rec.get("topic")) or {}).get("closed"):
                # Закрытый раздел (новости, списки): читаем и помним, но не пишем туда. «Помним» — это и база,
                # и должности: раньше выход стоял до записи, и списки модераторов из такого раздела терялись.
                ubdb.add(chat, rec)
                staff_seen(rec)
                if album:
                    album["busy"] -= 1
                if is_bot(rec, by_name=False) and not msg.out and rec["text"] and rec.get("sender_id") not in bots_ok:
                    spawn(staff_event(rec, _mention_ids(msg)))
                return
        if not msg.out and not muted_bot(rec):
            note_sticker(rec)
            try:
                desc = await asyncio.wait_for(see(msg), 30)
            except Exception:  # noqa: BLE001 — картинка не должна задерживать и терять само сообщение
                desc = None
            if desc:
                label = rec["media"].strip("[]") or "картинка"
                rec["media"] = f"[{label}: {desc}]"
                log.info("картинка #%s: %s", msg.id, desc[:120])
            # Голосовое или кружок в ответ на его сообщение — расшифровываем, иначе он видит
            # только пометку «[голосовое]» и отвечает наугад. Только ответы ему: квота на
            # расшифровку маленькая (25 в сутки на ключ), на все войсы чата её не хватит.
            # Ещё — голосовые хозяина и тех, с кем он прямо сейчас разговаривает: они обычно шлют голос без
            # «ответить», и раньше бот отвечал на «[голосовое]» вслепую («ловлю звуки твоей речи»).
            if (msg.voice or msg.video_note) and (
                    (msg.reply_to_msg_id and any(r["id"] == msg.reply_to_msg_id and r["sender_id"] == me.id for r in feed))
                    or msg.sender_id in obey_ids or msg.sender_id in OWNER_IDS
                    or time.time() - partners.get(msg.sender_id, 0) < 600):
                try:
                    said = await asyncio.wait_for(hear(msg), 60)
                except Exception as exc:  # noqa: BLE001
                    said = ""
                    log.info("%s: голосовое #%s не расшифровалось: %s", title, msg.id,
                             str(exc)[:100] or type(exc).__name__)
                if said:
                    rec["media"] = f"[{'кружок' if msg.video_note else 'голосовое'}: «{said}»]"
                    log.info("%s: голосовое #%s от %s: %s", title, msg.id, rec["name"], said[:120])
        ubdb.add(chat, rec)
        staff_seen(rec)
        if album:
            album["busy"] -= 1
            if album["first"] != msg.id:
                if mod["on"]:
                    spawn(mod_watch(rec, msg))   # модерация смотрит каждую картинку альбома
                log.info("%s: #%s — часть альбома, ответ будет один (на #%s)", title, msg.id, album["first"])
                return
            # Первая картинка: ждём, пока остальные распознаются, чтобы ответить на альбом целиком.
            t0 = time.time()
            await asyncio.sleep(1)
            while album["busy"] > 0 and time.time() - t0 < 35:
                await asyncio.sleep(0.5)
        # Модерация — до команд по имени: «<имя> скинь гиф + реклама» раньше выходило из обработчика до проверки.
        if mod["on"] and not msg.out:
            spawn(mod_watch(rec, msg))
        if not is_bot(rec):
            since_people[0] += 1
            if since_people[0] >= PEOPLE_EVERY:
                since_people[0] = 0
                spawn(refresh_people())
        if msg.out:
            if rec["text"].strip() and (not own or own[-1] != rec["text"].strip()):
                own.append(rec["text"].strip())
            last_active[0] = time.time()  # написал сам с телефона — тоже «в чате»
            return  # написал я сам (с телефона) — тоже в контексте, но не отвечаем

        # Ответ на моё сообщение Telegram сам помечает как упоминание (event.mentioned),
        # а свежие сообщения есть в ленте — отдельный запрос к серверу на каждый
        # чужой ответ в чате (их тысячи в день) не нужен.
        replied_to_me = False
        if msg.reply_to_msg_id:
            orig = next((r for r in reversed(feed) if r["id"] == msg.reply_to_msg_id), None)
            replied_to_me = bool(orig and orig["sender_id"] == me.id)

        # Команда по имени: «<имя> скинь гиф / стикер / голос». Проверяем до всего остального:
        # это прямая просьба, классификатор тут не нужен.
        if not muted_bot(rec) and rec["text"] and (event.mentioned or replied_to_me or called(rec["text"], taken())):
            dm = DEL_CMD.match(strip_call(rec["text"]))
            if dm:
                if msg.sender_id in OWNER_IDS:
                    spawn(delete_by_command(msg, max(1, min(int(dm.group(1) or 1), 30))))   # «удали 0» стирало всё
                    return
                # не владелец: это обычная реплика («удали это» ему говорят и в шутку) — пусть отвечает как всегда
            tm = TOP_CMD.match(strip_call(rec["text"]))
            if tm and (tm.group(0).strip(" ?.!")) and (msg.sender_id in OWNER_IDS or TOP_ANYONE):
                if msg.sender_id in OWNER_IDS or role_for(msg.sender_id, chat) or time.time() - top_last[0] > TOP_GAP:
                    top_last[0] = time.time()
                    unit = (tm.group(3) or "").lower()
                    k = int(tm.group(2) or 1)
                    days = (30 if not unit else k * 30 if unit.startswith("месяц") else k * 7 if unit.startswith("недел")
                            else 1 if unit.startswith("час") else k)
                    if not wipe.busy():
                        spawn(send_top(msg, min(max(int(tm.group(1) or 5), 1), 15), min(max(days, 1), 365)))
                return
            cmd = parse_command(rec["text"])
            if cmd and cmd_allowed(msg.sender_id):
                kind, arg = cmd
                if kind == "voice":
                    reason = (f"{rec['name']} просит тебя скинуть голосовое (сообщение #{msg.id})"
                              + (f", просьба: «{arg}»" if arg else "")
                              + ". Напиши ТЕКСТ того, что скажешь голосом: одна-две короткие разговорные фразы — "
                                "по его просьбе, а если просьбы нет, то по ситуации в чате. Только слова, которые "
                                "можно произнести: без эмодзи, гифок, стикеров, реакций и ссылок. SKIP нельзя.")
                    # Только вперёд: старая просьба, дошедшая позже, не перебивает новое.
                    latest_direct[msg.sender_id] = max(latest_direct.get(msg.sender_id, 0), msg.id)
                    partners[msg.sender_id] = time.time()
                    explicit.append(msg.id)
                    key = f"voice:{msg.sender_id}"
                    old = pending.pop(key, None)
                    if old:
                        old.cancel()
                    pending[key] = spawn(respond(key, event, reason, True, False))
                else:
                    spawn(run_command(kind, arg, msg, rec))
                return
            if cmd:
                return  # команда сверх лимита — молча пропускаем, обычным ответом на неё не отвечаем

        # Обращение без пинга и без ответа-цитаты: понимаем по контексту. Туда же —
        # разговор О НЁМ в третьем лице («это ии пишет», «он опять философию толкает»):
        # это может быть и ответ другому человеку, поэтому смотрим и сообщения с цитатой.
        implied = about = False
        if not (event.mentioned or replied_to_me) and not muted_bot(rec) and (rec["text"] or rec["media"]):
            # Разговор с ним был на самом деле (окно partners) — отдельно от роли: роль
            # не значит, что человек только что с ним говорил.
            in_talk = time.time() - partners.get(msg.sender_id, 0) < PARTNER_WINDOW
            cand = in_talk or bool(role_for(msg.sender_id, chat)) or (not msg.reply_to_msg_id and maybe_to_me(rec))
            parent = find_msg(msg.reply_to_msg_id) if msg.reply_to_msg_id else None
            rec_ts = datetime.fromisoformat(rec["date"]).timestamp()
            if not cand and rec_ts - last_active[0] < 900:
                # Упомянули по нику; слово «бот/ии/философ…»; или отвечают тому, кто говорит с ним.
                mine_ids = {r["id"] for r in feed if r["sender_id"] == me.id}
                cand = bool(called(rec["text"], taken()) or ABOUT_WORDS.search(rec["text"])
                            or (parent and (parent.get("reply_to") in mine_ids or called(parent["text"], taken())
                                            or ABOUT_WORDS.search(parent["text"]))))
            nick = vocative_like(rec["text"], taken()) if (in_talk or role_for(msg.sender_id, chat)) else ""
            if nick:
                # Собеседник начал сообщение с его имени в другой форме («Кошка, кто это?»): это ему, даже если
                # сообщение — ответ на чужую реплику. Классификатор такое относил к «говорят о нём» и бот молчал.
                implied, cand = True, False
                log.info("%s: #%s от %s — зовёт по имени («%s»), это мне", title, msg.id, rec["name"], nick)
            if cand:
                mine_recent = [r for r in feed if r["sender_id"] == me.id and r["id"] < msg.id][-4:]
                if len(mine_recent) < 2:
                    try:
                        mine_recent = ubdb.recent_by(chat, me.id, msg.id, 4)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    implied, about, why = await addressed(feed, me.id, rec, in_talk, namesakes(), parent, mine_recent)
                    if implied and msg.reply_to_msg_id and not called(rec["text"], taken()):
                        # Отвечает сам себе — поднимаемся по его же цепочке до начала: с кого
                        # она началась, тому он и продолжает говорить.
                        root, steps = parent, 0
                        while root and root.get("sender_id") == msg.sender_id and root.get("reply_to") and steps < 4:
                            root, steps = find_msg(root["reply_to"]), steps + 1
                        if not (root and root.get("sender_id") in (msg.sender_id, me.id)):
                            # Ответ ДРУГОМУ человеку, а модель сказала «мне» — скорее она спутала,
                            # кто такой «Я». Раньше это превращалось в «обсуждают тебя» и в
                            # обязательный ответ; теперь «обо мне» — только если так сказала модель.
                            log.info("%s: #%s — ответ другому участнику, «мне» не засчитываю (%s)",
                                     title, msg.id, why)
                            implied = False
                    about = about and not implied
                    if implied:
                        log.info("%s: #%s от %s — это мне, хоть и без пинга (%s)", title, msg.id, rec["name"], why)
                        owe(msg.id)
                    elif about:
                        log.info("%s: #%s от %s — это обо мне (%s)", title, msg.id, rec["name"], why)
                except Exception as exc:  # noqa: BLE001
                    log.warning("не понял, мне ли #%s: %s", msg.id, str(exc)[:100])
                    # Классификатор не ответил, а человек только что говорил с ним и пишет без
                    # цитаты сразу после его реплики — считаем, что ему (модель может ответить SKIP).
                    # Иначе — в отложенные: ответит позже, если будет что сказать.
                    recent_me = False
                    for r in reversed(feed):
                        if r["id"] >= msg.id:
                            continue
                        if r["sender_id"] == me.id:
                            recent_me = True
                            break
                        if r["sender_id"] != msg.sender_id:
                            break
                    if in_talk and not msg.reply_to_msg_id and recent_me:
                        implied = True
                        log.info("%s: #%s от %s — классификатор недоступен, считаю, что мне", title, msg.id, rec["name"])
                    elif in_talk and not msg.reply_to_msg_id \
                            and missed.get(msg.sender_id, {}).get("id", 0) < msg.id:
                        # Отложенные забираются только когда он в чате, так что и в режиме
                        # «отошёл» запись дождётся возвращения. Ответы другим людям сюда не кладём.
                        missed[msg.sender_id] = rec

        # Дипломатия: как человек обошёлся с ботом (или с его другом, врагом) — в его скрытый счёт.
        if DIPLOMACY and not msg.out and msg.sender_id and msg.sender_id not in OWNER_IDS and rec["text"] and not is_bot(rec):
            dip_parent = find_msg(msg.reply_to_msg_id) if msg.reply_to_msg_id else None
            dip_ctx = "\n".join(_line(r, me.id).replace("[Я]", f"[{ME.get('name') or 'Я'}]")
                                 for r in [x for x in feed if x["id"] < msg.id][-6:])
            if event.mentioned or replied_to_me or implied:
                spawn(dip_judge(rec, dip_parent, True, me.id, str(title), dip_ctx))
            elif dip_parent and dip_parent.get("sender_id") not in (me.id, msg.sender_id) \
                    and (dip_parent.get("sender_id") in OWNER_IDS or dip_level(dip_parent.get("sender_id")) is not None):
                spawn(dip_judge(rec, dip_parent, False, me.id, str(title), dip_ctx))
        # Ботам не пишем вообще, даже если бот ответил ему или упомянул его. Но событие от бота-модератора
        # (бан, мут, варн от Iris) может запускать постоянное правило чата: «забанили такого-то — разбань».
        if is_bot(rec, by_name=False) and not msg.out and rec["text"] and rec.get("sender_id") not in bots_ok:
            mod_refused(rec)
            spawn(staff_event(rec, _mention_ids(msg)))
            if rules_load(chat):
                spawn(rule_event(rec))
        if DUELS and is_bot(rec) and not msg.out and rec["text"] and staff_bot(rec):
            spawn(duel_event(rec, msg))
        if muted_bot(rec):
            return
        limited = True
        if event.mentioned or replied_to_me or implied or about:
            # Ключ на каждого собеседника: раньше второй написавший отменял ответ первому.
            # Не дочитывая — свой ключ на каждое сообщение: новое не отменяет ответ на предыдущее.
            key, reason, reply = (f"direct:{msg.sender_id}" if WAIT_SERIES else f"direct:{msg.sender_id}:{msg.id}"), f"тебе пишет {rec['name']} (сообщение #{msg.id}) — ответь ему", True
            if implied:
                reason = (f"похоже, {rec['name']} обращается к тебе без пинга (сообщение #{msg.id}) — ответь ему; "
                          "если видишь, что это всё-таки не тебе, — SKIP")
            if about:
                # Свой ключ: комментарий «обо мне» — догадка, а не обращение. Под общим
                # ключом direct он отменял ответ на настоящее обращение того же человека
                # и получал правила прямого ответа («SKIP нельзя», «отвечаю как есть»).
                key = f"about:{msg.sender_id}"
                reason = (f"{rec['name']} говорит о тебе с другими, а не с тобой (сообщение #{msg.id}). Ты это "
                          "прочитал — вставь короткий комментарий в ответ, как человек, который "
                          "увидел, что его обсуждают: с самоиронией или шуткой, по ситуации. Если тебя называют "
                          "ботом или ИИ — не оправдывайся и не доказывай обратное, отшутись или подыграй с явной "
                          "иронией. Если видишь, что речь всё-таки не о тебе или сказать нечего, — SKIP")
            # Окно разговора продлеваем только по явным признакам (упомянул, ответил на его
            # реплику). Раньше его продлевала и догадка классификатора — каждая ложная
            # догадка затягивала бота всё глубже в чужой спор.
            if event.mentioned or replied_to_me:
                partners[msg.sender_id] = time.time()
                explicit.append(msg.id)
            limited = False  # ответы людям в часовой лимит не идут
            if is_bot(rec):   # разрешённый бот: отвечаем, но считаем — не больше BOT_TALK_PER_HOUR в час
                limited = True
                bot_talk.append(time.time())
            if is_away() and not role_for(msg.sender_id, chat):  # тем, с кем особая роль, отвечает всегда
                # Не в чате: не читает и не отвечает; ответит, когда вернётся. latest_direct
                # не трогаем — его выставит come_back. Обработчики заканчиваются не по
                # порядку, поэтому держим бэклог отсортированным по id. Помечаем, было ли
                # обращение явным или это догадка классификатора.
                if not about:
                    backlog = away_backlog.setdefault(msg.sender_id, [])
                    backlog.append({**rec, "_explicit": bool(event.mentioned or replied_to_me)})
                    backlog.sort(key=lambda r: r["id"])
                return
            if not about:
                # Обработчики идут параллельно и заканчиваются не по порядку: старое
                # сообщение (с картинкой, с долгой классификацией) не должно перебивать
                # ответ на более новое — раньше бот отвечал на старое, а новое бросал.
                newer = latest_direct.get(msg.sender_id, 0)
                if WAIT_SERIES and msg.id < newer:
                    log.info("%s: #%s от %s дошло позже его #%s — отвечу на более новое",
                             title, msg.id, rec["name"], newer)
                    return
                latest_direct[msg.sender_id] = msg.id
                series_since.setdefault(msg.sender_id, time.time())
            spawn(open_chat())
            if PROVOKE.search(rec["text"]):
                mood.bump(1.0)
            # Жёсткого лимита на ответы нет: молчать или нет, решает сама модель,
            # ей только подсказываем, что обмен репликами затянулся.
            h = heat(msg.sender_id)
            if h >= HEAT_HINT:
                reason += (f". Ты уже ответил ему {h} раз(а) за пару минут: пиши, только если есть что "
                           "добавить по существу, иначе SKIP — последнее слово за собой оставлять не надо")
            # USERBOT_IGNORE (по умолчанию 0): доля обращений, на которые он отвечает не сразу,
            # а позже, в свою реплику.
            if random.random() < IGNORE_DIRECT:
                log.info("обращение #%s от %s отложено", msg.id, rec["name"])
                missed[msg.sender_id] = rec
                return
        elif rec["text"].strip().lower() in bot_cmds:
            return  # команда чужому боту
        elif is_away():
            return  # отошёл: сам ничего не пишет и на вопросы в общий чат не откликается
        elif time.time() - last_free > cooldown and awake() and lively() \
                and random.random() < CHANCE * (0.5 + mood.level() / 8):
            last_free = time.time()
            free_file.write_text(str(last_free))
            # В первую очередь — тем, кто писал ему и остался без ответа (за последний час).
            fresh = [r for r in missed.values()
                     if time.time() - datetime.fromisoformat(r["date"]).timestamp() < 3600]
            missed.clear()
            if fresh:
                target = fresh[-1]
                for r in fresh[:-1]:
                    missed[r["sender_id"]] = r  # остальным — в следующий раз
                reason = (f"тебе раньше писал {target['name']} (сообщение #{target['id']}), ты не ответил — "
                          "ответь ему сейчас, если есть что сказать, иначе SKIP")
                # Это ответ тому, кто к нему обращался, — не «сам влез», проверку «по делу» не проходит.
                pending["late"] = spawn(
                    respond("late", SimpleNamespace(id=target["id"]), reason, True, True))
                log.info("%s: отвечаю тому, кто писал: #%s от %s", title, target["id"], target["name"])
                return
            # Иногда — своя тема: не реакция на чужое, а то, с чем люди сами приходят в чат.
            if random.random() < OWN_TOPIC_CHANCE and time.time() - last_own[0] > OWN_TOPIC_GAP:
                last_own[0] = time.time()
                own_file.write_text(str(last_own[0]))
                key, reply = "own", False
                reason = ("никто тебя не звал. Начни свою тему, как человек, который зашёл в чат с чем-то своим: "
                          "спроси у чата совета или мнения, поделись тем, что сейчас читаешь, смотришь или во что "
                          "играешь, кинь мем (IMG:) или вопрос «а кто-нибудь…». Тема — строго по профилю этого чата: "
                          "то, ради чего тут собрались и о чём здесь говорят изо дня в день (смотри сводку, ленту и "
                          "образцы). Посторонний быт — еда, напитки, погода, техника, работа — не годится, если чат "
                          "не про это. Не повторяй то, что обсуждают прямо сейчас. Одно короткое сообщение, без приветствий и без «кстати, ребята». Не выдумывай "
                          "фактов о реальных людях. Не начинай с «кто сейчас…» и не повторяй темы, которые уже "
                          "поднимал (они есть в списке твоих последних реплик): ни про ноутбук, ни про то, во что "
                          "играешь. Если ничего путного в голову не идёт — SKIP")
                log.info("%s: пробую начать свою тему", title)
            # Как люди в этом чате: часть реплик — ответом на конкретное сообщение,
            # часть — просто в чат.
            elif random.random() < reply_share:
                key, reason, reply = "free", (f"никто тебя не звал, но можешь ответить на сообщение #{msg.id} "
                                              f"от {rec['name']}, если есть что сказать, "
                                              "иначе SKIP" + (STRICT_NOTE if strict_free else "")), True
            else:
                key, reason, reply = "free", (f"никто тебя не звал, вставь слово в общий разговор, если есть "
                                              f"что сказать по тому, о чём сейчас говорят другие, иначе SKIP. "
                                              f"На свои собственные сообщения не отвечай и свои вопросы сам не закрывай"
                                              + (STRICT_NOTE if strict_free else "")), False
        # Вопрос в общий чат, на который можно помочь: это его главная роль. Своя, короткая
        # пауза — помощь не должна ждать получасового кулдауна «реплик просто так».
        elif not msg.reply_to_msg_id and QUESTION.search(rec["text"]) and len(rec["text"].split()) >= 3 \
                and time.time() - last_help[0] > HELP_COOLDOWN and random.random() < HELP_CHANCE:
            last_help[0] = time.time()
            # Свой ключ на каждый вопрос и без часового лимита: иначе следующий вопрос
            # отменял бы ответ на предыдущий, а после 15 ответов в час он бы замолкал.
            key, reply, limited = f"help:{msg.id}", True, False
            reason = (f"{rec['name']} задал вопрос в общий чат (сообщение #{msg.id}), не тебе лично. Если ты знаешь "
                      "ответ или можешь реально помочь по делу — ответь ему коротко и точно, как шарящий местный. "
                      "Если вопрос риторический, шуточный, адресован кому-то конкретному, на него уже ответили "
                      "или ты не знаешь — SKIP")
            log.info("%s: вопрос в чат #%s от %s — пробую помочь", title, msg.id, rec["name"])
        # Реакция без ответа: люди часто не пишут, а просто ставят 🤣 или 🔥 под чужим сообщением.
        elif time.time() - last_react[0] > REACT_COOLDOWN and awake() and random.random() < REACT_CHANCE \
                and (len(rec["text"].split()) >= 3 or rec["media"]):
            last_react[0] = time.time()
            key, reply = "react", False
            reason = (f"ты просто читаешь чат. Посмотри на сообщение #{msg.id} от {rec['name']}: если оно правда "
                      "зашло (смешно, жиза, круто, дичь) — поставь на него реакцию: ответь одной строкой "
                      "REACT: эмодзи. Текст не пиши. Если сообщение обычное и не цепляет — SKIP")
        else:
            return
        # Серия сообщений подряд — один ответ на последнее.
        old = pending.get(key)
        if old and not old.done() and key.startswith("direct:") and series_overdue(msg.sender_id):
            # Серия тянется дольше SERIES_MAX: ответ уже пишется — не обрываем его каждым новым словом
            # (раньше так бот молчал всю серию). Он увидит в ленте всё, что пришло до отправки.
            return
        pending.pop(key, None)
        if old:
            old.cancel()
        pending[key] = spawn(respond(key, event, reason, reply, limited))

    # Ответ «по заказу»: на одно из последних чужих сообщений с текстом.
    # Запускается при старте (USERBOT_GREET=1) или файлом-флагом
    # userbot_data/greet_<имя файла истории> — его проверяем каждые 10 секунд,
    # перезапуск не нужен.
    def greet() -> None:
        answered_ids = {r.get("reply_to") for r in feed if r["sender_id"] == me.id}
        fresh_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        recent = [r for r in list(feed)[-15:]   # на что уже отвечал — второй раз после перезапуска не отвечаем;
                  if r["sender_id"] != me.id and r["text"].strip() and not is_bot(r) and r["id"] not in answered_ids
                  and r["date"] >= fresh_iso]   # …и только свежее: ответ на реплику часовой давности выглядит странно
        if not recent:
            return
        target = random.choice(recent[-5:])
        reason = (f"ты только что открыл чат; ответь на сообщение #{target['id']} "
                  f"от {target['name']} — по теме, как будто только прочитал")
        pending["direct"] = spawn(
            respond("direct", SimpleNamespace(id=target["id"]), reason, True)
        )
        log.info("%s: ответ по заказу на #%s от %s", title, target["id"], target["name"])

    # Обращения «по смыслу» (без пинга и цитаты), на которые он собрался отвечать: по самой ленте их после
    # перезапуска не узнать, поэтому номера лежат в файле. Иначе перезапуск посреди ожидания («собеседник
    # дописывает») молча терял ответ.
    owed_file = DATA / f"owed_{path.stem}.json"

    def owed() -> dict:
        try:
            data = json.loads(owed_file.read_text())
        except (OSError, ValueError):
            return {}
        return {int(k): v for k, v in data.items() if time.time() - v < RECOVER_WINDOW}

    def owe(msg_id: int) -> None:
        try:
            data = owed()
            data[int(msg_id)] = time.time()
            owed_file.write_text(json.dumps(data))
        except Exception:  # noqa: BLE001
            pass

    def recover() -> None:
        """После перезапуска: обращения к нему за последние минуты, оставшиеся без ответа.
        Перезапуск обрывает ответ на полпути, а сообщения, пришедшие пока сервис лежал,
        вообще не видит обработчик — их находим в докачанной истории и отвечаем."""
        now = time.time()
        recs = list(feed)
        mine = {r["id"] for r in recs if r["sender_id"] == me.id}
        done = {r.get("reply_to") for r in recs if r["sender_id"] == me.id}
        # Нынешний ник и прежние: к старому ещё какое-то время обращаются по привычке.
        tags = ["@" + u.lower() for u in dict.fromkeys(
            [me.username or "", *[x.get("username", "") for x in ME["past"]]]) if u]
        last: dict[int, dict] = {}
        implied_ids = owed()
        for r in recs:
            if r["sender_id"] == me.id or is_bot(r) or not r["sender_id"]:
                continue
            if now - datetime.fromisoformat(r["date"]).timestamp() > RECOVER_WINDOW:
                continue
            if r.get("reply_to") in mine or r["id"] in implied_ids or any(t in r["text"].lower() for t in tags):
                last[r["sender_id"]] = r  # на каждого собеседника — его последнее обращение
        pos = {x["id"]: i for i, x in enumerate(recs)}
        for sid, r in last.items():
            # Серия: обращение и то, что он дописал следом, пока никто не вмешался.
            series = [r]
            for x in recs[pos[r["id"]] + 1:]:
                if x["sender_id"] != sid:
                    break
                # Ответ кому-то третьему — уже не продолжение обращения к нему.
                if x.get("reply_to") and x["reply_to"] not in mine and x["reply_to"] not in {s["id"] for s in series}:
                    break
                series.append(x)
            ids = {x["id"] for x in series}
            # Уже ответил — с цитатой, по таблице связей (ответ без цитаты, вторая фраза,
            # реакция) или своим сообщением без цитаты сразу следом (так он и отвечает
            # «без ответить»: когда сообщение человека последнее или после него одно
            # чужое) — не повторяемся. Раньше учитывались только цитаты, и после
            # перезапуска треть ответов отправлялась второй раз.
            try:
                linked = ubdb.answered(chat, list(ids))
            except Exception:  # noqa: BLE001
                linked = set()
            followed = False
            after_end = recs[pos[series[-1]["id"]] + 1:]
            others = 0
            for x in after_end:
                if x["sender_id"] == me.id:
                    # Своё без цитаты засчитываем, только если между ними никто не писал:
                    # иначе это могла быть реплика кому-то другому.
                    followed = x.get("reply_to") in ids or (not x.get("reply_to") and others == 0)
                    break
                others += 1
                if others > 1:
                    break
            if ids & done or linked or followed or any(
                    x["sender_id"] == me.id and x["id"] > r["id"] and byid_sender(recs, x.get("reply_to")) == sid
                    for x in recs):
                continue
            target = series[-1]
            latest_direct[sid] = max(latest_direct.get(sid, 0), target["id"])
            partners[sid] = now
            explicit.append(target["id"])  # обращение было явным: упоминание или ответ на его реплику
            key = f"direct:{sid}"
            reason = f"тебе пишет {target['name']} (сообщение #{target['id']}) — ответь ему"
            pending[key] = spawn(respond(key, SimpleNamespace(id=target["id"], sender_id=sid), reason, True, False))
            log.info("%s: после перезапуска отвечаю на #%s от %s", title, target["id"], target["name"])

    recover()

    async def say_here(to: int, gist: str, literal: bool, from_owner: bool = False) -> dict:
        """Написать человеку в этом чате: дословно или своими словами (тогда — ответом на его последнее сообщение)."""
        if wipe.busy():
            return {"ok": False, "error": "Идёт очистка аккаунта — бот пока ничего не пишет"}
        last = next((r for r in reversed(feed) if r.get("sender_id") == to), None)
        if not last:
            got = ubdb.by_sender(chat, to, 1)
            last = got[-1] if got else None
        if literal:
            if topics is not None and last:
                TOPIC.set(last.get("topic", GENERAL_TOPIC))
            m = await c.send_message(entity, gist[:4000], reply_to=last["id"] if last else None, parse_mode=None)
            rec = _record(m, me)
            ubdb.add(chat, rec)
            feed_add(rec)
            if last:   # дословно из админки — это ответ владельца: сам бот на это сообщение уже не отвечает
                owner_answered.add(last["id"])
            log.info("%s: по просьбе из админки написала %s дословно", title, last["name"] if last else to)
            return {"ok": True, "sent": gist}
        if not last:
            return {"ok": False, "error": "Этот человек ещё не писал в этом чате — своими словами ей не на что ответить. "
                                          "Выберите «дословно»."}
        who = re.sub(r"\s*\(@\w+\)$", "", last["name"] or "")
        owner = re.sub(r"\s*\(@\w+\)$", "", owner_name()) or "хозяин"
        if from_owner:
            reason = (f"{owner} (твой хозяин) просит тебя написать {who} — ответом на его сообщение #{last['id']}. "
                      f"Что передать: «{gist}». Напиши это ему своими словами и в своей манере, прямо обращаясь к нему; "
                      "можно сказать, что это от хозяина. Смысл передай точно. Это обязательно: SKIP нельзя.")
        else:
            reason = (f"Ты сама решила написать {who} — ответом на его сообщение #{last['id']}. Что сказать: «{gist}». "
                      "Напиши это ему своими словами и в своей манере, прямо обращаясь к нему, как будто это твоя мысль. "
                      "НЕ говори и не намекай, что тебя кто-то попросил или велел, и не упоминай хозяина, если его нет в "
                      "том, что сказать. Смысл передай точно. Это обязательно: SKIP нельзя.")
        before = {r["id"] for r in feed if r["sender_id"] == me.id}
        await respond(f"say:{to}", SimpleNamespace(id=last["id"], sender_id=to), reason, True, False)
        mine = [r for r in feed if r["sender_id"] == me.id and r["id"] not in before]
        if not mine:
            return {"ok": False, "error": "Модель не ответила или промолчала — попробуйте ещё раз"}
        log.info("%s: по просьбе из админки написала %s", title, who)
        return {"ok": True, "sent": "\n".join(r["text"] or r["media"] for r in mine)}
    SAY[path.stem] = say_here

    async def note_now(note_id: int) -> dict:
        n = next((x for x in notes_load(chat) if x.get("id") == int(note_id)), None)
        if not n:
            return {"ok": False, "error": "Такой подсказки нет (или её срок вышел)"}
        last = next((r for r in reversed(topic_view(feed)) if r["sender_id"] != me.id and not is_bot(r)), None)
        if not last:
            return {"ok": False, "error": "В чате пока нечего продолжать — пусть кто-нибудь напишет"}
        reason = (f"Никто тебя не звал. Вставь реплику в общий разговор — так, чтобы естественно, к слову, вкинуть вот "
                  f"это: «{n['text']}». Своими словами, в своей манере, как будто сам(а) вспомнил(а) или узнал(а); не "
                  "говори, что тебе сказали или попросили. Можно ответом на сообщение, к которому это ближе всего. "
                  "SKIP нельзя.")
        before = {r["id"] for r in feed if r["sender_id"] == me.id}
        await respond(f"note:{n['id']}", SimpleNamespace(id=last["id"], sender_id=last["sender_id"]), reason, True, False)
        mine = [r for r in feed if r["sender_id"] == me.id and r["id"] not in before]
        if not mine:
            return {"ok": False, "error": "Модель не ответила или промолчала — попробуйте ещё раз"}
        items = notes_load(chat)
        for x in items:
            if x.get("id") == n["id"] and x.get("mode") == "drop":
                x["used"] = int(time.time())
        notes_save(chat, items)
        return {"ok": True, "sent": "\n".join(r["text"] or r["media"] for r in mine)}
    NOTE_NOW[path.stem] = note_now

    greet_flag = DATA / f"greet_{path.stem}"

    reply_flag = DATA / f"reply_{path.stem}"  # файл с id сообщений через пробел — ответить именно на них

    def reply_to_ids() -> None:
        try:
            ids = [int(x) for x in reply_flag.read_text().split()]
        except (OSError, ValueError):
            ids = []
        reply_flag.unlink(missing_ok=True)
        for i in ids:
            r = next((x for x in feed if x["id"] == i), None)
            if not r or r["sender_id"] == me.id or is_bot(r):
                log.info("%s: ответ по заказу на #%s: сообщения нет в ленте", title, i)
                continue
            key = f"direct:{r['sender_id']}:{i}"
            reason = (f"{r['name']} написал о тебе или тебе (сообщение #{i}), а ты пропустил — ответь на это "
                      "сообщение сейчас, по существу того, что он сказал или спросил")
            pending[key] = spawn(respond(key, SimpleNamespace(id=i), reason, True, False))
            log.info("%s: ответ по заказу на #%s от %s", title, i, r["name"])

    async def watch_greet() -> None:
        while True:
            if greet_flag.exists():
                greet_flag.unlink(missing_ok=True)
                greet()
            if reply_flag.exists():
                reply_to_ids()
            await asyncio.sleep(10)

    if os.getenv("USERBOT_GREET", "1") == "1":
        greet()
    spawn(watch_greet())

    log.info("%s: слушаю (шанс %.0f%%, пауза %d c, максимум %d/час)",
             title, CHANCE * 100, cooldown, MAX_PER_HOUR)
    return entity, path


async def password_only(password: str) -> None:
    """Второй шаг входа по QR, если на аккаунте облачный пароль."""
    c = client()
    await c.connect()
    try:
        await c.sign_in(password=password)
        me = await c.get_me()
        print(f"ok {me.first_name} @{me.username} {me.id}")
    finally:
        await c.disconnect()


async def history_only() -> None:
    """Собирает историю выбранных чатов (последние TAIL сообщений у новых) без запуска самого бота."""
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            sys.exit("аккаунт не вошёл")
        for group in [g.strip() for g in GROUP.split(",") if g.strip()]:
            try:
                entity = await join(c, group)
                await download_history(c, entity)
            except Exception as exc:  # noqa: BLE001 — один чат не должен срывать остальные
                log.warning("история %s: %s", group, str(exc)[:150] or type(exc).__name__)
    finally:
        await c.disconnect()


async def whoami() -> None:
    """Печатает JSON: вошёл ли аккаунт и кто он."""
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            print(json.dumps({"ok": False}))
            return
        me = await c.get_me()
        print(json.dumps({"ok": True, "id": me.id, "name": " ".join(filter(None, [me.first_name, me.last_name])),
                          "username": me.username or ""}, ensure_ascii=False))
    finally:
        await c.disconnect()


async def dialogs() -> None:
    """Печатает JSON-список групп аккаунта, куда он может писать (для выбора чатов в админке)."""
    c = client()
    await c.connect()
    try:
        out = []
        if await c.is_user_authorized():
            async for d in c.iter_dialogs():
                e = d.entity
                if not (d.is_group or d.is_channel) or getattr(e, "left", False) or getattr(e, "deactivated", False):
                    continue
                rights = getattr(e, "default_banned_rights", None)
                channel = bool(getattr(e, "broadcast", False))
                out.append({"id": d.id, "title": d.name or "?", "username": getattr(e, "username", None) or "",
                            "members": getattr(e, "participants_count", None) or 0, "kind": "channel" if channel else "group",
                            "can_write": bool(getattr(e, "creator", False) or getattr(e, "admin_rights", None)) if channel
                            else not (rights and rights.send_messages)})
        print(json.dumps(out, ensure_ascii=False))
    finally:
        await c.disconnect()


async def log_out() -> None:
    c = client()
    await c.connect()
    try:
        if await c.is_user_authorized():
            await c.log_out()
        print("ok")
    finally:
        await c.disconnect()


async def qr_login() -> None:
    """Вход по QR-коду, для админки. Состояние пишет в DATA/qr.json: ссылка и картинка кода (обновляются,
    когда код устаревает), затем «нужен пароль» (ждёт его в DATA/qr_password) и итог с аккаунтом и списком групп."""
    import io
    import qrcode
    import qrcode.image.svg
    state_file, pass_file = DATA / "qr.json", DATA / "qr_password"

    def put(**state) -> None:
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": time.time(), **state}, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(state_file)

    pass_file.unlink(missing_ok=True)
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            qr = await c.qr_login()
            deadline = time.time() + 300  # ждём сканирования не дольше 5 минут
            while True:
                buf = io.BytesIO()
                qrcode.make(qr.url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2).save(buf)
                put(status="scan", url=qr.url, svg=buf.getvalue().decode(), expires=qr.expires.timestamp())
                try:
                    await qr.wait(max(5, min(qr.expires.timestamp() - time.time(), deadline - time.time())))
                    break
                except asyncio.TimeoutError:
                    if time.time() >= deadline:
                        put(status="timeout")
                        return
                    await qr.recreate()
                except SessionPasswordNeededError:
                    put(status="password")
                    ok = False
                    for attempt in range(5):  # пароль вводят на странице; до пяти попыток, по 3 минуты на каждую
                        waited = 0
                        while not pass_file.exists() and waited < 180:
                            await asyncio.sleep(1)
                            waited += 1
                        if not pass_file.exists():
                            put(status="timeout")
                            return
                        password = pass_file.read_text(encoding="utf-8")
                        pass_file.unlink(missing_ok=True)
                        try:
                            await c.sign_in(password=password)
                            ok = True
                            break
                        except Exception as exc:  # noqa: BLE001
                            put(status="password", error="Неверный пароль" if "Password" in type(exc).__name__
                                else f"Не получилось: {type(exc).__name__}")
                    if not ok:
                        put(status="error", error="Пароль не подошёл")
                        return
                    break
        me = await c.get_me()
        groups = []
        async for d in c.iter_dialogs():
            e = d.entity
            if not (d.is_group or d.is_channel) or getattr(e, "left", False) or getattr(e, "deactivated", False):
                continue
            rights = getattr(e, "default_banned_rights", None)
            channel = bool(getattr(e, "broadcast", False))
            groups.append({"id": d.id, "title": d.name or "?", "username": getattr(e, "username", None) or "",
                           "members": getattr(e, "participants_count", None) or 0, "kind": "channel" if channel else "group",
                           "can_write": bool(getattr(e, "creator", False) or getattr(e, "admin_rights", None)) if channel
                           else not (rights and rights.send_messages)})
        put(status="ok", dialogs=groups,
            account={"ok": True, "id": me.id, "name": " ".join(filter(None, [me.first_name, me.last_name])),
                     "username": me.username or ""})
    except Exception as exc:  # noqa: BLE001
        put(status="error", error=f"{type(exc).__name__}: {str(exc)[:150]}")
    finally:
        pass_file.unlink(missing_ok=True)
        await c.disconnect()


async def join_chat(link: str) -> None:
    """Добавляет чат по ссылке или @username и печатает JSON с ним (для админки): в группу и канал
    вступает (у канала заодно — в чат обсуждений, если он есть), человека просто находит — для лички."""
    from telethon import utils as _tl_utils
    from telethon.tl.functions.channels import GetFullChannelRequest
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            print(json.dumps({"ok": False, "error": "Сначала войдите в аккаунт"}, ensure_ascii=False))
            return
        try:
            if not _invite_hash(link):
                probe = await c.get_entity(link.rsplit("/", 1)[-1].lstrip("@"))
                if not hasattr(probe, "title"):  # это человек: вступать некуда, добавляем как личный чат
                    if getattr(probe, "bot", False):
                        print(json.dumps({"ok": False, "error": "Это бот — с ботами он не переписывается"}, ensure_ascii=False))
                        return
                    print(json.dumps({"ok": True, "kind": "user", "id": probe.id, "username": probe.username or "",
                                      "title": " ".join(filter(None, [probe.first_name, probe.last_name])) or "?"},
                                     ensure_ascii=False))
                    return
            e = await join(c, link)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            why = {"InviteHashExpiredError": "ссылка-приглашение устарела", "InviteHashInvalidError": "ссылка-приглашение неверная",
                   "UsernameNotOccupiedError": "чата с таким именем нет", "UsernameInvalidError": "неверное имя чата",
                   "ChannelPrivateError": "чат закрытый — нужна ссылка-приглашение", "InviteRequestSentError":
                   "заявка на вступление отправлена — ждите, пока её одобрят, потом нажмите «Обновить список»",
                   "ChannelsTooMuchError": "аккаунт состоит в слишком большом числе чатов", "FloodWaitError":
                   "Telegram просит подождать, попробуйте позже", "UserBannedInChannelError": "аккаунт в этом чате забанен",
                   "ValueError": "чат не найден — проверьте ссылку"}.get(name, name)
            print(json.dumps({"ok": False, "error": why}, ensure_ascii=False))
            return
        out = {"ok": True, "kind": "channel" if getattr(e, "broadcast", False) else "group",
               "id": _tl_utils.get_peer_id(e), "title": getattr(e, "title", "?")}
        if out["kind"] == "channel":
            # Писать под постами канала можно только в его чате обсуждений — вступаем и туда.
            try:
                full = await c(GetFullChannelRequest(e))
                if full.full_chat.linked_chat_id:
                    linked = next((x for x in full.chats if x.id == full.full_chat.linked_chat_id), None)
                    if linked is not None:
                        await c(JoinChannelRequest(linked))
                        out["linked"] = {"id": _tl_utils.get_peer_id(linked), "title": getattr(linked, "title", "?")}
            except Exception as exc:  # noqa: BLE001
                out["linked_error"] = type(exc).__name__
        print(json.dumps(out, ensure_ascii=False))
    finally:
        await c.disconnect()


async def profile(req_path: str | None) -> None:
    """Читает или меняет профиль аккаунта (имя, фамилия, «о себе», @имя, аватар) — для админки.
    Запрос — JSON-файл: только те поля, которые надо изменить. Печатает JSON с итоговым профилем и ошибками."""
    from telethon.tl.functions.account import UpdateProfileRequest, UpdateUsernameRequest
    from telethon.tl.functions.photos import UploadProfilePhotoRequest
    from telethon.tl.functions.users import GetFullUserRequest
    req = json.loads(Path(req_path).read_text(encoding="utf-8")) if req_path else {}
    errors = []
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            print(json.dumps({"ok": False, "errors": ["Сначала войдите в аккаунт"]}, ensure_ascii=False))
            return
        names = {k: req[k] for k in ("first_name", "last_name", "about") if k in req}
        if names:
            try:
                await c(UpdateProfileRequest(**names))
            except Exception as exc:  # noqa: BLE001
                errors.append({"FirstnameInvalidError": "Имя не подходит", "AboutTooLongError": "«О себе» слишком длинное",
                               "FloodWaitError": "Telegram просит подождать — имя меняли слишком часто"}
                              .get(type(exc).__name__, f"Имя и «о себе»: {type(exc).__name__}"))
        if "username" in req:
            try:
                await c(UpdateUsernameRequest(req["username"]))
            except Exception as exc:  # noqa: BLE001
                kind = type(exc).__name__
                if kind != "UsernameNotModifiedError":
                    errors.append({"UsernameOccupiedError": "Это @имя уже занято", "UsernameInvalidError": "Такое @имя нельзя: "
                                   "5–32 символа, латиница, цифры и подчёркивание, начинается с буквы",
                                   "UsernamePurchaseAvailableError": "Это @имя продаётся на Fragment, просто так его не взять",
                                   "FloodWaitError": "Telegram просит подождать — @имя меняли слишком часто"}
                                  .get(kind, f"@имя: {kind}"))
        if req.get("photo"):
            try:
                await c(UploadProfilePhotoRequest(file=await c.upload_file(req["photo"])))
            except Exception as exc:  # noqa: BLE001
                errors.append({"PhotoCropSizeSmallError": "Картинка слишком маленькая", "ImageProcessFailedError":
                               "Telegram не смог обработать картинку", "FloodWaitError": "Telegram просит подождать"}
                              .get(type(exc).__name__, f"Аватар: {type(exc).__name__}"))
        me = await c.get_me()
        full = await c(GetFullUserRequest(me))
        print(json.dumps({"ok": not errors, "errors": errors, "id": me.id, "first_name": me.first_name or "",
                          "last_name": me.last_name or "", "username": me.username or "",
                          "about": full.full_user.about or "", "has_photo": bool(me.photo),
                          "name": " ".join(filter(None, [me.first_name, me.last_name]))}, ensure_ascii=False))
    finally:
        await c.disconnect()


async def resolve_user(who: str) -> None:
    """Находит человека по @имени или ID и печатает JSON (для поиска в админке). Ничего не меняет."""
    c = client()
    await c.connect()
    try:
        if not await c.is_user_authorized():
            print(json.dumps({"ok": False, "error": "Сначала войдите в аккаунт"}, ensure_ascii=False))
            return
        key = who.strip().lstrip("@")
        try:
            e = await c.get_entity(int(key) if key.isdigit() else key)
        except Exception as exc:  # noqa: BLE001
            why = {"UsernameNotOccupiedError": "такого @имени нет", "UsernameInvalidError": "неверное @имя",
                   "ValueError": "не найден: по ID Telegram отдаёт только тех, кого аккаунт уже встречал",
                   "FloodWaitError": "Telegram просит подождать, попробуйте позже"}.get(type(exc).__name__, type(exc).__name__)
            print(json.dumps({"ok": False, "error": why}, ensure_ascii=False))
            return
        if hasattr(e, "title"):
            print(json.dumps({"ok": False, "error": "это чат или канал, а не человек"}, ensure_ascii=False))
            return
        name = " ".join(filter(None, [e.first_name, e.last_name])) or "?"
        print(json.dumps({"ok": True, "id": str(e.id), "username": e.username or "", "bot": bool(e.bot),
                          "name": name + (f" (@{e.username})" if e.username else "")}, ensure_ascii=False))
    finally:
        await c.disconnect()


def _cli_password(arg: str | None) -> str | None:
    """Облачный пароль для sign-in/password. «-» — прочитать первую строку stdin: так его передаёт админка,
    потому что аргументы процесса видны всем в ps. Пароль прямо в аргументе ещё принимается (ручной запуск),
    но лучше так не делать."""
    if arg != "-":
        return arg
    line = sys.stdin.readline()
    return line[:-1] if line.endswith("\n") else line or None


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "resolve" and len(sys.argv) > 2:
        return asyncio.run(resolve_user(sys.argv[2]))
    if cmd == "profile":
        return asyncio.run(profile(sys.argv[2] if len(sys.argv) > 2 else None))
    if cmd == "join" and len(sys.argv) > 2:
        return asyncio.run(join_chat(sys.argv[2]))
    if cmd == "qr-login":
        return asyncio.run(qr_login())
    if cmd == "whoami":
        return asyncio.run(whoami())
    if cmd == "dialogs":
        return asyncio.run(dialogs())
    if cmd == "logout":
        return asyncio.run(log_out())
    if cmd == "send-code":
        asyncio.run(send_code())
    elif cmd == "sign-in":
        asyncio.run(sign_in(sys.argv[2], _cli_password(sys.argv[3] if len(sys.argv) > 3 else None)))
    elif cmd == "password":
        asyncio.run(password_only(_cli_password(sys.argv[2] if len(sys.argv) > 2 else "-") or ""))
    elif cmd == "history":
        asyncio.run(history_only())
    elif cmd == "run":
        asyncio.run(run())
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
