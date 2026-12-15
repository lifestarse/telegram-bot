"""Telegram-бот на aiogram 3 с Gemini в качестве мозга.

Запуск:  python bot.py
"""
# Первым делом, до тяжёлых импортов и потоков: настройка malloc против
# фрагментации кучи большими буферами (картинки, base64). См. memtune.py.
import memtune  # noqa: F401
import asyncio
import contextlib
import io
import logging
from contextlib import asynccontextmanager
import os
import re
import shutil
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, Message, ReplyParameters
from google.genai import types

import antispam
import secretary
import gemini_client
import incoming
import inline
import msgctx
import overrides
import storage
import tools
from config import (
    FILES_DIR,
    HISTORY_MAX_TOKENS,
    PHOTO_MAX_BYTES,
    PID_FILE,
    REMINDER_TICK_SECONDS,
    TYPING_REFRESH_SECONDS,
    TELEGRAM_TOKEN,
    TG_MESSAGE_LIMIT,
    OWNER_IDS,
    estimate_tokens,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bot")
# Потолок на весь ответ (вместе с инструментами): зависший запрос держал бы
# очередь чата, и все следующие сообщения ждали бы без конца.
ANSWER_TIMEOUT = int(os.getenv("ANSWER_TIMEOUT", "420"))


async def _ask_until(request, chat_id: int):
    """gemini_client.ask() с потолком ANSWER_TIMEOUT.

    Пока в этом чате пишется большой текст (write_long_text пишет до полного готова,
    у него свой аварийный потолок), обычный потолок не действует: иначе книга
    обрывалась бы на седьмой минуте вместе с ответом.
    """
    import longtext

    task = asyncio.ensure_future(gemini_client.ask(request))
    deadline = time.monotonic() + ANSWER_TIMEOUT
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=10)
            if done:
                return task.result()
            if longtext.is_running(chat_id):
                deadline = time.monotonic() + ANSWER_TIMEOUT   # после книги — обычный запас на ответ
            elif time.monotonic() >= deadline:
                raise asyncio.TimeoutError
    finally:
        if not task.done():
            task.cancel()

bot = Bot(TELEGRAM_TOKEN, default=DefaultBotProperties(parse_mode=None))
dp = Dispatcher()
# Антиспам стоит до всех обработчиков: лишнее сообщение не дойдёт до модели.
dp.message.outer_middleware(antispam.AntiSpamMiddleware())
# Режим секретаря (Telegram Business): ответы в личных чатах владельца.
dp.include_router(secretary.router)
# Инлайн-режим: «@бот вопрос» в любом чате.
dp.include_router(inline.router)

# chat_id -> список сообщений диалога. В памяти для скорости, на диске
# (storage) — чтобы контекст пережил перезапуск. Наполняется в main().
# Реплики — компактные storage.Msg (могут встречаться и types.Content); в модель — через storage.as_contents.
history: dict[int, list] = defaultdict(list)

# Сообщения одного чата обрабатываются по одному и по порядку: aiogram запускает
# каждый апдейт отдельной задачей, и раньше параллельные ответы перемешивали
# историю (вопросы отдельно, ответы не к тем вопросам). Каждое сообщение сразу
# встаёт во входящую очередь чата, а кто захватил замок — отвечает одним запросом
# на всё, что успело накопиться (серия реплик, файл и вопрос к нему).
_chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_inbox: dict[int, list[dict]] = defaultdict(list)   # chat_id -> [{"msg": Message, "text": str | None}]
# Запись в историю — под коротким замком и только если с начала ответа её не
# очищали (/clear, /start увеличивают эпоху): иначе стёртый вопрос возвращался.
_write_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_epoch: dict[int, int] = defaultdict(int)


def _author(message: Message):
    chat = message.sender_chat
    return ("chat", chat.id) if chat else ("user", message.from_user.id if message.from_user else 0)


def _enqueue(message: Message, text: str | None) -> dict:
    """Ставит сообщение в очередь чата. Вызывать до первого await в обработчике:
    так очередь и замок идут в порядке прихода апдейтов. Эпоха — на момент
    прихода: сообщение, отправленное до /clear, не должно попасть в новую историю."""
    chat_id = message.chat.id
    slot = {"msg": message, "text": text, "epoch": _epoch[chat_id], "author": _author(message), "parts": []}
    _inbox[chat_id].append(slot)
    return slot


def _take_ready(chat_id: int) -> list[dict]:
    """Забирает из начала очереди всё, что уже готово (файлы ещё могут скачиваться),
    от одного автора и из одной эпохи. В группе реплики разных людей не склеиваются:
    иначе бот отвечал бы на чужие вопросы одним сообщением реплаем последнему."""
    queue = _inbox[chat_id]
    taken = []
    while queue and queue[0]["text"] is not None:
        if taken and (queue[0]["author"] != taken[0]["author"] or queue[0]["epoch"] != taken[0]["epoch"]):
            break
        taken.append(queue.pop(0))
    if not queue:
        _inbox.pop(chat_id, None)
    return taken


def _drop(chat_id: int, slot: dict) -> None:
    try:
        _inbox[chat_id].remove(slot)
    except ValueError:
        pass


