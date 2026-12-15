"""Хранение истории диалогов в SQLite, чтобы контекст переживал перезапуск.

Схема гибридная: в работе история живёт в памяти бота (быстро), а база —
журнал, который читается один раз при старте и дописывается по ходу.
Запись уводим в поток: sqlite3 блокирующий, и на медленном диске он бы
подвесил event loop вместе со всеми чатами.
"""
import asyncio
import logging
import sqlite3
import time
from collections import defaultdict

from google.genai import types

from config import ARCHIVE_DB_PATH, DB_PATH, HISTORY_DB_LIMIT

log = logging.getLogger(__name__)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    # WAL: чтение не блокирует запись, и файл устойчивее к резкому обрыву.
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _connect_archive() -> sqlite3.Connection:
    conn = sqlite3.connect(ARCHIVE_DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_archive() -> None:
    """Архив — отдельный файл, в который только дописывают.

    При первом запуске переносим туда всё, что уже есть в рабочей истории,
    чтобы архив начинался не с пустого места.
    """
    with _connect_archive() as arc:
        arc.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role    TEXT    NOT NULL,
                text    TEXT    NOT NULL,
                ts      REAL    NOT NULL
            )
            """
        )
        arc.execute("CREATE INDEX IF NOT EXISTS idx_chat ON messages(chat_id, id)")
        # События очистки: видно, кто и когда стёр историю.
        arc.execute(
            """
            CREATE TABLE IF NOT EXISTS clears (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                removed INTEGER NOT NULL,
                ts      REAL    NOT NULL DEFAULT (strftime('%s','now'))
            )
            """
        )
        if arc.execute("SELECT COUNT(*) FROM messages").fetchone()[0]:
            return
        with _connect() as conn:
            rows = conn.execute(
                "SELECT chat_id, role, text, ts FROM messages ORDER BY id"
            ).fetchall()
        arc.executemany(
            "INSERT INTO messages (chat_id, role, text, ts) VALUES (?, ?, ?, ?)", rows
        )
        log.info("Архив создан, перенесено %s сообщений", len(rows))


def _archive_sync(chat_id: int, role: str, text: str, ts: float) -> None:
    try:
        with _connect_archive() as arc:
            arc.execute(
                "INSERT INTO messages (chat_id, role, text, ts) VALUES (?, ?, ?, ?)",
                (chat_id, role, text, ts),
            )
    except Exception as exc:  # noqa: BLE001 — сбой архива не должен ронять ответ
        log.warning("Не удалось записать в архив сообщение чата %s: %s", chat_id, exc)


def init() -> None:
    """Создаёт таблицу при первом запуске."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role    TEXT    NOT NULL,
                text    TEXT    NOT NULL,
                ts      REAL    NOT NULL DEFAULT (strftime('%s','now'))
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat ON messages(chat_id, id)")
        # Напоминания живут в той же базе, чтобы переживать перезапуск бота:
        # иначе «напомни завтра» терялось бы при первом же обновлении.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                fire_at REAL    NOT NULL,
                text    TEXT    NOT NULL,
                author  TEXT    NOT NULL DEFAULT '',
                done    INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_due ON reminders(done, fire_at)"
        )
    # Архив — после рабочей таблицы: при первом запуске он переносит из неё историю,
    # и на новой базе раньше падал с «no such table: messages».
    _init_archive()


def _add_reminder_sync(chat_id: int, fire_at: float, text: str, author: str) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO reminders (chat_id, fire_at, text, author) VALUES (?, ?, ?, ?)",
            (chat_id, fire_at, text, author),
        )
        return cur.lastrowid


async def add_reminder(chat_id: int, fire_at: float, text: str, author: str = "") -> int:
    """Ставит напоминание, возвращает его номер."""
    return await asyncio.to_thread(_add_reminder_sync, chat_id, fire_at, text, author)


def due_reminders(now: float) -> list[tuple]:
    """Напоминания, которым пора сработать: (id, chat_id, text, author)."""
    with _connect() as conn:
        return conn.execute(
            "SELECT id, chat_id, text, author FROM reminders "
            "WHERE done = 0 AND fire_at <= ? ORDER BY fire_at",
            (now,),
        ).fetchall()


def mark_done(reminder_id: int) -> None:
    with _connect() as conn:
        conn.execute("UPDATE reminders SET done = 1 WHERE id = ?", (reminder_id,))


def _pending_sync(chat_id: int) -> list[tuple]:
    with _connect() as conn:
        return conn.execute(
            "SELECT id, fire_at, text FROM reminders "
            "WHERE chat_id = ? AND done = 0 ORDER BY fire_at",
            (chat_id,),
        ).fetchall()


async def pending_reminders(chat_id: int) -> list[tuple]:
    """Ещё не сработавшие напоминания чата."""
    return await asyncio.to_thread(_pending_sync, chat_id)


def _cancel_sync(chat_id: int, reminder_id: int) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE reminders SET done = 1 WHERE id = ? AND chat_id = ? AND done = 0",
            (reminder_id, chat_id),
        )
        return cur.rowcount


