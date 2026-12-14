"""Поиск по смыслу: векторы сообщений (эмбеддинги Gemini) в базе юзербота.

Обычный поиск находит слова; этот находит сообщения «про то же самое» другими словами
(«чем валить растение в джунглях» ~ «как убить плантеру»). Каждое сообщение превращается
моделью в вектор из 256 чисел; близость по смыслу — косинус между векторами.

Векторы пополняются по ходу: сначала новые сообщения, в свободное время — старые, от
свежих к давним. Хранятся в таблице vec той же базы, по байту на число (256 байт на сообщение).
"""
import asyncio
import logging
import os
import re
import threading
import time

import numpy as np
from google.genai import types

import gemini_client
import ubdb

log = logging.getLogger("userbot")

MODEL = os.getenv("USERBOT_VEC_MODEL", "gemini-embedding-2")   # 100 запросов в минуту, 1000 в сутки на проект
DIM = 256
BATCH = int(os.getenv("USERBOT_VEC_BATCH", "60"))              # сообщений в одном запросе
_next_key = [0]  # ключи по кругу: лимит — 30 тысяч токенов в минуту на каждый
# Google считает суточный лимит эмбеддингов (1000 на проект) по ТЕКСТАМ, а не по запросам:
# пачка из 60 сообщений — это 60 «запросов». Фоновое пополнение тратит не больше BG_DAILY
# текстов на ключ в сутки, остаток держим для поиска во время ответов.
BG_DAILY = int(os.getenv("USERBOT_VEC_BG_DAILY", "850"))
_LETTERS = re.compile(r"[^\W\d_]")
_ready = False


def _init() -> None:
    global _ready
    if _ready:
        return
    with ubdb._lock:
        ubdb.db().executescript(
            """
            CREATE TABLE IF NOT EXISTS vec (
                rowid INTEGER PRIMARY KEY,     -- номер чата * 10^12 + id сообщения, как в указателях
                v     BLOB NOT NULL            -- 256 чисел по байту (вектор единичной длины * 127)
            );
            CREATE TABLE IF NOT EXISTS vec_budget (
                day  TEXT    NOT NULL,         -- сутки Google (по Тихоокеанскому времени)
                key  INTEGER NOT NULL,
                n    INTEGER NOT NULL,         -- сколько текстов отправлено
                PRIMARY KEY (day, key)
            );
            CREATE TABLE IF NOT EXISTS vec_state (
                chat TEXT PRIMARY KEY,
                lo   INTEGER,                  -- всё с id от lo до hi уже просмотрено
                hi   INTEGER
            );
            """
        )
    _ready = True


def text_for(rec: dict) -> str:
    """Что превращаем в вектор: текст и описание картинки. Пустое и совсем короткое — пропускаем."""
    body = " ".join(x for x in (rec.get("text") or "", rec.get("media") or "") if x).strip()
    return body[:300] if len(_LETTERS.findall(body)) >= 8 else ""


def _pack(values) -> bytes:
    a = np.asarray(values, dtype=np.float32)
    n = float(np.linalg.norm(a)) or 1.0
    return np.clip(np.rint(a / n * 127), -127, 127).astype(np.int8).tobytes()


def _day() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def _spent(index: int) -> int:
    _init()
    with ubdb._lock:
        row = ubdb.db().execute("SELECT n FROM vec_budget WHERE day = ? AND key = ?", (_day(), index)).fetchone()
    return row[0] if row else 0


def _spend(index: int, n: int) -> None:
    _init()   # без этого на новой базе запись падала, и удачный ответ засчитывался ключу как сбой
    with ubdb._lock:
        ubdb.db().execute("INSERT INTO vec_budget (day, key, n) VALUES (?, ?, ?) "
                          "ON CONFLICT(day, key) DO UPDATE SET n = n + excluded.n", (_day(), index, n))


def budget() -> dict:
    """Сколько текстов фоновое пополнение ещё может отправить сегодня, по ключам."""
    return {i: max(0, BG_DAILY - _spent(i)) for i in range(len(gemini_client._clients))}


async def embed(texts: list[str], background: bool = False) -> list[bytes] | None:
    """Векторы для списка текстов; None — если ни один ключ сейчас не может (квота, сбой).
    background=True — фоновая работа: не залезает в запас, отложенный для поиска."""
    cfg = types.EmbedContentConfig(output_dimensionality=DIM)
    contents = [types.Content(parts=[types.Part(text=t)]) for t in texts]
    clients = gemini_client._clients
    for k in range(len(clients)):
        index = (_next_key[0] + k) % len(clients)
        client = clients[index]
        if not gemini_client.key_alive(index):
            continue
        if gemini_client._key_rest.get((MODEL, index), 0) > time.monotonic():
            continue
        if background and _spent(index) + len(texts) > BG_DAILY:
            continue
        try:
            r = await asyncio.wait_for(client.aio.models.embed_content(model=MODEL, contents=contents, config=cfg), 60)
            if len(r.embeddings) != len(texts):
                raise RuntimeError(f"вернулось {len(r.embeddings)} векторов на {len(texts)} текстов")
            gemini_client._track(MODEL, index, "ok")
            try:
                _spend(index, len(texts))
            except Exception as exc:  # noqa: BLE001 — учёт расхода не повод выбрасывать готовые векторы
                log.warning("векторы: расход не записан: %s", exc)
            _next_key[0] = (index + 1) % len(clients)
            return [_pack(e.values) for e in r.embeddings]
        except Exception as exc:  # noqa: BLE001
            gemini_client.note_key_error(index, exc)
            quota = "RESOURCE_EXHAUSTED" in str(exc)
            gemini_client._track(MODEL, index, "quota" if quota else "err", exc if quota else None)
            if quota:
                wait = re.search(r"'retryDelay': '(\d+)s'", str(exc))
                gemini_client._key_rest[(MODEL, index)] = time.monotonic() + min(int(wait.group(1)) if wait else 90, 6 * 3600)
            else:
                log.debug("векторы: ключ #%d не ответил: %s", index + 1, str(exc)[:100])
    return None