async def _process(message: Message, slot: dict, prepare=None) -> None:
    """Ждёт своей очереди в чате и отвечает. prepare — для файла и голосового:
    скачать/расшифровать уже под замком (чтобы следующий текст не обогнал) и
    заполнить slot["text"]. Если он не заполнен (сбой, отмена), место снимается —
    иначе неготовое место в голове очереди навсегда остановило бы чат."""
    chat_id = message.chat.id
    lock = _chat_locks[chat_id]
    try:
        # Пока ждём своей очереди за долгим ответом — «печатает», чтобы не казалось,
        # что бот завис.
        waiting = typing(chat_id) if lock.locked() else contextlib.nullcontext()
        async with waiting:
            await lock.acquire()
        try:
            if prepare is not None:
                await prepare()
            if slot["text"] is not None:
                items = _take_ready(chat_id)
                if items:
                    if len(items) > 1:
                        log.info("chat %s: склеиваю %s сообщений в один запрос", chat_id, len(items))
                    await handle_text(items[-1]["msg"], "\n\n".join(i["text"] for i in items),
                                      epoch=items[0]["epoch"], count=len(items),
                                      parts=[p for i in items for p in i.get("parts") or []])
                # пусто — уже ответили вместе с более ранним сообщением
        finally:
            lock.release()
    finally:
        if slot["text"] is None:
            _drop(chat_id, slot)


def _tokens(content: types.Content) -> int:
    """Размер реплики в токенах (оценка живёт в config — её же использует клиент)."""
    return sum(estimate_tokens(part.text or "") for part in (content.parts or []))


def trim_history(chat_history: list[types.Content]) -> None:
    """Оставляет последние HISTORY_MAX_TOKENS токенов, отбрасывая старое начало.

    Считаем с конца: свежие реплики важнее. Правит список на месте.
    """
    total = 0
    keep_from = len(chat_history)
    for i in range(len(chat_history) - 1, -1, -1):
        total += _tokens(chat_history[i])
        if total > HISTORY_MAX_TOKENS and i != len(chat_history) - 1:
            break
        keep_from = i

    # Диалог должен начинаться с реплики пользователя: висящий в начале ответ
    # модели выглядит как ответ на неизвестный вопрос и путает её.
    while keep_from < len(chat_history) and chat_history[keep_from].role == "model":
        keep_from += 1

    if keep_from:
        del chat_history[:keep_from]


_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
_VIDEO_EXT = {".mp4", ".mov", ".m4v"}
_AUDIO_EXT = {".mp3", ".ogg", ".m4a", ".flac", ".wav"}


async def send_file(message: Message, item: dict, data: bytes) -> None:
    """Отправляет файл подходящим типом: фото, видео, аудио или документ.

    Медиа показывается в чате превью, документ — просто карточкой. Но у фото
    лимит Telegram всего 10 МБ против 50 МБ у документа, поэтому крупные
    картинки уходят документом — это не теряет качество, только вид карточки.
    """
    # Байты, а не путь: файл уже прочитан и проверен (tools.read_generated).
    file = BufferedInputFile(data, filename=item["name"])
    ext = item["path"].suffix.lower() or Path(item["name"]).suffix.lower()
    size = len(data)

    if ext in _PHOTO_EXT and size <= PHOTO_MAX_BYTES:
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
        await message.answer_photo(file)
    elif ext in _VIDEO_EXT:
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
        await message.answer_video(file)
    elif ext in _AUDIO_EXT:
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VOICE)
        await message.answer_audio(file)
    else:
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_DOCUMENT)
        await message.answer_document(file)


def strip_markdown(text: str) -> str:
    """Убирает разметку, которую Telegram покажет как есть.

    Промпт просит не использовать markdown, но резервные провайдеры
    (DeepSeek, gpt-oss) держат это правило хуже Gemini — приходится чистить
    на выходе, иначе пользователь видит звёздочки и решётки.
    """
    # Блоки кода не трогаем: внутри разметка может быть частью кода.
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        chunk = parts[i]
        chunk = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", chunk, flags=re.S)
        chunk = re.sub(r"\*\*(.+?)\*\*", r"\1", chunk, flags=re.S)
        chunk = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"\1", chunk)
        chunk = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", chunk)  # заголовки
        chunk = re.sub(r"(?m)^\s*[-*]\s{3,}", "- ", chunk)
        chunk = _flatten_tables(chunk)
        parts[i] = chunk
    return "```".join(parts)


def _flatten_tables(text: str) -> str:
    """Разворачивает markdown-таблицы в строки.

    В Telegram таблица превращается в кашу из палок и дефисов: моноширинного
    режима нет, колонки разъезжаются. Читаемее отдать те же данные строками.
    """
    out = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not (stripped.startswith("|") and stripped.count("|") >= 2):
            out.append(line)
            continue

        cells = [c.strip() for c in stripped.strip("|").split("|")]
        # Разделитель шапки (|---|---|) выбрасываем целиком.
        if all(set(c) <= set("-: ") for c in cells if c):
            continue

        cells = [c for c in cells if c]
        if not cells:
            continue
        # Первая ячейка — подпись строки, остальные к ней пояснением.
        out.append(f"- {cells[0]}" if len(cells) == 1 else f"- {cells[0]}: {' | '.join(cells[1:])}")
    return "\n".join(out)