async def cancel_reminder(chat_id: int, reminder_id: int) -> bool:
    """Отменяет напоминание. False — такого нет или оно уже сработало."""
    return bool(await asyncio.to_thread(_cancel_sync, chat_id, reminder_id))


class TextPart:
    """Текстовая часть реплики: ровно то, что читают из истории (.text)."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


class Msg:
    """Компактная реплика истории вместо types.Content.

    Зачем: в памяти бота живёт ~11 тыс. реплик, и каждая как types.Content +
    types.Part — это два pydantic-объекта с __dict__ на ~20 полей (почти все
    None) и __pydantic_fields_set__: ~1.5 КБ на реплику при ~130 байтах текста.
    Итого ~17 МБ живых объектов и ещё столько же дыр в куче после старта.
    Msg на __slots__ держит только роль и ссылки на строки — в разы меньше.

    Интерфейс для чтения тот же, что у Content: .role и .parts[i].text — на нём
    работают trim_history, _tokens, secretary._last_incoming. В модель Msg не
    уходит: перед запросом история переводится в Content через as_contents().
    """

    __slots__ = ("role", "parts")

    def __init__(self, role: str, *texts: str) -> None:
        self.role = role
        self.parts = [TextPart(t) for t in texts]

    def to_content(self) -> types.Content:
        return types.Content(
            role=self.role, parts=[types.Part(text=p.text) for p in self.parts]
        )


def as_contents(history: list) -> list[types.Content]:
    """История чата -> список types.Content для запроса к модели.

    В списке могут быть и Msg, и готовые Content (их пропускаем как есть) —
    поэтому неважно, кто и как дописал историю. Возвращается новый список:
    живую историю запрос не меняет. Content создаются на каждый запрос заново,
    но это только окно последних ~50 тыс. токенов одного чата — доли миллисекунды.
    """
    return [m.to_content() if isinstance(m, Msg) else m for m in history]


def _malloc_trim() -> None:
    """Возвращает ОС освободившиеся страницы кучи glibc (на не-glibc — ничего не делает)."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def load_all(trim=None) -> dict[int, list[Msg]]:
    """Читает последние сообщения каждого чата как компактные Msg.

    trim — функция обрезки по токенам (bot.trim_history), применяется к каждому
    чату здесь же. Из базы поднимается до HISTORY_DB_LIMIT сообщений на чат
    (~20 тыс. всего), а после обрезки остаётся ~11 тыс.: так отброшенная часть
    живёт только лёгкими Msg и сразу освобождается.
    """
    history: dict[int, list[Msg]] = defaultdict(list)
    with _connect() as conn:
        # Нумеруем сообщения внутри чата с конца и берём только свежие.
        rows = conn.execute(
            """
            SELECT chat_id, role, text FROM (
                SELECT chat_id, role, text, id,
                       ROW_NUMBER() OVER (PARTITION BY chat_id ORDER BY id DESC) AS rn
                FROM messages
            )
            WHERE rn <= ?
            ORDER BY id
            """,
            (HISTORY_DB_LIMIT,),
        ).fetchall()

    for chat_id, role, text in rows:
        if role == "note":
            # Служебная пометка (какие инструменты вызывались) прикрепляется к реплике
            # пользователя, на которую отвечали. Без неё — пропускаем.
            chat = history[chat_id]
            if chat and chat[-1].role == "user":
                chat[-1].parts.append(TextPart(text))
            continue
        history[chat_id].append(Msg(role, text))
    del rows
    if trim is not None:
        for chat in history.values():
            trim(chat)  # режет список на месте, читает только .role и .parts[].text
    if history:
        log.info(
            "Восстановлено %s сообщений в %s чатах",
            sum(len(v) for v in history.values()), len(history),
        )
    # Разовый старт: строки отброшенных сообщений и список rows освобождены —
    # отдаём страницы кучи ОС, иначе пик загрузки так и остаётся в RSS.
    _malloc_trim()
    return history


def _append_sync(chat_id: int, role: str, text: str) -> None:
    now = time.time()
    _archive_sync(chat_id, role, text, now)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO messages (chat_id, role, text, ts) VALUES (?, ?, ?, ?)",
            (chat_id, role, text, now),
        )
        # Обрезаем хвост, чтобы база не росла бесконечно.
        conn.execute(
            """
            DELETE FROM messages
            WHERE chat_id = ? AND id NOT IN (
                SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?
            )
            """,
            (chat_id, chat_id, HISTORY_DB_LIMIT),
        )


async def append(chat_id: int, role: str, text: str) -> None:
    """Дописывает сообщение в журнал, не блокируя обработку других чатов."""
    try:
        await asyncio.to_thread(_append_sync, chat_id, role, text)
    except Exception as exc:  # noqa: BLE001 — сбой записи не должен ронять ответ
        log.warning("Не удалось сохранить сообщение чата %s: %s", chat_id, exc)


