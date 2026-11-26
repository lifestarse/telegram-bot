"""База данных юзербота (SQLite): история чатов, память о людях, кэши описаний.

Раньше всё это лежало в файлах: история — в <чат>.jsonl (строка на сообщение), люди —
в people.json, описания картинок и проверки стикеров — в своих JSON. Файлы перечитывались
целиком при каждом запуске и переписывались целиком при каждом изменении.

Одно соединение на процесс, WAL: читать базу можно и снаружи (админка, разовые скрипты),
пока бот работает. Запросы короткие, поэтому вызываются прямо из event loop.
"""
import json
import re
import os
import sqlite3
import threading
import time
from pathlib import Path

import ubmorph

DB_PATH = Path(os.getenv("USERBOT_DATA") or Path(__file__).parent / "userbot_data") / "userbot.db"
FIELDS = ("id", "date", "sender_id", "name", "text", "media", "reply_to")

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()  # описания картинок и память о людях пишутся из потоков


def db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                chat      TEXT    NOT NULL,   -- имя чата: username или id, как раньше имя файла
                id        INTEGER NOT NULL,
                date      TEXT    NOT NULL,
                sender_id INTEGER,
                name      TEXT    NOT NULL DEFAULT '',
                text      TEXT    NOT NULL DEFAULT '',
                media     TEXT    NOT NULL DEFAULT '',
                reply_to  INTEGER,
                PRIMARY KEY (chat, id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS messages_sender ON messages (chat, sender_id, id);
            CREATE TABLE IF NOT EXISTS people (
                id   TEXT PRIMARY KEY,        -- id человека в Telegram; 'me' — заметки о себе
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS seen_media (
                key  TEXT PRIMARY KEY,        -- id файла в Telegram
                descr TEXT NOT NULL,
                ts   REAL NOT NULL
            );
            -- Поиск по всей истории: два указателя без копии текста (сам текст лежит в messages).
            -- idx_words — по словам и их начальным формам; idx_tri — по тройкам букв (часть слова,
            -- опечатки). Номер строки = номер чата * 10^12 + id сообщения.
            CREATE VIRTUAL TABLE IF NOT EXISTS idx_words USING fts5(
                body, content = '', contentless_delete = 1,
                tokenize = 'unicode61 remove_diacritics 2', prefix = '2 3 4');
            CREATE VIRTUAL TABLE IF NOT EXISTS idx_tri USING fts5(
                body, content = '', contentless_delete = 1, tokenize = 'trigram');
            CREATE TABLE IF NOT EXISTS chats (
                chat TEXT PRIMARY KEY,
                n    INTEGER NOT NULL UNIQUE
            );
            -- Память о картинках: «отпечаток» (перезалитая та же картинка получает новый id файла, а отпечаток
            -- совпадает), какое сообщение какую картинку несёт и что бот про неё уже говорил.
            CREATE TABLE IF NOT EXISTS media_hash (
                key   TEXT PRIMARY KEY,       -- id файла
                hash  INTEGER NOT NULL,       -- 64-битный отпечаток (dHash)
                canon TEXT NOT NULL           -- id файла, под которым эта картинка встретилась впервые
            );
            CREATE TABLE IF NOT EXISTS media_ref (
                chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, key TEXT NOT NULL,
                PRIMARY KEY (chat_id, msg_id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS media_ref_key ON media_ref (key);
            CREATE TABLE IF NOT EXISTS media_opinion (
                key TEXT NOT NULL, chat TEXT NOT NULL, ts REAL NOT NULL, text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS media_opinion_key ON media_opinion (key, ts);
            CREATE TABLE IF NOT EXISTS sticker_checks (
                key  TEXT PRIMARY KEY,        -- id файла стикера
                data TEXT NOT NULL
            );
            -- На какое сообщение был мой ответ. Цитата (reply_to) есть не всегда: треть
            -- ответов уходит без неё, вторая фраза и «*слово» — тоже. Без этой связи нить
            -- разговора теряла мои реплики, а после перезапуска бот отвечал повторно.
            -- my_id = 0 — ответил одной реакцией.
            CREATE TABLE IF NOT EXISTS answers (
                chat  TEXT    NOT NULL,
                to_id INTEGER NOT NULL,
                my_id INTEGER NOT NULL,
                PRIMARY KEY (chat, to_id, my_id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS answers_my ON answers (chat, my_id);
            """
        )
        try:   # тема (раздел) чата-форума, в которой написано сообщение; у обычных чатов пусто
            conn.execute("ALTER TABLE messages ADD COLUMN topic INTEGER")
        except sqlite3.OperationalError:
            pass   # колонка уже есть
        _conn = conn
    return _conn


def _row(r) -> dict:
    return dict(zip(FIELDS, r))


# ---------- полнотекстовый индекс ----------

_SPAN = 10 ** 12
_chat_n: dict[str, int] = {}


def chat_n(chat: str) -> int:
    """Номер чата для индекса; новому чату выдаётся следующий."""
    if chat not in _chat_n:
        with _lock:
            conn = db()
            row = conn.execute("SELECT n FROM chats WHERE chat = ?", (chat,)).fetchone()
            if not row:
                nxt = (conn.execute("SELECT MAX(n) FROM chats").fetchone()[0] or 0) + 1
                conn.execute("INSERT INTO chats (chat, n) VALUES (?, ?)", (chat, nxt))
                row = (nxt,)
            _chat_n[chat] = row[0]
    return _chat_n[chat]


def _body(rec: dict) -> str:
    """Что ищется: текст сообщения и описание картинки (текст с мема, что на фото)."""
    return " ".join(x for x in (rec.get("text") or "", rec.get("media") or "") if x).strip()


def _index(conn, chat: str, recs: list[dict]) -> None:
    base = chat_n(chat) * _SPAN
    keys = [(base + r["id"],) for r in recs]
    conn.executemany("DELETE FROM idx_words WHERE rowid = ?", keys)
    conn.executemany("DELETE FROM idx_tri WHERE rowid = ?", keys)
    rows = [(base + r["id"], _body(r)) for r in recs if _body(r)]
    conn.executemany("INSERT INTO idx_words (rowid, body) VALUES (?, ?)",
                     [(k, ubmorph.index_text(b)) for k, b in rows])
    conn.executemany("INSERT INTO idx_tri (rowid, body) VALUES (?, ?)", [(k, ubmorph.norm(b)) for k, b in rows])


def _q(word: str) -> str:
    return '"' + word.replace('"', "") + '"'


def match_expr(query: str, any_word: bool = False) -> str:
    """Запрос к указателю слов из обычной строки. Каждое слово ищется и по началу («душ» →
    «души»), и по начальной форме («шёл» → «идти»). any_word=True — достаточно любого слова."""
    groups = []
    for w in list(dict.fromkeys(ubmorph.tokens(query)))[:12]:
        if len(w) < 2:
            continue
        lem = ubmorph.lemma(w)
        groups.append(f"({_q(w)}* OR {_q(lem)})" if lem != w else f"{_q(w)}*")
    return (" OR " if any_word else " AND ").join(groups)


def _span(conn, chat: str | None, max_id: int | None) -> tuple[str, tuple]:
    if not chat:
        return "", ()
    base = chat_n(chat) * _SPAN
    return "AND rowid BETWEEN ? AND ?", (base, base + (max_id - 1 if max_id else _SPAN - 1))


def _fetch(conn, rowids: list[int], how: str) -> list[dict]:
    names = {n: c for c, n in conn.execute("SELECT chat, n FROM chats")}
    out = []
    for rowid in rowids:
        c, i = names.get(rowid // _SPAN), rowid % _SPAN
        row = conn.execute("SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
                           "WHERE chat = ? AND id = ?", (c, i)).fetchone()
        if row:
            out.append({**_row(row), "chat": c, "how": how})
    return out


def _similar(word: str, text_tokens: list[str]) -> float:
    """Насколько самое похожее слово сообщения близко к искомому (0…1): опечатка, лишняя
    или пропущенная буква дают 0,8–0,9."""
    import difflib
    lo, hi = len(word) - 2, len(word) + 3
    return max((difflib.SequenceMatcher(None, word, t).ratio() for t in set(text_tokens) if lo <= len(t) <= hi),
               default=0.0)


def search(query: str, chat: str | None = None, limit: int = 20, any_word: bool = False,
           max_id: int | None = None, newest: bool = False, loose: bool = True) -> list[dict]:
    """Сообщения по всей истории. Каждая запись дополнена полями chat и how (как найдено).

    Три ступени, следующая включается, если предыдущая дала меньше limit:
      1. по словам и их формам;
      2. по части слова («лорд» → «мунлорд»);
      3. с опечатками («плонтера» → «плантера»).
    newest=True — свежие первыми (ручной поиск), иначе самые подходящие первыми (для бота).
    any_word=True — достаточно любого слова; ступени 2–3 тогда не нужны.
    max_id — только сообщения старше этого id (в пределах заданного чата)."""
    words = [w for w in dict.fromkeys(ubmorph.tokens(query)) if len(w) >= 2][:12]
    if not words:
        return []
    order = "rowid % 1000000000000 DESC" if newest else "rank"
    with _lock:
        conn = db()
        where, args = _span(conn, chat, max_id)
        got: dict[int, str] = {}
        scores: dict[int, float] = {}  # для найденного с опечатками — насколько похоже

        def run(table: str, expr: str, how: str, cap: int, by: str = order) -> list[int]:
            try:
                rows = conn.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH ? {where} ORDER BY {by} LIMIT ?",
                                    (expr, *args, cap)).fetchall()
            except sqlite3.OperationalError:
                return []
            fresh = [r[0] for r in rows if r[0] not in got]
            for r in fresh:
                got[r] = how
            return fresh

        expr = match_expr(query, any_word)
        if expr:
            run("idx_words", expr, "слово", limit)
        if loose and not any_word and len(got) < limit:
            # Ступень 2: слово как часть другого слова. Тройки букв — значит, от трёх знаков.
            long = [w for w in words if len(w) >= 3]
            if long:
                run("idx_tri", " AND ".join(_q(w) for w in long), "часть слова", limit - len(got))
        if loose and not any_word and len(got) < limit:
            # Ступень 3: опечатки. Берём сообщения, где встречаются тройки букв из искомых слов,
            # и оставляем те, где для каждого длинного слова нашлось похожее.
            fuzzy = [w for w in words if len(w) >= 5]
            exact = [w for w in words if len(w) < 5]
            if fuzzy:
                grams = list(dict.fromkeys(w[i:i + 3] for w in fuzzy for i in range(len(w) - 2)))
                cand = conn.execute(f"SELECT rowid FROM idx_tri WHERE idx_tri MATCH ? {where} ORDER BY rank LIMIT 600",
                                    (" OR ".join(_q(g) for g in grams), *args)).fetchall()
                scored = []
                for rec in _fetch(conn, [r[0] for r in cand if r[0] not in got], "похожее"):
                    toks = ubmorph.tokens(_body(rec))
                    if not all(any(t.startswith(w) for t in toks) for w in exact):
                        continue
                    score = min(_similar(w, toks) for w in fuzzy)
                    if score >= 0.75:
                        scored.append((score, rec["date"], chat_n(rec["chat"]) * _SPAN + rec["id"]))
                # Сначала самые похожие, при равенстве — свежие.
                for score, _date, rowid in sorted(scored, reverse=True)[:limit - len(got)]:
                    got[rowid] = "похожее"
                    scores[rowid] = round(score, 3)
        out = []
        for how in ("слово", "часть слова", "похожее"):
            for rec in _fetch(conn, [r for r, h in got.items() if h == how], how):
                rec["score"] = scores.get(chat_n(rec["chat"]) * _SPAN + rec["id"], 1.0)
                out.append(rec)
    return out[:limit]


def around(chat: str, msg_id: int, before: int = 3, after: int = 3) -> list[dict]:
    """Сообщение вместе с соседними — кусок переписки вокруг найденного."""
    with _lock:
        conn = db()
        a = conn.execute("SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
                         "WHERE chat = ? AND id < ? ORDER BY id DESC LIMIT ?", (chat, msg_id, before)).fetchall()
        b = conn.execute("SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
                         "WHERE chat = ? AND id >= ? ORDER BY id LIMIT ?", (chat, msg_id, after + 1)).fetchall()
    return [_row(r) for r in reversed(a)] + [_row(r) for r in b]


def get(chat: str, msg_id: int) -> dict | None:
    with _lock:
        row = db().execute("SELECT id, date, sender_id, name, text, media, reply_to, topic FROM messages "
                           "WHERE chat = ? AND id = ?", (chat, msg_id)).fetchone()
    return {**_row(row), **({"topic": row[7]} if row[7] is not None else {})} if row else None


def topic_gaps(chat: str) -> int:
    """Сколько сообщений чата записано без темы (у форума — значит, записаны до того, как темы стали различаться)."""
    with _lock:
        return db().execute("SELECT COUNT(*) FROM messages WHERE chat = ? AND topic IS NULL", (chat,)).fetchone()[0]


def set_topics(chat: str, rows: list[tuple[int, int, int | None]]) -> None:
    """rows: (id, тема, настоящий ответ на). Только эти два поля — описания картинок и текст не трогаем."""
    with _lock:
        conn = db()
        conn.execute("BEGIN")
        try:
            conn.executemany("UPDATE messages SET topic = ?, reply_to = ? WHERE chat = ? AND id = ?",
                             [(t, rt, chat, i) for i, t, rt in rows])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def replies_to(chat: str, ids: list[int], limit: int = 200) -> list[dict]:
    """Ответы на заданные сообщения (как люди реагировали на них)."""
    if not ids:
        return []
    with _lock:
        rows = db().execute(
            "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? AND reply_to IN (%s) "
            "ORDER BY id LIMIT ?" % ",".join("?" * len(ids)), (chat, *ids, limit)).fetchall()
    return [_row(r) for r in rows]


def build_index(batch: int = 10000, progress=None) -> int:
    """Строит оба указателя заново по всей записанной истории. Порциями с фиксацией после
    каждой. Повторный запуск безопасен: записи заменяются."""
    total = 0
    with _lock:
        conn = db()
        conn.execute("DROP TABLE IF EXISTS messages_fts")  # указатель прежнего устройства
        chats = [r[0] for r in conn.execute("SELECT DISTINCT chat FROM messages").fetchall()]
    for chat in chats:
        last = 0
        while True:
            with _lock:
                conn = db()
                rows = conn.execute("SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
                                    "WHERE chat = ? AND id > ? ORDER BY id LIMIT ?", (chat, last, batch)).fetchall()
                if not rows:
                    break
                recs = [_row(r) for r in rows]
                conn.execute("BEGIN")
                try:
                    _index(conn, chat, recs)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            last = recs[-1]["id"]
            total += len(recs)
            if progress:
                progress(chat, total)
    return total


# ---------- история ----------

def add(chat: str, rec: dict) -> None:
    """Записывает сообщение. Повтор с тем же id заменяет прежнюю запись (у живого
    сообщения описание картинки полнее, чем у докачанного при старте)."""
    with _lock:
        conn = db()
        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT OR REPLACE INTO messages (chat, id, date, sender_id, name, text, media, reply_to, topic) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat, rec["id"], rec["date"], rec.get("sender_id"), rec.get("name") or "", rec.get("text") or "",
                 rec.get("media") or "", rec.get("reply_to"), rec.get("topic")))
            _index(conn, chat, [rec])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def delete(chat: str, ids: list[int]) -> None:
    """Убирает сообщения из истории и из поиска (сообщение удалено в чате)."""
    if not ids:
        return
    base = chat_n(chat) * _SPAN
    with _lock:
        conn = db()
        conn.execute("BEGIN")
        try:
            conn.executemany("DELETE FROM messages WHERE chat = ? AND id = ?", [(chat, i) for i in ids])
            conn.executemany("DELETE FROM idx_words WHERE rowid = ?", [(base + i,) for i in ids])
            conn.executemany("DELETE FROM idx_tri WHERE rowid = ?", [(base + i,) for i in ids])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def add_many(chat: str, recs: list[dict], replace: bool = True) -> int:
    if not recs:
        return 0
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    with _lock:
        conn = db()
        conn.execute("BEGIN")
        try:
            conn.executemany(
                f"{verb} INTO messages (chat, id, date, sender_id, name, text, media, reply_to, topic) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(chat, r["id"], r["date"], r.get("sender_id"), r.get("name") or "", r.get("text") or "",
                  r.get("media") or "", r.get("reply_to"), r.get("topic")) for r in recs])
            if replace:
                _index(conn, chat, recs)
            else:
                # Без замены: индексируем только те, которых в базе не было (иначе затёрли бы
                # индекс записи с описанием картинки записью без него). Проще — переиндексировать
                # по тому, что реально лежит в базе.
                ids = [r["id"] for r in recs]
                rows = []
                for k in range(0, len(ids), 500):
                    part = ids[k:k + 500]
                    rows += conn.execute(
                        "SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
                        "WHERE chat = ? AND id IN (%s)" % ",".join("?" * len(part)), (chat, *part)).fetchall()
                _index(conn, chat, [_row(r) for r in rows])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return len(recs)


def tail(chat: str, n: int) -> list[dict]:
    """Последние n сообщений чата, от старых к новым."""
    with _lock:
        rows = db().execute(
            "SELECT id, date, sender_id, name, text, media, reply_to, topic FROM messages "
            "WHERE chat = ? ORDER BY id DESC LIMIT ?", (chat, n)).fetchall()
    return [{**_row(r), **({"topic": r[7]} if r[7] is not None else {})} for r in reversed(rows)]


def link(chat: str, to_id: int, my_ids: list[int]) -> None:
    """Запоминает, что сообщения my_ids — мой ответ на to_id (0 — ответ реакцией)."""
    if not to_id or not my_ids:
        return
    with _lock:
        db().executemany("INSERT OR IGNORE INTO answers (chat, to_id, my_id) VALUES (?, ?, ?)",
                         [(chat, to_id, int(m)) for m in my_ids])


def answered(chat: str, ids: list[int]) -> set[int]:
    """Какие из сообщений ids уже получили мой ответ (по таблице answers)."""
    ids = [int(i) for i in ids if i]
    if not ids:
        return set()
    with _lock:
        rows = db().execute("SELECT DISTINCT to_id FROM answers WHERE chat = ? AND to_id IN (%s)"
                            % ",".join("?" * len(ids)), (chat, *ids)).fetchall()
    return {r[0] for r in rows}


def answer_targets(chat: str, my_ids: list[int]) -> dict[int, int]:
    """Мои сообщения -> на что они были ответом."""
    my_ids = [int(i) for i in my_ids if i]
    out: dict[int, int] = {}
    with _lock:
        for k in range(0, len(my_ids), 500):
            part = my_ids[k:k + 500]
            for to_id, my_id in db().execute(
                    "SELECT to_id, my_id FROM answers WHERE chat = ? AND my_id IN (%s)" % ",".join("?" * len(part)),
                    (chat, *part)).fetchall():
                out[my_id] = to_id
    return out


def between(chat: str, lo: int, hi: int, limit: int = 200) -> list[dict]:
    """Сообщения с id в (lo, hi), от старых к новым — не больше limit последних."""
    with _lock:
        rows = db().execute(
            "SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
            "WHERE chat = ? AND id > ? AND id < ? ORDER BY id DESC LIMIT ?", (chat, lo, hi, limit)).fetchall()
    return [_row(r) for r in reversed(rows)]


def recent_by(chat: str, sender_id: int, before_id: int, n: int = 4) -> list[dict]:
    """Последние n сообщений этого автора до сообщения before_id, от старых к новым."""
    with _lock:
        rows = db().execute(
            "SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
            "WHERE chat = ? AND sender_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
            (chat, sender_id, before_id, n)).fetchall()
    return [_row(r) for r in reversed(rows)]


def thread(chat: str, me_id: int, partner_id: int, since_iso: str, n: int = 30) -> list[dict]:
    """Разговор с одним человеком не старше since_iso — последние n, от старых к новым.

    В нить идут: мои ответы ему (с цитатой или по таблице answers — без цитаты),
    его ответы мне, а также то, на что эти ответы отвечали, — чтобы у каждой
    строки «(в ответ на #N)» сам #N тоже был в нити.
    """
    cols = "SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
    with _lock:
        mine = db().execute(cols + "WHERE chat = ? AND sender_id = ? AND date >= ? ORDER BY id DESC LIMIT 2000",
                            (chat, me_id, since_iso)).fetchall()
        his = db().execute(cols + "WHERE chat = ? AND sender_id = ? AND date >= ? ORDER BY id DESC LIMIT 3000",
                           (chat, partner_id, since_iso)).fetchall()
    # «*слово» — исправление опечатки вдогонку: в нити это шум.
    mine = [r for r in mine if not re.fullmatch(r"\*\S+", (r[4] or "").strip())]
    by_id = {r[0]: r for r in mine + his}
    mine_ids = {r[0] for r in mine}
    his_ids = {r[0] for r in his}
    links = answer_targets(chat, list(mine_ids))
    keep: set[int] = set()
    for r in mine:
        target = r[6] if r[6] in his_ids else links.get(r[0])
        if target in his_ids:
            keep.update((r[0], target))      # мой ответ ему и его сообщение, на которое я ответил
    for r in his:
        if r[6] in mine_ids:
            keep.update((r[0], r[6]))        # его ответ мне и моя реплика, на которую он ответил
    out = sorted((by_id[i] for i in keep), key=lambda r: r[0])
    return [_row(r) for r in out[-n:]]


def top_repliers(chat: str, me_id: int, since_iso: str, n: int = 3) -> list[tuple[int, str, int]]:
    """Кто чаще всех отвечал на мои сообщения с since_iso: [(id, имя, сколько раз)]."""
    with _lock:
        rows = db().execute(
            "SELECT m.sender_id, MAX(m.name), COUNT(*) FROM messages m "
            "JOIN messages b ON b.chat = m.chat AND b.id = m.reply_to "
            "WHERE m.chat = ? AND m.date >= ? AND b.sender_id = ? AND m.sender_id != ? AND m.sender_id IS NOT NULL "
            "GROUP BY m.sender_id ORDER BY COUNT(*) DESC LIMIT ?", (chat, since_iso, me_id, me_id, n + 5)).fetchall()
    return [(r[0], r[1] or "?", r[2]) for r in rows]


def _read_only(sql: str, args: tuple) -> list:
    """Долгое чтение (весь чат) своим соединением только для чтения: общая блокировка базы не держится, и бот в это
    время пишет и читает как обычно (WAL позволяет читать параллельно с записью)."""
    with _lock:
        db()   # база и таблицы точно есть
    conn = sqlite3.connect(Path(DB_PATH).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def sender_names(chat: str) -> list[tuple[int, str]]:
    """Все пары (автор, имя), под которыми писали в чат."""
    return _read_only("SELECT DISTINCT sender_id, name FROM messages WHERE chat = ? AND sender_id IS NOT NULL "
                      "AND name IS NOT NULL", (chat,))


def staff_msgs(chat: str) -> list[dict]:
    """Сообщения бота-модератора о званиях (список званий, назначения, разжалования), от старых к новым."""
    rows = _read_only(
        "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? AND "
        "(text LIKE '⭐%' OR text LIKE '✅%назначен(а)%' OR text LIKE '❎%разжалован(а)%') ORDER BY id",
        (chat,))
    return [_row(r) for r in rows]


def count_by(chat: str, sender_id: int, before_id: int) -> int:
    """Сколько сообщений этот человек написал в чате до сообщения before_id."""
    with _lock:
        return db().execute("SELECT COUNT(*) FROM messages WHERE chat = ? AND sender_id = ? AND id < ?",
                            (chat, sender_id, before_id)).fetchone()[0]


def by_sender(chat: str, sender_id: int, n: int) -> list[dict]:
    """Последние n сообщений одного человека в чате, от старых к новым."""
    with _lock:
        rows = db().execute(
            "SELECT id, date, sender_id, name, text, media, reply_to FROM messages "
            "WHERE chat = ? AND sender_id = ? ORDER BY id DESC LIMIT ?", (chat, sender_id, n)).fetchall()
    return [_row(r) for r in reversed(rows)]


def own_texts(chat: str, me_id: int, since_iso: str, n: int) -> list[str]:
    """Последние n своих непустых реплик не старше since_iso, от старых к новым."""
    with _lock:
        rows = db().execute(
            "SELECT text FROM messages WHERE chat = ? AND sender_id = ? AND date >= ? AND text != '' "
            "ORDER BY id DESC LIMIT ?", (chat, me_id, since_iso, n)).fetchall()
    return [r[0] for r in reversed(rows)]


def media_ids(chat: str, prefix: str, limit: int = 1500) -> list[int]:
    """id последних сообщений чата с медиа нужного вида: prefix — «[гифка», «[голосовое»…"""
    with _lock:
        rows = db().execute("SELECT id FROM messages WHERE chat = ? AND media LIKE ? ORDER BY id DESC LIMIT ?",
                            (chat, prefix + "%", limit)).fetchall()
    return [r[0] for r in rows]


def bounds(chat: str) -> tuple[int, int, int]:
    """(наименьший id, наибольший id, сколько сообщений); нули, если чат пуст."""
    with _lock:
        lo, hi, cnt = db().execute("SELECT MIN(id), MAX(id), COUNT(*) FROM messages WHERE chat = ?", (chat,)).fetchone()
    return lo or 0, hi or 0, cnt or 0


def counts() -> dict[str, int]:
    with _lock:
        return dict(db().execute("SELECT chat, COUNT(*) FROM messages GROUP BY chat").fetchall())


# ---------- память о людях ----------

def load_people() -> dict:
    with _lock:
        rows = db().execute("SELECT id, data FROM people").fetchall()
    out = {}
    for i, data in rows:
        try:
            out[i] = json.loads(data)
        except ValueError:
            continue
    return out


def save_people(people: dict, only: set | None = None) -> None:
    """Записывает людей. only — id, которые менялись (остальные не трогаем);
    без него база приводится к переданному словарю целиком."""
    with _lock:
        conn = db()
        conn.execute("BEGIN")
        try:
            if only is None:
                conn.execute("DELETE FROM people")
                items = people.items()
            else:
                items = [(i, people[i]) for i in only if i in people]
                gone = [i for i in only if i not in people]
                conn.executemany("DELETE FROM people WHERE id = ?", [(i,) for i in gone])
            conn.executemany("INSERT OR REPLACE INTO people (id, data) VALUES (?, ?)",
                             [(str(i), json.dumps(d, ensure_ascii=False)) for i, d in items])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# ---------- кэш описаний картинок, гифок, стикеров ----------

def seen_get(key: str) -> str | None:
    with _lock:
        row = db().execute("SELECT descr FROM seen_media WHERE key = ?", (key,)).fetchone()
        if row:
            db().execute("UPDATE seen_media SET ts = ? WHERE key = ?", (time.time(), key))
    return row[0] if row else None


def seen_put(key: str, descr: str, keep: int = 20000) -> None:
    with _lock:
        conn = db()
        conn.execute("INSERT OR REPLACE INTO seen_media (key, descr, ts) VALUES (?, ?, ?)", (key, descr, time.time()))
        # Изредка подрезаем давно не встречавшиеся.
        if conn.execute("SELECT COUNT(*) FROM seen_media").fetchone()[0] > keep * 1.1:
            conn.execute("DELETE FROM seen_media WHERE key NOT IN "
                         "(SELECT key FROM seen_media ORDER BY ts DESC LIMIT ?)", (keep,))


# ---------- память о картинках ----------

def media_canon(key: str) -> str:
    """Под каким id эта картинка известна: свой или id первой такой же (по отпечатку)."""
    with _lock:
        row = db().execute("SELECT canon FROM media_hash WHERE key = ?", (key,)).fetchone()
    return row[0] if row else key


def media_hash_add(key: str, h: int, maxdist: int = 5) -> str:
    """Запоминает отпечаток картинки и возвращает её «главный» id: если такая же (отличие не больше
    maxdist бит из 64) уже встречалась под другим id — его, иначе свой."""
    h_signed = h - (1 << 64) if h >= (1 << 63) else h   # SQLite хранит знаковые 64 бита
    with _lock:
        conn = db()
        row = conn.execute("SELECT canon FROM media_hash WHERE key = ?", (key,)).fetchone()
        if row:
            return row[0]
        canon = key
        exact = conn.execute("SELECT canon FROM media_hash WHERE hash = ? LIMIT 1", (h_signed,)).fetchone()
        if exact:
            canon = exact[0]
        elif maxdist:
            for k_canon, other in conn.execute("SELECT canon, hash FROM media_hash ORDER BY rowid DESC LIMIT 30000"):
                if bin((other ^ h_signed) & 0xFFFFFFFFFFFFFFFF).count("1") <= maxdist:
                    canon = k_canon
                    break
        conn.execute("INSERT OR REPLACE INTO media_hash (key, hash, canon) VALUES (?, ?, ?)", (key, h_signed, canon))
    return canon


def media_ref_put(chat_id: int, msg_id: int, key: str) -> None:
    with _lock:
        db().execute("INSERT OR REPLACE INTO media_ref (chat_id, msg_id, key) VALUES (?, ?, ?)", (chat_id, msg_id, key))


def media_ref_get(chat_id: int, msg_id: int) -> str | None:
    with _lock:
        row = db().execute("SELECT key FROM media_ref WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id)).fetchone()
    return row[0] if row else None


def media_seen_times(key: str) -> int:
    with _lock:
        return db().execute("SELECT COUNT(*) FROM media_ref WHERE key = ?", (key,)).fetchone()[0]


def media_opinion_add(key: str, chat: str, text: str) -> None:
    with _lock:
        db().execute("INSERT INTO media_opinion (key, chat, ts, text) VALUES (?, ?, ?, ?)", (key, chat, time.time(), text[:300]))


def media_opinions(key: str, n: int = 3) -> list[tuple[float, str, str]]:
    """Что бот уже говорил про эту картинку: первая реакция и последние — [(когда, чат, текст)]."""
    with _lock:
        first = db().execute("SELECT ts, chat, text FROM media_opinion WHERE key = ? ORDER BY ts LIMIT 1", (key,)).fetchall()
        last = db().execute("SELECT ts, chat, text FROM media_opinion WHERE key = ? ORDER BY ts DESC LIMIT ?", (key, n)).fetchall()
    out = first + [r for r in reversed(last) if r not in first]
    return out[:n + 1]


# ---------- проверки стикеров ----------

def sticker_get(key: str) -> dict | None:
    with _lock:
        row = db().execute("SELECT data FROM sticker_checks WHERE key = ?", (key,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def sticker_put(key: str, verdict: dict) -> None:
    with _lock:
        db().execute("INSERT OR REPLACE INTO sticker_checks (key, data) VALUES (?, ?)",
                     (key, json.dumps(verdict, ensure_ascii=False)))


def sticker_bad_in_pack(pack_id) -> int:
    """Сколько стикеров из этого пака модель уже забраковала."""
    n = 0
    with _lock:
        rows = db().execute("SELECT data FROM sticker_checks").fetchall()
    for (data,) in rows:
        try:
            v = json.loads(data)
        except ValueError:
            continue
        if not v.get("ok") and v.get("pack") == pack_id:
            n += 1
    return n
