"""Справочник по книге для юзербота: чтобы в чате про книгу он отвечал на вопросы по сюжету
по тексту, а не выдумывал.

Книга (EPUB, который положил владелец) режется на куски по ~1200 знаков с номером главы;
для каждого куска — вектор (тот же эмбеддинг Gemini, что для истории чатов). На вопрос в чате
находятся самые близкие по смыслу куски, и модели они даются как справка: отвечать по ним
своими словами, коротко, без цитат.

Книга на английском, вопросы — на русском: эмбеддинги Gemini многоязычные, поэтому поиск
работает без перевода.
"""
import html
import logging
import re
import zipfile
from pathlib import Path

import numpy as np

import ubdb
import ubmorph
import ubvec

log = logging.getLogger("userbot")
BOOKS = Path(__file__).parent / "userbot_data" / "books"
CHUNK = 2400      # крупнее — меньше кусков: суточная квота эмбеддингов считается по кускам
LORE_BATCH = 20  # кусков в одном запросе (~12 тысяч токенов при лимите 30 тысяч в минуту)
_ready = False


def _init() -> None:
    global _ready
    if _ready:
        return
    with ubdb._lock:
        ubdb.db().executescript(
            """
            CREATE TABLE IF NOT EXISTS lore (
                id      INTEGER PRIMARY KEY,
                book    TEXT    NOT NULL,
                chapter INTEGER NOT NULL,
                title   TEXT    NOT NULL,
                part    INTEGER NOT NULL,
                text    TEXT    NOT NULL,
                v       BLOB                   -- вектор; NULL — ещё не посчитан
            );
            CREATE INDEX IF NOT EXISTS lore_book ON lore (book, chapter, part);
            -- Поиск по словам (английским): работает сразу, без векторов и без квоты.
            CREATE VIRTUAL TABLE IF NOT EXISTS lore_fts USING fts5(
                body, content = '', contentless_delete = 1, tokenize = 'porter unicode61');
            """
        )
    _ready = True


_TXT_HEAD = re.compile(r"^\s*(?:Том\s*\d+\s*)?(?:Глава|Chapter)\s*(\d+)\s*(?:[-–—.:]\s*)?(.*)$", re.M)