@asynccontextmanager
async def typing(chat_id: int, action: str = ChatAction.TYPING):
    """Держит статус «печатает» всё время работы блока.

    Telegram гасит индикатор через 5 секунд, а ответ у нас занимает
    и минуту — поэтому обновляем его фоновой задачей, пока идёт работа.
    """

    async def keep_alive():
        while True:
            try:
                await bot.send_chat_action(chat_id, action)
            except Exception as exc:  # noqa: BLE001 — статус не важнее ответа
                log.debug("Статус не обновился: %s", exc)
            await asyncio.sleep(TYPING_REFRESH_SECONDS)

    task = asyncio.create_task(keep_alive())
    try:
        yield
    finally:
        task.cancel()
        # Дожидаемся отмены, иначе задача может успеть отправить статус
        # уже после ответа — и «печатает» повиснет на пустом месте.
        try:
            await task
        except asyncio.CancelledError:
            pass


sender_name = msgctx.sender_name  # прежнее имя: им пользуются и другие места


def with_author(message: Message, body: str) -> str:
    """Подпись автора (в группе) и контекст ответа/пересылки вокруг текста.

    В группе подписываем автора: иначе реплики нескольких участников
    сливаются в один поток, и модель не понимает, кто к ней обращается
    и кому отвечать. В личке подпись не нужна — собеседник один.
    Через эту же функцию идут документы и голосовые — раньше у них автора не было.
    """
    # Что модель иначе не увидит: на какое сообщение ответили и что переслано.
    ctx = msgctx.context_lines(message, {bot.id})
    if ctx:
        body = f"{ctx}\n{body}"
    if message.chat.type == "private":
        return body
    return f"[{sender_name(message)}]: {body}"


def format_incoming(message: Message) -> str:
    """Готовит текст сообщения для модели."""
    return with_author(message, message.text or "")


def _visible(text: str) -> bool:
    """Есть ли в тексте видимые символы. str.strip() не убирает невидимые вроде U+200B,
    а Telegram такой текст отклоняет как пустой."""
    return any(unicodedata.category(ch)[0] not in "CZ" for ch in text or "")


def split_message(text: str) -> list[str]:
    """Режет длинный ответ на куски, влезающие в лимит Telegram."""
    return [text[i : i + TG_MESSAGE_LIMIT] for i in range(0, len(text), TG_MESSAGE_LIMIT)] or [""]


async def forget(chat_id: int) -> bool:
    """Стирает историю чата. Не ждёт текущего ответа (он может идти минутами):
    увеличивает эпоху, и уже начатый ответ потом не запишется в историю."""
    async with _write_locks[chat_id]:
        _epoch[chat_id] += 1
        history.pop(chat_id, None)
        return await storage.clear(chat_id)


_NOT_ERASED = ("Из памяти историю убрал, но стереть её с диска не получилось — после перезапуска она "
               "может вернуться. Попробуй /clear ещё раз чуть позже.")


@dp.message(CommandStart())
async def on_start(message: Message) -> None:
    if (message.text or "").split()[1:] == ["inline"]:
        # Сюда приводит подсказка над пустой инлайн-выдачей («/start inline»): это не просьба начать
        # заново, и стирать переписку из-за неё нельзя.
        await message.answer("Чтобы спросить меня в любом чате, набери там моё имя через @ и вопрос после него.")
        return
    erased = await forget(message.chat.id)
    log.info("chat %s: /start — история очищена", message.chat.id)
    if not erased:
        await message.answer(_NOT_ERASED)
    await message.answer(
        "Привет! Я бот на Gemini — просто напиши мне вопрос.\n\n"
        "/reset — очистить историю диалога\n"
        "/help — что я умею"
    )


@dp.message(Command("help"))
async def on_help(message: Message) -> None:
    await message.answer(
        "Пиши любой текст — отвечу через Gemini.\n"
        f"Помню последние ~{HISTORY_MAX_TOKENS // 1000}K токенов диалога — контекст "
        "сохраняется на диск и переживает перезапуск.\n"
        "Если сильная модель упирается в лимит — автоматически перехожу на следующую.\n"
        "/clear — стереть историю этого чата (то же самое /reset).\n"
        "/stats — сколько помню в этом чате.\n"
        "/model, /reload — служебные, только для владельца."
    )


@dp.message(Command("clear", "reset"))
async def on_clear(message: Message) -> None:
    """Забывает переписку этого чата — и в памяти, и на диске.

    Считаем удалённое до очистки: пользователь должен видеть, что именно
    потерял, ведь вернуть это уже нельзя.
    """
    chat_id = message.chat.id
    in_memory = len(history.get(chat_id, []))
    on_disk, _, _ = await storage.chat_stats(chat_id)

    if not await forget(chat_id):
        await message.answer(_NOT_ERASED)
        return
    log.info("chat %s: история очищена (%s сообщений)", chat_id, on_disk)

    if not on_disk and not in_memory:
        await message.answer("История и так пуста — забывать нечего.")
        return

    await message.answer(
        f"История очищена: удалено {on_disk} сообщений "
        f"(в контексте было {in_memory}).\n"
        "Напоминания это не затрагивает. Присланные и созданные файлы удаляются сами "
        f"примерно через {max(1, GENERATED_MAX_AGE // 60)} мин после последнего изменения."
    )