def _append_pair_sync(chat_id: int, user_text: str, answer: str, note: str) -> None:
    now = time.time()
    rows = [("user", user_text)] + ([("note", note)] if note else []) + [("model", answer)]
    for role, text in rows:
        _archive_sync(chat_id, role, text, now)
    with _connect() as conn:  # одна транзакция: вопрос без ответа на диске не останется
        conn.executemany(
            "INSERT INTO messages (chat_id, role, text, ts) VALUES (?, ?, ?, ?)",
            [(chat_id, role, text, now) for role, text in rows],
        )
        conn.execute(
            """
            DELETE FROM messages
            WHERE chat_id = ? AND id NOT IN (
                SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?
            )
            """,
            (chat_id, chat_id, HISTORY_DB_LIMIT),
        )


async def append_pair(chat_id: int, user_text: str, answer: str, note: str = "") -> None:
    """Дописывает вопрос, пометку об инструментах и ответ разом — одной транзакцией."""
    try:
        await asyncio.to_thread(_append_pair_sync, chat_id, user_text, answer, note)
    except Exception as exc:  # noqa: BLE001 — сбой записи не должен ронять ответ
        log.warning("Не удалось сохранить сообщения чата %s: %s", chat_id, exc)


def _erase(conn: sqlite3.Connection, chat_id: int) -> int:
    """Удаляет переписку чата так, чтобы её нельзя было достать из файла базы.

    secure_delete затирает освобождённые страницы нулями: без него удалённый текст
    лежал бы в файле до перезаписи, и /clear обещал бы больше, чем делает.
    """
    conn.execute("PRAGMA secure_delete=ON")
    return conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,)).rowcount


def _checkpoint(conn: sqlite3.Connection) -> None:
    """Переносит журнал WAL в базу и обнуляет его: в старых кадрах WAL удалённый текст ещё виден.

    Если базу сейчас читает админка, обнулить журнал не выйдет — тогда он перезапишется
    при следующем сбросе. Это не повод считать очистку несостоявшейся.
    """
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        log.warning("Не удалось сбросить журнал WAL после очистки: %s", exc)


def _clear_sync(chat_id: int) -> None:
    with _connect() as conn:
        removed = _erase(conn, chat_id)
    _checkpoint(conn)
    conn.close()
    # Архив раньше не трогали, и «История очищена» была неправдой: вся переписка
    # оставалась в archive.db навсегда и показывалась в админке. Теперь стираем
    # и там. Ошибку не глушим: clear() повторит попытку, а пользователь узнает,
    # что стереть не вышло, вместо ложного «очищено».
    with _connect_archive() as arc:
        _erase(arc, chat_id)
        # Остаётся только факт очистки (сколько строк), без текста.
        arc.execute(
            "INSERT INTO clears (chat_id, removed) VALUES (?, ?)", (chat_id, removed)
        )
    _checkpoint(arc)
    arc.close()


async def clear(chat_id: int) -> bool:
    """Забывает историю чата — вызывается из /reset. False — с диска стереть не вышло."""
    for attempt in range(2):
        try:
            await asyncio.to_thread(_clear_sync, chat_id)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось очистить историю чата %s (попытка %s): %s", chat_id, attempt + 1, exc)
    return False


def _search_sync(chat_id: int, pattern: str, limit: int) -> list[tuple]:
    with _connect() as conn:
        # Берём всю переписку чата, а не последние N: раньше стоял предел
        # в 3000 строк, и при лимите базы 10000 старые сообщения молча
        # выпадали из поиска. Фильтруем в Python, потому что SQLite без ICU
        # не умеет приводить кириллицу к нижнему регистру.
        rows = conn.execute(
            """
            SELECT role, text, ts FROM messages
            WHERE chat_id = ? AND role != 'note'
            ORDER BY id DESC
            LIMIT ?
            """,
            (chat_id, HISTORY_DB_LIMIT),
        ).fetchall()

    needle = pattern.lower()
    found = [r for r in rows if needle in (r[1] or "").lower()]
    return found[:limit]


async def search(chat_id: int, pattern: str, limit: int = 20) -> list[tuple]:
    """Ищет сообщения чата по подстроке. Возвращает (роль, текст, время)."""
    try:
        return await asyncio.to_thread(_search_sync, chat_id, pattern, limit)
    except Exception as exc:  # noqa: BLE001
        log.warning("Поиск по истории чата %s не удался: %s", chat_id, exc)
        return []


def _chat_stats_sync(chat_id: int) -> tuple:
    with _connect() as conn:
        return conn.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM messages WHERE chat_id = ? AND role != 'note'",
            (chat_id,),
        ).fetchone()


async def chat_stats(chat_id: int) -> tuple:
    """(сообщений, время первого, время последнего) для чата."""
    try:
        return await asyncio.to_thread(_chat_stats_sync, chat_id)
    except Exception:  # noqa: BLE001
        return (0, None, None)


def stats() -> tuple[int, int]:
    """(сообщений, чатов) — для команды /stats."""
    with _connect() as conn:
        return conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT chat_id) FROM messages WHERE role != 'note'"
        ).fetchone()