def _chapters(path: Path) -> list[tuple[int, str, str]]:
    """(номер главы, заголовок, текст) по порядку. EPUB или текстовый файл с заголовками
    вида «Том 1 Глава 1 - Название» / «Глава 12. Название»."""
    if path.suffix.lower() == ".txt":
        t = path.read_text(encoding="utf-8", errors="replace")
        heads = list(_TXT_HEAD.finditer(t))
        out, seen = [], set()
        for k, m in enumerate(heads):
            n = int(m.group(1))
            # Заголовок «Глава N.» посреди текста с другим номером — это не новая глава,
            # а строка внутри неё (в этом файле такие есть): склеиваем с предыдущей.
            if n in seen or (out and n < out[-1][0]):
                continue
            seen.add(n)
            end = next((h.start() for h in heads[k + 1:] if int(h.group(1)) > n), len(t))
            title = re.sub(r"\s+", " ", m.group(0)).strip()
            body = t[m.end():end]
            paras = [re.sub(r"\s+", " ", p).strip() for p in body.split("\n")]
            out.append((n, title, "\n".join(p for p in paras if p)))
        return out
    z = zipfile.ZipFile(path)
    out = []
    for name in z.namelist():
        m = re.search(r"chapter_(\d+)\.x?html?$", name)
        if not m:
            continue
        raw = z.read(name).decode("utf-8", "replace")
        h = re.search(r"<h[1-3][^>]*>(.*?)</h[1-3]>", raw, re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", h.group(1))).strip() if h else f"Chapter {m.group(1)}"
        body = raw[h.end():] if h else raw
        paras = [html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", p))).strip()
                 for p in re.split(r"</p>|<br\s*/?>", body, flags=re.I)]
        out.append((int(m.group(1)), title, "\n".join(p for p in paras if p)))
    return sorted(out)


def _chunks(text: str) -> list[str]:
    """Куски по абзацам, около CHUNK знаков, без разрыва посреди абзаца (если он не огромный)."""
    parts, cur = [], ""
    for p in text.split("\n"):
        while len(p) > CHUNK * 1.5:  # очень длинный абзац — режем по предложениям
            cut = p.rfind(". ", 0, CHUNK) + 1 or CHUNK
            parts.append((cur + "\n" + p[:cut]).strip() if cur else p[:cut].strip())
            cur, p = "", p[cut:].strip()
        if len(cur) + len(p) > CHUNK and cur:
            parts.append(cur.strip())
            cur = ""
        cur += ("\n" if cur else "") + p
    if cur.strip():
        parts.append(cur.strip())
    return parts


def load(book: str, path: Path) -> int:
    """Загружает книгу в базу (заменяя прежнюю версию). Возвращает число кусков."""
    return load_chapters(book, _chapters(path))


def load_chapters(book: str, chapters: list[tuple[int, str, str]]) -> int:
    """То же из готового списка глав (номер, заголовок, текст) — например, собранного
    из нескольких файлов. Главы с одинаковым номером: остаётся первая."""
    _init()
    rows, seen = [], set()
    for ch, title, text in sorted(chapters, key=lambda c: c[0]):
        if ch in seen:
            continue
        seen.add(ch)
        for k, part in enumerate(_chunks(text)):
            rows.append((book, ch, title, k, part))
    with ubdb._lock:
        conn = ubdb.db()
        conn.execute("BEGIN")
        try:
            old = [r[0] for r in conn.execute("SELECT id FROM lore WHERE book = ?", (book,))]
            conn.executemany("DELETE FROM lore_fts WHERE rowid = ?", [(i,) for i in old])
            conn.execute("DELETE FROM lore WHERE book = ?", (book,))
            conn.executemany("INSERT INTO lore (book, chapter, title, part, text) VALUES (?, ?, ?, ?, ?)", rows)
            # Слова вместе с начальными формами (для русского: «Фан Юаня» → «фан юань»).
            conn.executemany("INSERT INTO lore_fts (rowid, body) VALUES (?, ?)",
                             [(i, ubmorph.index_text(f"{t} {x}")) for i, t, x in
                              conn.execute("SELECT id, title, text FROM lore WHERE book = ?", (book,)).fetchall()])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    _indexes.pop(book, None)
    return len(rows)


def stats(book: str) -> dict:
    _init()
    with ubdb._lock:
        total, done, chs = ubdb.db().execute(
            "SELECT COUNT(*), COUNT(v), MAX(chapter) FROM lore WHERE book = ?", (book,)).fetchone()
    return {"chunks": total, "embedded": done, "chapters": chs or 0}


async def step(book: str) -> int:
    """Посчитать векторы для очередной порции кусков. Вернёт сколько сделано;
    0 — всё готово; -1 — квота, надо подождать."""
    _init()
    with ubdb._lock:
        rows = ubdb.db().execute("SELECT id, title, text FROM lore WHERE book = ? AND v IS NULL ORDER BY id LIMIT ?",
                                 (book, LORE_BATCH)).fetchall()
    if not rows:
        return 0
    vecs = await ubvec.embed([f"{t}\n{x}" for _i, t, x in rows], background=True)
    if vecs is None:
        return -1
    with ubdb._lock:
        ubdb.db().executemany("UPDATE lore SET v = ? WHERE id = ?", [(v, i) for (i, _t, _x), v in zip(rows, vecs)])
    _indexes.pop(book, None)  # пересоберётся при следующем поиске
    return len(rows)


_indexes: dict[str, tuple] = {}


def _index(book: str):
    if book not in _indexes:
        with ubdb._lock:
            rows = ubdb.db().execute("SELECT id, v FROM lore WHERE book = ? AND v IS NOT NULL", (book,)).fetchall()
        ids = np.array([r[0] for r in rows], dtype=np.int64)
        # Держим векторы в int8, как они и лежат в базе (так же, как ubvec.Index): в float32 они
        # занимали в 4 раза больше — ~24 МБ на две книги против ~6 МБ. Точность та же, данные и так
        # int8. .copy() — чтобы не держать ссылку на склеенный bytes из базы.
        mat = (np.frombuffer(b"".join(r[1] for r in rows), dtype=np.int8).reshape(-1, ubvec.DIM).copy()
               if rows else np.zeros((0, ubvec.DIM), dtype=np.int8))
        _indexes[book] = (ids, mat)
    return _indexes[book]


async def search(book: str, query: str, en="", k: int = 4, floor: float = 0.55) -> list[dict]:
    """Куски книги для вопроса: по словам и по смыслу (сам вопрос, если векторы уже
    посчитаны). en — ключевые слова, строка или список строк (например, русские и английские:
    в книге могут быть главы на обоих языках). Списки сливаются по местам в каждом."""
    _init()
    rank: dict[int, float] = {}
    for kw in ([en] if isinstance(en, str) else list(en)):
        for n, i in enumerate(_keyword_hits(book, kw)):
            rank[i] = rank.get(i, 0) + 1 / (n + 3)
    ids, mat = _index(book)
    if len(ids) and len(re.findall(r"[^\W\d_]", query)) >= 6:
        q = await ubvec.embed([query[:500]])
        if q:
            qv = np.frombuffer(q[0], dtype=np.int8).astype(np.float32)
            # В дробные числа переводим кусками по 1024 строки (~1 МБ временно), а не всю матрицу:
            # иначе при каждом поиске снова выделялись бы те же ~24 МБ float32.
            sims = np.empty(len(ids), dtype=np.float32)
            for a in range(0, len(ids), 1024):
                sims[a:a + 1024] = mat[a:a + 1024].astype(np.float32) @ qv
            sims /= 127.0 * 127.0
            for n, x in enumerate(np.argsort(-sims)[:8]):
                if sims[x] < floor:
                    break
                rank[int(ids[x])] = rank.get(int(ids[x]), 0) + 1 / (n + 3)
    out = []
    with ubdb._lock:
        for i, score in sorted(rank.items(), key=lambda kv: -kv[1])[:k]:
            row = ubdb.db().execute("SELECT chapter, title, text FROM lore WHERE id = ?", (i,)).fetchone()
            if row:
                out.append({"chapter": row[0], "title": row[1], "text": row[2], "score": round(score, 3)})
    return out


def _keyword_hits(book: str, en: str) -> list[int]:
    """Куски книги по ключевым словам: сначала строго (все имена вместе), потом мягче."""
    generic = {"shadow", "slave", "plot", "arc", "story", "book", "novel", "chapter", "character", "event", "events"}
    words = [w for w in re.findall(r"[^\W\d_][\w'-]{2,}", en or "") if w.lower() not in generic][:10]
    hits = []
    if words:
        def q(w: str) -> str:
            # Слово по началу и его начальная форма: «Юаня» найдёт и «Юань».
            n, lem = ubmorph.norm(w), ubmorph.lemma(w)
            return f'("{n}"* OR "{lem}")' if lem != n else f'"{n}"*' 
        names = [w for w in words if w[0].isupper()]
        rest = [w for w in words if not w[0].isupper()]
        # Сначала строго: все имена вместе и хоть одно из остальных слов; не нашлось — любые слова.
        exprs = []
        if names:
            exprs.append(" AND ".join(q(w) for w in names) + (" AND (" + " OR ".join(q(w) for w in rest) + ")" if rest else ""))
            if rest:
                exprs.append(" AND ".join(q(w) for w in names))
        exprs.append(" OR ".join(q(w) for w in words))
        with ubdb._lock:
            for expr in exprs:
                try:
                    hits = ubdb.db().execute(
                        "SELECT lore_fts.rowid FROM lore_fts JOIN lore ON lore.id = lore_fts.rowid "
                        "WHERE lore_fts MATCH ? AND lore.book = ? ORDER BY bm25(lore_fts) LIMIT 8",
                        (expr, book)).fetchall()
                except Exception:  # noqa: BLE001
                    hits = []
                if hits:
                    break
    return [h[0] for h in hits]


def hint(found: list[dict]) -> str:
    """Справка для модели. Отвечать по ней своими словами — не пересказывать текст книги."""
    if not found:
        return ""
    blocks = [(f"[{r['title']}]" if re.search(r"глава|chapter", r["title"], re.I)
               else f"[глава {r['chapter']} «{r['title']}»]") + f"\n{r['text'][:2400]}" for r in found]
    return ("\n\nСправка из самой книги (это для тебя, а не для чата). Если она отвечает "
            "на вопрос — ответь коротко по-русски своими словами, как читавший: одна-две фразы, имена как их "
            "называют в чате (Санни, Нефис, Кассия…), можно сказать примерно, в какой главе это было. Не цитируй "
            "и не пересказывай текст длинно, не спойлери сверх того, что спросили. Если справка не про то — "
            "отвечай как обычно и не выдумывай сюжет:\n" + "\n\n".join(blocks))