def _is_owner(message: Message) -> bool:
    """Пишет ли владелец бота (OWNER_IDS). Пустой OWNER_IDS — владельца нет, служебное закрыто всем."""
    user = message.from_user
    return user is not None and user.id in OWNER_IDS


_OWNER_ONLY = "Эта команда только для владельца бота."


@dp.message(Command("model"))
async def on_model(message: Message) -> None:
    # Список моделей, паузы ключей и состояние песочницы — внутренности, посторонним их видеть незачем.
    if not _is_owner(message):
        await message.answer(_OWNER_ONLY)
        return
    await message.answer("Состояние моделей:\n" + gemini_client.status())


@dp.message(Command("stats"))
async def on_stats(message: Message) -> None:
    chat_history = history.get(message.chat.id, [])
    tokens = sum(_tokens(c) for c in chat_history)
    text = (f"В этом чате помню {len(chat_history)} сообщений, "
            f"примерно {tokens} токенов из {HISTORY_MAX_TOKENS}.")
    # Общие цифры по всем чатам выдают, сколько у бота собеседников и переписки, — это только владельцу.
    if _is_owner(message):
        total, chats = storage.stats()
        text += f"\nВсего на диске: {total} сообщений из {chats} чатов."
    await message.answer(text)


@dp.message(Command("reload"))
async def on_reload(message: Message) -> None:
    """Подхватывает правки prompt.md без перезапуска процесса."""
    # Перечитывать промпт может только владелец: иначе любой дёргал бы диск и видел текст ошибок.
    if not _is_owner(message):
        await message.answer(_OWNER_ONLY)
        return
    try:
        size = gemini_client.reload_prompt()
    except Exception as exc:  # noqa: BLE001
        await message.answer(f"Не удалось перечитать промпт: {exc}")
        return
    await message.answer(f"Системный промпт перечитан ({size} символов).")


@dp.message(F.text)
async def on_text(message: Message) -> None:
    slot = _enqueue(message, format_incoming(message))  # до первого await — порядок прихода
    await _process(message, slot)