def put(chat: str, ids: list[int], vecs: list[bytes]) -> None:
    _init()
    base = ubdb.chat_n(chat) * ubdb._SPAN
    with ubdb._lock:
        conn = ubdb.db()
        conn.execute("BEGIN")
        try:
            conn.executemany("INSERT OR REPLACE INTO vec (rowid, v) VALUES (?, ?)",
                             [(base + i, v) for i, v in zip(ids, vecs)])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _state(chat: str) -> tuple[int | None, int | None]:
    _init()
    with ubdb._lock:
        row = ubdb.db().execute("SELECT lo, hi FROM vec_state WHERE chat = ?", (chat,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _set_state(chat: str, lo: int, hi: int) -> None:
    with ubdb._lock:
        ubdb.db().execute("INSERT OR REPLACE INTO vec_state (chat, lo, hi) VALUES (?, ?, ?)", (chat, lo, hi))


def pending(chat: str, n: int, backfill: bool = True, me_id: int = 0) -> tuple[list[dict], int, int] | None:
    """Очередная порция сообщений без векторов и новые границы просмотренного.
    Сначала новые (id выше верхней границы), потом — если разрешено — старые, вниз от нижней.
    me_id — берём только его разговоры: его сообщения, ответы ему и то, на что отвечал он.
    На всю историю чатов суточной квоты не хватит (в чатах тысячи сообщений в день), а для
    его памяти нужны только эти."""
    lo, hi = _state(chat)
    q = "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? "
    if me_id:
        q += (f"AND (sender_id = {int(me_id)} "
              f"OR reply_to IN (SELECT id FROM messages WHERE chat = '{chat}' AND sender_id = {int(me_id)}) "
              f"OR id IN (SELECT reply_to FROM messages WHERE chat = '{chat}' AND sender_id = {int(me_id)} "
              f"AND reply_to IS NOT NULL)) ")
    with ubdb._lock:
        conn = ubdb.db()
        if hi is None:  # чат ещё не трогали — начинаем с самых свежих
            rows = conn.execute(q + "ORDER BY id DESC LIMIT ?", (chat, n)).fetchall()
        else:
            rows = conn.execute(q + "AND id > ? ORDER BY id LIMIT ?", (chat, hi, n)).fetchall()
            if not rows and backfill:
                rows = conn.execute(q + "AND id < ? ORDER BY id DESC LIMIT ?", (chat, lo, n)).fetchall()
    if not rows:
        return None
    recs = [ubdb._row(r) for r in rows]
    ids = [r["id"] for r in recs]
    return recs, min(ids + ([lo] if lo is not None else [])), max(ids + ([hi] if hi is not None else []))


async def step(chat: str, backfill: bool = True, me_id: int = 0) -> int:
    """Одна порция: взять сообщения без векторов, получить векторы, записать.
    Возвращает, сколько сообщений просмотрено (0 — нечего делать); -1 — квота, надо подождать."""
    if not re.fullmatch(r"[\w-]+", chat):
        return 0
    got = pending(chat, BATCH, backfill, me_id)
    if not got:
        return 0
    recs, lo, hi = got
    todo = [(r["id"], text_for(r)) for r in recs if not r["name"].lower().endswith("bot)")]
    todo = [(i, t) for i, t in todo if t]
    if todo:
        vecs = await embed([t for _i, t in todo], background=True)
        if vecs is None:
            return -1
        put(chat, [i for i, _t in todo], vecs)
        index(chat).add([i for i, _t in todo], vecs)
    _set_state(chat, lo, hi)
    return len(recs)


def stats() -> dict:
    _init()
    with ubdb._lock:
        conn = ubdb.db()
        names = {n: c for c, n in conn.execute("SELECT chat, n FROM chats")}
        out = {}
        for n, chat in names.items():
            base = n * ubdb._SPAN
            cnt = conn.execute("SELECT COUNT(*) FROM vec WHERE rowid BETWEEN ? AND ?", (base, base + ubdb._SPAN - 1)).fetchone()[0]
            st = conn.execute("SELECT lo, hi FROM vec_state WHERE chat = ?", (chat,)).fetchone()
            total, below = conn.execute("SELECT COUNT(*), SUM(id < ?) FROM messages WHERE chat = ?",
                                        (st[0] if st else 0, chat)).fetchone()
            out[chat] = {"vectors": cnt, "messages": total, "left": (below or 0) if st else total}
    return out


# ---------- поиск ----------

class Index:
    """Векторы одного чата в памяти: id сообщений и матрица N×256 (по байту на число)."""

    def __init__(self, chat: str):
        self.chat = chat
        base = ubdb.chat_n(chat) * ubdb._SPAN
        _init()
        with ubdb._lock:
            rows = ubdb.db().execute("SELECT rowid, v FROM vec WHERE rowid BETWEEN ? AND ? ORDER BY rowid",
                                     (base, base + ubdb._SPAN - 1)).fetchall()
        self.ids = np.array([r[0] - base for r in rows], dtype=np.int64)
        self.mat = (np.frombuffer(b"".join(r[1] for r in rows), dtype=np.int8).reshape(-1, DIM).copy()
                    if rows else np.zeros((0, DIM), dtype=np.int8))
        # Пополнение идёт из основного цикла, а поиск — в отдельном потоке: без замка новые векторы
        # терялись или съезжали относительно своих id.
        self._guard = threading.Lock()
        self._new: list[tuple[int, bytes]] = []

    def add(self, ids: list[int], vecs: list[bytes]) -> None:
        with self._guard:
            self._new += list(zip(ids, vecs))

    def _merge(self) -> None:
        with self._guard:
            if not self._new:
                return
            fresh, self._new = self._new, []
            ids = np.concatenate([self.ids, np.array([i for i, _ in fresh], dtype=np.int64)])
            mat = np.concatenate([self.mat, np.frombuffer(b"".join(v for _, v in fresh), dtype=np.int8).reshape(-1, DIM)])
            # Один id мог прийти дважды (сообщение переписали) — оставляем последний вектор.
            _u, first = np.unique(ids[::-1], return_index=True)
            keep = np.sort(len(ids) - 1 - first)
            self.ids, self.mat = ids[keep], mat[keep]

    def search(self, qvec: bytes, k: int = 20, max_id: int | None = None) -> list[tuple[int, float]]:
        """(id сообщения, близость 0…1) — самые близкие по смыслу первыми."""
        self._merge()
        if not len(self.ids):
            return []
        q = np.frombuffer(qvec, dtype=np.int8).astype(np.float32)
        # Кусками: перевод всей матрицы в дробные числа разом занял бы сотни мегабайт.
        sims = np.empty(len(self.ids), dtype=np.float32)
        for a in range(0, len(self.ids), 50_000):
            sims[a:a + 50_000] = self.mat[a:a + 50_000].astype(np.float32) @ q
        sims /= 127.0 * 127.0
        if max_id is not None:
            sims = np.where(self.ids < max_id, sims, -1.0)
        k = min(k, len(sims))
        top = np.argpartition(-sims, k - 1)[:k]
        top = top[np.argsort(-sims[top])]
        return [(int(self.ids[i]), float(sims[i])) for i in top if sims[i] > 0]


_indexes: dict[str, Index] = {}


def index(chat: str) -> Index:
    if chat not in _indexes:
        _indexes[chat] = Index(chat)
    return _indexes[chat]


async def search(query: str, chat: str, k: int = 20, max_id: int | None = None,
                 floor: float = 0.62) -> list[dict]:
    """Сообщения чата, близкие к запросу по смыслу. floor — ниже этой близости не показываем."""
    if len(_LETTERS.findall(query)) < 4:
        return []
    vecs = await embed([query[:500]])
    if not vecs:
        return []
    out = []
    for msg_id, sim in await asyncio.to_thread(index(chat).search, vecs[0], k, max_id):
        if sim < floor:
            break
        rec = ubdb.get(chat, msg_id)
        if rec:
            out.append({**rec, "chat": chat, "how": "по смыслу", "score": round(sim, 3)})
    return out


async def search_all(query: str, chats: list[str] | None = None, k: int = 20, floor: float = 0.72,
                     skip: dict | None = None) -> list[dict]:
    """То же, что search(), но сразу по нескольким чатам (по умолчанию — по всем, где есть векторы) и с
    одним запросом на вектор вопроса. skip — {чат: id}: в этом чате брать только сообщения старше этого id
    (свежие и так перед глазами). Самые близкие по смыслу первыми."""
    if len(_LETTERS.findall(query)) < 4:
        return []
    if chats is None:
        _init()
        with ubdb._lock:
            chats = [r[0] for r in ubdb.db().execute("SELECT chat FROM vec_state")]
    if not chats:
        return []
    vecs = await embed([query[:500]])
    if not vecs:
        return []
    out = []
    for chat in chats:
        try:
            hits = await asyncio.to_thread(index(chat).search, vecs[0], k, (skip or {}).get(chat))
        except Exception:  # noqa: BLE001
            continue
        for msg_id, sim in hits:
            if sim < floor:
                break
            rec = ubdb.get(chat, msg_id)
            if rec:
                out.append({**rec, "chat": chat, "how": "по смыслу", "score": round(sim, 3)})
    out.sort(key=lambda r: -r["score"])
    return out