async def handle_text(message: Message, user_text: str, epoch: int | None = None, count: int = 1,
                      parts: list | None = None) -> None:
    """Общий путь для всего входящего: текста, документов, голосовых.

    Документ и голосовое к этому моменту уже превращены в текст —
    дальше разницы нет. epoch — эпоха чата на момент прихода сообщения: если
    историю с тех пор очистили (/clear), пару не пишем. count — сколько
    сообщений склеено в этот запрос.
    """
    chat_id = message.chat.id
    if epoch is None:
        epoch = _epoch[chat_id]
    # Вопрос в живую историю не кладём до ответа: запрос — это снимок истории плюс
    # вопрос. При ошибке убирать нечего (раньше pop() снимал последнюю реплику,
    # а она могла быть чужой), и параллельный ответ не увидит недописанного хода.
    ask_part = gemini_client.user_part(user_text)
    if parts:
        # Картинки и ролики этого сообщения модель видит сама — только в этом запросе. В историю
        # идёт текст с их описанием: хранить медиа незачем, а смысл для следующих реплик остаётся.
        ask_part.parts.extend(parts[:6])
    # История хранится компактными storage.Msg — в Content переводим только на запрос.
    request = storage.as_contents(history[chat_id]) + [ask_part]

    # «Печатает» держим всё время работы: ответ может занять и минуту,
    # а без индикатора кажется, что бот умер.
    async with typing(chat_id):
        # Готовим контекст: сюда попадут созданные файлы, отсюда же инструменты
        # узнают, в каком чате искать по истории.
        tools.start_request(chat_id)
        gemini_client.begin_trace()
        try:
            # Потолок по времени: зависший запрос теперь держал бы замок чата, и все
            # следующие сообщения ждали бы без конца.
            answer, used_model = await _ask_until(request, chat_id)
            log.info("chat %s: ответила %s", chat_id, used_model)
        except Exception as exc:  # noqa: BLE001
            log.exception("Не удалось получить ответ")
            # Текст исключения пользователю не показываем: в нём бывают адреса провайдеров, куски ключей
            # и внутренние пути. Подробности — в журнале (log.exception выше).
            why = "модель не ответила вовремя" if isinstance(exc, asyncio.TimeoutError) else "внутренняя ошибка"
            again = ("Отправь эти сообщения ещё раз." if count > 1 else "Отправь сообщение ещё раз.")
            await _safe_answer(message, f"Не получилось ответить: {why}\n{again}")
            # Файлы, которые инструменты успели создать до сбоя, никому уже не уйдут — не копим их на диске.
            for item in tools.take_files():
                tools.discard_generated(item["path"])
            return

        files = tools.take_files()
        trace = gemini_client.take_tool_trace()

        # Модель заявила, что файл отправлен, но инструмент не вызывала: она
        # прочитала текст через open_url и решила, что дело сделано. Пользователю
        # такой ответ показывать нельзя — возвращаем модели её же промах и требуем
        # довести до конца.
        if not files and gemini_client.claims_file(answer):
            log.warning("chat %s: заявлен файл, но он не создан — прошу повторить", chat_id)
            first_answer = answer
            # В укор кладём и само задание, и вызовы инструментов первого
            # захода: без них модель на повторе видит голое «создай файл»,
            # не знает, что уже посчитано, и хватается за случайный текст —
            # так вместо продолжения задачи однажды уехал «возможности.txt».
            task = user_text if len(user_text) <= 400 else user_text[:400] + "…"
            retry = (
                request
                + trace
                + [
                    gemini_client.model_part(answer),
                    gemini_client.user_part(
                        "СТОП. Ты написал, что файл отправлен, но не вызвал ни одного "
                        "инструмента, который создаёт файлы. Прочитать страницу через "
                        "open_url — не значит отправить файл. Вызови сейчас run_python "
                        "(для вычисляемых или объёмных данных — код сам создаст файл), "
                        "save_page_text (для текста со страницы), create_file (для "
                        "своего текста) или download_file (для файла по ссылке) и "
                        "только потом отвечай. Но если пользователь файла НЕ просил — файл не "
                        "нужен: просто ответь на его вопрос обычным текстом и не упоминай файлы. Файл должен отвечать заданию "
                        f"пользователя: «{task}». Если создать его невозможно — честно "
                        "скажи об этом текстом и не упоминай отправку."
                    ),
                ]
            )
            tools.start_request(chat_id)
            gemini_client.begin_trace()
            try:
                answer, used_model = await _ask_until(retry, chat_id)
                files = tools.take_files()
                trace = trace + gemini_client.take_tool_trace()
            except Exception as exc:  # noqa: BLE001
                log.warning("chat %s: повтор не удался: %s", chat_id, exc)
            if not files and gemini_client.claims_file(answer):
                # Второй заход тоже обещает файл, которого нет. Дальше не гоняем:
                # первый ответ хотя бы по теме — отдаём его, прямо предупредив,
                # что вложения не будет.
                log.warning(
                    "chat %s: повтор файл не создал, его ответ отброшен: %.120s",
                    chat_id, answer,
                )
                answer = (
                    first_answer
                    + "\n\n(Поправка: файл к этому сообщению создать не удалось — "
                    "выше только текст.)"
                )

    # Модель могла скопировать служебную пометку из истории в свой ответ — вырезаем
    # (внутри пометки «]» не бывает: tool_note их заменяет, так что граница точная).
    answer = re.sub(r"\[Служебная пометка системы[^\]]*\]?\s*", "", answer).strip()
    empty = not _visible(answer)
    if empty:
        answer = "Готово, файл ниже." if files else ""

    # Что делали инструменты — короткой пометкой к вопросу: на следующем ходу модель
    # помнит найденные ссылки, вывод кода и содержимое файлов (раньше всё это терялось).
    note = gemini_client.tool_note(trace)

    # В историю и журнал — вопрос, пометка и ответ разом, под коротким замком и только
    # если историю за это время не очистили. Пустой ответ не пишем: модель потом
    # повторяла бы заглушку как свою реплику.
    async with _write_locks[chat_id]:
        if not answer:
            log.info("chat %s: пустой ответ — пару не сохраняю", chat_id)
        elif _epoch[chat_id] == epoch:
            chat_history = history[chat_id]
            # Компактные Msg вместо types.Content — экономия памяти (см. storage.Msg).
            chat_history.append(storage.Msg("user", user_text, *([note] if note else [])))
            chat_history.append(storage.Msg("model", answer))
            # Держим окно фиксированного объёма, иначе запросы дорожают с каждым сообщением.
            trim_history(chat_history)
            await storage.append_pair(chat_id, user_text, answer, note)
        else:
            log.info("chat %s: история очищена во время ответа — эту пару не сохраняю", chat_id)

    # Отправка не должна мешать файлам: сбой текста (сеть, флуд-лимит) раньше
    # обрывал обработчик, и вложения не уходили и не убирались.
    chunks = [c for c in split_message(strip_markdown(answer)) if _visible(c)]
    if not chunks and not files:
        chunks = ["(пустой ответ — попробуй переформулировать)"]
    reply_params = None
    if message.chat.type != "private":
        # В группе отвечаем реплаем, чтобы было видно, кому ответ.
        reply_params = ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True)
    try:
        for i, chunk in enumerate(chunks):
            await message.answer(chunk, reply_parameters=reply_params if i == 0 else None)
    except Exception as exc:  # noqa: BLE001
        log.warning("chat %s: ответ не отправился: %s", chat_id, exc)
        await _safe_answer(message, "Ответ не отправился (ошибка Telegram) — повтори вопрос.")

    # Файлы, созданные или скачанные инструментами.
    for item in files:
        # Последний рубеж: отправляем только настоящие файлы из generated/ и
        # отправляем уже прочитанные байты, а не путь — иначе файл успели бы
        # подменить ссылкой (например, на .env) между проверкой и отправкой.
        data = tools.read_generated(item["path"])
        try:
            if data is None:
                log.warning("chat %s: %s — вне generated/, ссылка или пропал; не отправляю",
                            chat_id, item["path"])
                await _safe_answer(message, f"Файл «{item['name']}» не отправлен: его нет среди созданных файлов.")
                continue
            await send_file(message, item, data)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось отправить файл %s: %s", item["name"], exc)
            await _safe_answer(message, f"Файл «{item['name']}» готов, но отправить не вышло: {exc}")
        finally:
            # На диске не копим: удаляем файл (только внутри generated/),
            # а следом пустую папку run_*.
            tools.discard_generated(item["path"])


async def _safe_answer(message: Message, text: str) -> None:
    """Служебное сообщение пользователю, которое само не роняет обработку."""
    try:
        await message.answer(text)
    except Exception as exc:  # noqa: BLE001
        log.warning("chat %s: не удалось отправить «%s»: %s", message.chat.id, text[:60], exc)


MEDIA_INLINE_MAX = 12 * 1024 * 1024   # ролик крупнее модели целиком не отдаём — берём кадр-превью


# Что Gemini принимает картинкой или роликом. Остальное (svg, bmp, psd, mkv…) прикладывать нельзя:
# запрос с таким вложением отклоняют все модели подряд, и ответ уходил резерву или не приходил вовсе.
_INLINE_MIME = {
    "image/png", "image/jpeg", "image/webp", "image/heic", "image/heif",
    "video/mp4", "video/mpeg", "video/mov", "video/quicktime", "video/avi", "video/x-flv", "video/mpg",
    "video/webm", "video/wmv", "video/3gpp",
}


async def fetch_attachment(file_id: str, size: int) -> bytes | None:
    """Скачивает вложение из Telegram. None — если слишком большое или сбой."""
    if incoming.too_big(size or 0):
        return None
    try:
        buffer = io.BytesIO()
        await bot.download(file_id, destination=buffer)
        return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001
        log.warning("Не удалось скачать вложение: %s", exc)
        return None


@dp.message(F.document & ~F.animation)   # гифка у Telegram — тоже «документ»; её смотрит on_media ниже
async def on_document(message: Message) -> None:
    """Принимает документ: сохраняет и достаёт текст для модели.

    Место в очереди занимаем сразу, а скачиваем уже под замком чата: так текст,
    отправленный следом («что в нём?»), не обгонит файл и уйдёт с ним одним запросом.
    """
    chat_id = message.chat.id
    slot = _enqueue(message, None)  # до первого await — порядок прихода

    async def prepare() -> None:
        doc = message.document
        async with typing(chat_id):
            data = await fetch_attachment(doc.file_id, doc.file_size)
        if data is None:
            if incoming.too_big(doc.file_size or 0):
                await message.answer(
                    f"Файл слишком большой ({(doc.file_size or 0) // 1024 // 1024} МБ). "
                    "Telegram отдаёт ботам не больше 20 МБ."
                )
            else:
                await message.answer("Не получилось скачать файл из Telegram. Пришли его ещё раз.")
            return
        # В отдельном потоке: разбор PDF на сотни страниц идёт десятки секунд, и всё это время бот
        # не отвечал бы ни в одном чате.
        saved = await asyncio.to_thread(incoming.save_incoming, doc.file_name or "file", data)
        path = tools.claim_file(saved, message.chat.id)
        log.info("chat %s: получен документ %s (%s КБ)", chat_id, doc.file_name, len(data) // 1024)
        try:
            body = await asyncio.wait_for(asyncio.to_thread(incoming.describe, path, message.caption or ""), 180)
        except asyncio.TimeoutError:
            body = (f"[файл {doc.file_name or 'без имени'}: разобрать содержимое за отведённое время не удалось]"
                    + (f"\n{message.caption}" if message.caption else ""))
        mime = (doc.mime_type or "").lower()
        if mime in _INLINE_MIME and len(data) <= MEDIA_INLINE_MAX:
            # Картинка или ролик, присланные файлом: модель должна их видеть, а не гадать по имени файла.
            async with typing(chat_id):
                desc = await gemini_client.describe_media(data, mime, "видео" if mime.startswith("video/") else "изображение",
                                                          gemini_client.nice_name(doc.file_name))
            slot["parts"] = [types.Part.from_bytes(data=data, mime_type=mime)]
            if desc:
                body += f"\n[что в файле: {desc}]"
        slot["text"] = with_author(message, body)

    await _process(message, slot, prepare)


@dp.message(F.voice | F.audio)
async def on_voice(message: Message) -> None:
    """Принимает голосовое: расшифровывает и дальше работает как с текстом."""
    chat_id = message.chat.id
    slot = _enqueue(message, None)  # место в очереди — сразу, расшифровка — под замком

    async def prepare() -> None:
        media = message.voice or message.audio
        async with typing(chat_id):
            data = await fetch_attachment(media.file_id, media.file_size)
            if data is None:
                await message.answer("Не смог получить аудио — возможно, оно слишком большое.")
                return
            try:
                text = await asyncio.wait_for(
                    gemini_client.transcribe(data, media.mime_type or "audio/ogg"), 120)
            except asyncio.TimeoutError:
                text = ""
        if not text:
            await message.answer("Не разобрал, что записано. Попробуй ещё раз или напиши текстом.")
            return
        log.info("chat %s: голосовое расшифровано (%s символов)", chat_id, len(text))
        slot["text"] = with_author(message, f"[голосовое сообщение] {text}")

    await _process(message, slot, prepare)


@dp.message(F.photo | F.video | F.animation | F.video_note | F.sticker)
async def on_media(message: Message) -> None:
    """Фото, видео, гифка, кружок, стикер: модель видит само изображение, а в историю идёт его описание."""
    chat_id = message.chat.id
    slot = _enqueue(message, None)

    async def prepare() -> None:
        kind, mime, file_id, size, thumb = "фото", "image/jpeg", None, 0, None
        if message.photo:
            ph = message.photo[-1]
            file_id, size = ph.file_id, ph.file_size or 0
        elif message.sticker:
            st = message.sticker
            kind = f"стикер {st.emoji or ''}".strip()
            if st.is_animated or st.is_video:      # анимированный — смотрим его картинку-превью
                thumb = st.thumbnail
            else:
                file_id, size, mime = st.file_id, st.file_size or 0, "image/webp"
        else:
            media = message.video or message.animation or message.video_note
            kind = "гифка" if message.animation else "кружок" if message.video_note else "видео"
            mime = getattr(media, "mime_type", None) or "video/mp4"
            file_id, size, thumb = media.file_id, media.file_size or 0, getattr(media, "thumbnail", None)
            if size > MEDIA_INLINE_MAX:
                file_id = None                     # слишком большой — хватит кадра
        data = None
        async with typing(chat_id):
            if file_id:
                data = await fetch_attachment(file_id, size)
            if data is None and thumb is not None:
                data, mime = await fetch_attachment(thumb.file_id, thumb.file_size or 0), "image/jpeg"
            if data is None:
                await message.answer("Не смог открыть это вложение — возможно, оно слишком большое.")
                return
            what = "видео" if mime.startswith("video/") else "изображение"
            media_obj = message.video or message.animation
            fname = gemini_client.nice_name(getattr(media_obj, "file_name", None)) if media_obj else ""
            desc = await gemini_client.describe_media(data, mime, what, fname)
            if fname:
                kind += f" «{fname}»"   # название — тоже подсказка: и модели, и в истории диалога
        log.info("chat %s: получено %s (%s КБ), описание %s символов", chat_id, kind, len(data) // 1024, len(desc))
        slot["parts"] = [types.Part.from_bytes(data=data, mime_type=mime)]
        body = f"[{kind}: {desc}]" if desc else f"[{kind}]"
        if message.caption:
            body += "\n" + message.caption
        slot["text"] = with_author(message, body)

    await _process(message, slot, prepare)


@dp.message()
async def on_other(message: Message) -> None:
    # Служебные сообщения (вошёл участник, закреп, сменили название) никто боту не писал:
    # раньше на каждое из них в группе летело «не понимаю».
    if msgctx.is_service(message):
        return
    # В группе неподдерживаемое (опрос, геометка, контакт…) обычно адресовано людям, а не боту —
    # отвечаем, только если обратились к нему самому.
    if message.chat.type != "private":
        try:
            username = (await bot.me()).username
        except Exception:  # noqa: BLE001 — не узнали ник: обращение увидим хотя бы по ответу на сообщение бота
            username = None
        if not msgctx.addressed_to_bot(message, bot.id, username):
            return
    await message.answer(
        "Такое я пока не понимаю. Умею работать с текстом, документами (PDF, DOCX, TXT, CSV, код), "
        "голосовыми, фото, видео, гифками и стикерами."
    )


# Старше этого — точно мусор прошлых запусков. Моложе — может быть файлом задачи, которую
# прямо сейчас делает юзербот: папка generated/ у них общая, книга пишется до 6 минут,
# задача помощника — до 10. Раньше бот при старте стирал всё, и перезапуск бота
# уничтожал результат, который юзербот вот-вот отправит.
GENERATED_MAX_AGE = int(os.getenv("GENERATED_MAX_AGE", "3600"))
# Как часто подчищать generated/ на ходу. Раньше чистили только при старте, и присланные
# пользователями документы лежали на диске до следующего перезапуска — неделями.
GENERATED_SWEEP_SECONDS = int(os.getenv("GENERATED_SWEEP_SECONDS", "600"))


def _last_touch(item: Path) -> float:
    """Когда в элементе что-то менялось последний раз (у папки — самый свежий файл внутри)."""
    latest = item.lstat().st_mtime
    if item.is_dir() and not item.is_symlink():
        for sub in item.rglob("*"):
            with contextlib.suppress(OSError):
                latest = max(latest, sub.lstat().st_mtime)
    return latest


def cleanup_generated(keep=None) -> None:
    """Убирает старые файлы: при старте — оставшиеся от прошлых запусков, на ходу — отработавшие.

    Только старые — свежие могут принадлежать задаче юзербота в работе.
    keep(item) → True — не трогать, даже если старый (файл задачи, которая ещё идёт).
    """
    if not FILES_DIR.exists():
        return
    removed = kept = 0
    cutoff = time.time() - GENERATED_MAX_AGE
    for item in FILES_DIR.iterdir():
        try:
            if _last_touch(item) > cutoff or (keep is not None and keep(item)):
                kept += 1
                continue
            # Ссылку удаляем как ссылку: rmtree по ней падает, а is_dir() идёт за ней.
            shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
            removed += 1
        except OSError as exc:
            log.warning("Не удалось убрать %s: %s", item.name, exc)
    # Только когда что-то удалили: проход идёт каждые несколько минут, и строка
    # «оставлено N» засоряла бы журнал.
    if removed:
        log.info("Очищено временных файлов: %s, свежих оставлено: %s", removed, kept)


def _in_long_task(item: Path) -> bool:
    """Файл принадлежит чату, где ещё пишется большой текст (до LONGTEXT_MAX_SECONDS, часы).

    Обычная задача укладывается в минуты и по возрасту файла не страдает, а книга по
    присланному документу может идти дольше GENERATED_MAX_AGE — источник у неё не отнимаем.
    """
    import longtext

    owner = tools._file_owner.get(str(item))
    return owner is not None and longtext.is_running(owner)


async def generated_sweep_loop() -> None:
    """Периодически удаляет из generated/ файлы старше GENERATED_MAX_AGE, пока бот работает."""
    while True:
        await asyncio.sleep(GENERATED_SWEEP_SECONDS)
        try:
            # В потоке: обход папки с тысячами файлов не должен держать event loop.
            await asyncio.to_thread(cleanup_generated, _in_long_task)
        except Exception as exc:  # noqa: BLE001 — цикл не должен умирать
            log.warning("Сбой при уборке generated/: %s", exc)


def write_pidfile() -> None:
    """Записывает свой PID, чтобы останавливать именно этот процесс.

    Без этого приходится бить по всем python.exe разом — и заодно
    гасить любые другие скрипты пользователя.
    """
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        log.warning("Не удалось записать %s: %s", PID_FILE.name, exc)


async def reminder_loop() -> None:
    """Проверяет, не пора ли напомнить, и шлёт сработавшие в чат.

    Работает рядом с polling: напоминание должно приходить само, без повода
    со стороны пользователя. Отметку «сработало» ставим только после успешной
    отправки — иначе при сбое сети напоминание пропадёт молча.
    """
    while True:
        try:
            for rid, chat_id, text, _ in storage.due_reminders(time.time()):
                try:
                    await bot.send_message(chat_id, f"Напоминание: {text}")
                    storage.mark_done(rid)
                    log.info("Напоминание #%s отправлено в чат %s", rid, chat_id)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Не отправить напоминание #%s: %s", rid, str(exc)[:100])
                    # Чат мог быть удалён или бот из него исключён — тогда
                    # повторять бессмысленно, гасим, чтобы не копилось.
                    low = str(exc).lower()
                    final = any(mark in low for mark in (
                        "chat not found", "blocked", "kicked", "deactivated", "forbidden",
                        "not a member", "have no rights", "peer_id_invalid"))
                    new_id = getattr(exc, "migrate_to_chat_id", None)
                    if new_id:
                        # Группа стала супергруппой: у неё новый номер, старый уже не оживёт.
                        try:
                            await bot.send_message(new_id, f"Напоминание: {text}")
                        except Exception as again:  # noqa: BLE001
                            log.warning("Напоминание #%s: и по новому номеру чата не ушло: %s", rid, str(again)[:100])
                        final = True
                    _remind_fails[rid] = _remind_fails.get(rid, 0) + 1
                    if final or _remind_fails[rid] >= REMINDER_MAX_TRIES:
                        storage.mark_done(rid)
                        _remind_fails.pop(rid, None)
                        log.warning("Напоминание #%s снято: доставить его некуда", rid)
        except Exception as exc:  # noqa: BLE001 — цикл не должен умирать
            log.warning("Сбой в цикле напоминаний: %s", exc)

        await asyncio.sleep(REMINDER_TICK_SECONDS)


# Сколько раз подряд напоминание не ушло. Раньше недоставляемое (бота выгнали из группы, чат удалён)
# повторялось каждые 20 секунд без конца. 180 попыток — около часа: сбой сети столько не длится.
_remind_fails: dict[int, int] = {}
REMINDER_MAX_TRIES = 180


async def main() -> None:
    write_pidfile()
    cleanup_generated()
    storage.init()
    inline.init()
    # Из базы приходит с запасом — режем по токенам прямо при загрузке.
    # История хранится компактными storage.Msg, а не types.Content (см. storage.Msg).
    history.update(storage.load_all(trim=trim_history))
    secretary.setup(history, trim_history)
    me = await bot.get_me()
    log.info("Запущен как @%s", me.username)
    # Правки из админки заслоняют файлы из git: пока они есть, обновления этих файлов до бота не доходят
    if edits := overrides.active():
        log.info("Действуют правки из админки (state/): %s", ", ".join(edits))
    if not OWNER_IDS:
        # Предупреждение config.py уходит в stderr при импорте и легко теряется; здесь — в журнал
        # бота уровнем ERROR, чтобы после выкладки без OWNER_IDS в .env это сразу бросилось в глаза.
        log.error("OWNER_IDS не задан в .env — /model, /reload, общая /stats и прочие функции "
                  "владельца выключены. Добавьте OWNER_IDS=<ваш id> в .env и перезапустите бота.")
    # Напоминания живут отдельной задачей: они срабатывают сами по времени,
    # а не в ответ на сообщение.
    reminders = asyncio.create_task(reminder_loop())
    sweeper = asyncio.create_task(generated_sweep_loop())
    try:
        await dp.start_polling(bot)
    finally:
        reminders.cancel()
        sweeper.cancel()
        # Chromium живёт отдельным процессом — без явного закрытия он останется
        # висеть в памяти после остановки бота.
        import browser

        await browser.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлен")
