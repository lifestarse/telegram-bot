"""Большой текст по частям: план → памятка (глоссарий, тон) → части параллельно → сборка в файл.

Одна модель не пишет 100 КБ за один ответ: упирается в таймаут, недотягивает объём или
добивает его циклами из одних и тех же фраз. Поэтому как в редакции: редактор составляет
план, второй — памятку для авторов (имена, термины, тон), потом несколько авторов пишут
части одновременно, каждый по своему пункту плана, а код собирает книгу.

Размер части ~8 КБ (≈4000 знаков, ≈600 слов): короче (3 КБ ≈ 250 слов) — каждый кусок
обрастает своим вступлением и концовкой, текст рвётся, а запросов вдвое-втрое больше
(у сильных моделей лимит запросов в минуту и в сутки); длиннее — модель пишет минутами
и не дотягивает объём.
"""
import asyncio
import collections
import html
import json
import logging
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from google.genai import types

import config
import gemini_client

log = logging.getLogger(__name__)

# Своя фаза ротации моделей: запросы книги не сдвигают стартовую модель ответов в чате.
gemini_client._current.setdefault("longtext", 0)

PART_KB = 8          # целевой размер части в КБ UTF-8 (кириллица — 2 байта на знак)
MIN_KB, MAX_KB = 10, 250
MAX_PARTS = 32
PARALLEL = 5         # авторов одновременно: больше — упрёмся в минутные лимиты ключей
REQ_TIMEOUT = 150    # с на один запрос к модели
# Пишем, пока текст не готов целиком: неполный не отдаём. Упавший запрос (лимит в минуту,
# перегрузка, кончилась квота) повторяем с растущей паузой. Потолок — аварийный, на случай,
# если квоты кончились у всех моделей на сутки: тогда честно говорим, что не дописали.
MAX_SECONDS = int(os.getenv("LONGTEXT_MAX_SECONDS", str(3 * 3600)))
BACKOFF = (15, 30, 60, 120, 300)
FORMATS = ("epub", "fb2", "docx", "txt", "md")

PLAN_PROMPT = """Ты — редактор. Тебе дают заказ на большой текст. Составь подробный план ровно из {n} частей.
Жанр (эссе, рассказ, повесть, статья, доклад, сборник…) определи по заказу.
Для каждой части — короткий заголовок (без номера) и 3–5 предложений о том, что ИМЕННО в ней: конкретные события, сцены, аргументы, примеры, детали. Части не повторяют друг друга: каждая двигает текст дальше, у целого есть начало, развитие и финал.
Верни только JSON без пояснений: {{"title": "название всего текста", "genre": "жанр", "parts": [{{"title": "...", "summary": "..."}}]}}"""

BIBLE_PROMPT = """Ты — редактор. По заказу и плану составь памятку для авторов, которые будут писать части текста одновременно, не видя друг друга. До 2500 знаков:
- глоссарий: имена, прозвища, места, термины — как пишутся и кто есть кто;
- лицо повествования (я / он / мы), время, тон, уровень языка, длина фраз;
- сквозные мотивы и детали, которые должны совпадать во всех частях;
- чего избегать (повторы, канцелярит, пересказ других частей).
Только памятка, без вступлений."""

WRITER_PROMPT = """Ты — автор одной части большого текста. Остальные части по тому же плану одновременно пишут другие авторы.
- Пиши ТОЛЬКО свою часть — ровно то, что в её пункте плана. Чужие пункты не пересказывай и не забегай вперёд.
- Без заголовка, без вступлений вроде «В этой части…» и без итогов всего текста (кроме последней части).
- Держись памятки: имена, тон, лицо повествования.
- Живой связный текст абзацами, без списков и markdown, без повторов одних и тех же фраз.
- Объём — около {words} слов ({chars} знаков). Это важно: не короче."""

_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _models() -> list[str]:
    strong = getattr(gemini_client, "MODELS", None) or config.MODELS
    weak = getattr(gemini_client, "WEAK_MODELS", None) or config.WEAK_MODELS
    # Gemma не принимает thinking_level (400 на каждый запрос) — только зря тратит время.
    return [m for m in dict.fromkeys(list(strong) + list(weak)) if not m.startswith("gemma")]


def _cfg(system: str, thinking: str | None = None, as_json: bool = False) -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json" if as_json else None,
        thinking_config=types.ThinkingConfig(thinking_level=thinking or gemini_client.THINKING_LEVEL),
    )


async def _ask(system: str, text: str, timeout: float, thinking: str | None = None, as_json: bool = False) -> str:
    response, model = await asyncio.wait_for(
        gemini_client._request(_models(), "longtext", [gemini_client.user_part(text)],
                               cfg=_cfg(system, thinking, as_json)),
        timeout,
    )
    out = (response.text or "").strip()
    if not out:
        raise RuntimeError(f"{model}: пустой ответ")
    return out


def _json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def _clean(text: str, title: str) -> str:
    """Убирает markdown и заголовок, если автор всё же его поставил."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    lines = [ln.strip() for ln in text.splitlines()]
    while lines and (not lines[0] or lines[0].startswith("#") or lines[0].strip("«»\"' .") == title.strip("«»\"' .")):
        lines.pop(0)
    lines = [re.sub(r"^#+\s*", "", ln) for ln in lines]
    return "\n".join(lines).strip()


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]


def _x(text: str) -> str:
    return html.escape(_BAD_XML.sub("", text), quote=False)


# ---------- сборка файлов ----------

def _build_txt(title, author, chapters) -> bytes:
    out = [title, f"{author}" if author else "", ""]
    for t, paras in chapters:
        out += ["", t, ""] + paras
    return "\n".join(out).strip().encode("utf-8")


def _build_md(title, author, chapters) -> bytes:
    out = [f"# {title}"] + ([f"*{author}*"] if author else [])
    for t, paras in chapters:
        out += ["", f"## {t}", ""] + ["\n\n".join(paras)]
    return "\n".join(out).encode("utf-8")


def _build_docx(title, author, chapters, path: Path) -> None:
    import docx
    d = docx.Document()
    d.core_properties.title = title
    d.core_properties.author = author or ""
    d.add_heading(title, 0)
    if author:
        d.add_paragraph(author)
    for i, (t, paras) in enumerate(chapters):
        if i:
            d.add_page_break()
        d.add_heading(t, 1)
        for p in paras:
            d.add_paragraph(p)
    d.save(str(path))


def _build_fb2(title, author, chapters, lang) -> bytes:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    who = f"<author><nickname>{_x(author or 'Автор')}</nickname></author>"
    body = "".join(
        f"<section><title><p>{_x(t)}</p></title>" + "".join(f"<p>{_x(p)}</p>" for p in paras) + "</section>"
        for t, paras in chapters)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">'
            f"<description><title-info><genre>prose_contemporary</genre>{who}<book-title>{_x(title)}</book-title>"
            f"<lang>{lang}</lang></title-info><document-info>{who}<program-used>telegram-bot longtext</program-used>"
            f'<date value="{today}">{today}</date><id>{uuid.uuid4()}</id><version>1.0</version></document-info>'
            f"</description><body><title><p>{_x(title)}</p></title>{body}</body></FictionBook>").encode("utf-8")


def _xhtml(title: str, inner: str, lang: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">'
            f'<head><meta charset="utf-8"/><title>{_x(title)}</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>'
            f"<body>{inner}</body></html>")


def _build_epub(title, author, chapters, lang, path: Path) -> None:
    uid = f"urn:uuid:{uuid.uuid4()}"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = [f"ch{i:03d}" for i in range(1, len(chapters) + 1)]
    css = ("body{font-family:serif;line-height:1.5;margin:0 5%}h1,h2{text-align:center}"
           "p{text-indent:1.5em;margin:0 0 .3em}.author{text-align:center;text-indent:0}")
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>',
                '<item id="title" href="title.xhtml" media-type="application/xhtml+xml"/>']
    manifest += [f'<item id="{i}" href="{i}.xhtml" media-type="application/xhtml+xml"/>' for i in ids]
    spine = '<itemref idref="title"/>' + "".join(f'<itemref idref="{i}"/>' for i in ids)
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{lang}">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="bookid">{uid}</dc:identifier><dc:title>{_x(title)}</dc:title>'
           f'<dc:language>{lang}</dc:language><dc:creator>{_x(author or "Автор")}</dc:creator>'
           f'<meta property="dcterms:modified">{now}</meta></metadata>'
           f'<manifest>{"".join(manifest)}</manifest><spine toc="ncx">{spine}</spine></package>')
    nav = _xhtml("Оглавление", '<nav epub:type="toc" id="toc"><h1>Оглавление</h1><ol>' + "".join(
        f'<li><a href="{i}.xhtml">{_x(t)}</a></li>' for i, (t, _p) in zip(ids, chapters)) + "</ol></nav>", lang)
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
           f'<head><meta name="dtb:uid" content="{uid}"/></head><docTitle><text>{_x(title)}</text></docTitle><navMap>'
           + "".join(f'<navPoint id="np{n}" playOrder="{n}"><navLabel><text>{_x(t)}</text></navLabel>'
                     f'<content src="{i}.xhtml"/></navPoint>' for n, (i, (t, _p)) in enumerate(zip(ids, chapters), 1))
           + "</navMap></ncx>")
    container = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                 "</rootfiles></container>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        # mimetype — первым и без сжатия: так читалки опознают EPUB.
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/toc.ncx", ncx)
        z.writestr("OEBPS/style.css", css)
        z.writestr("OEBPS/title.xhtml", _xhtml(title, f"<h1>{_x(title)}</h1>" + (
            f'<p class="author">{_x(author)}</p>' if author else ""), lang))
        for i, (t, paras) in zip(ids, chapters):
            z.writestr(f"OEBPS/{i}.xhtml", _xhtml(t, f"<h2>{_x(t)}</h2>" + "".join(f"<p>{_x(p)}</p>" for p in paras), lang))


def build_file(fmt: str, title: str, author: str, chapters: list, lang: str, path: Path) -> None:
    """Собирает файл нужного формата. chapters — [(заголовок, [абзацы])]."""
    # Управляющие символы (модели изредка их выдают) ломают XML внутри EPUB, FB2 и DOCX.
    title, author = _BAD_XML.sub("", title), _BAD_XML.sub("", author or "")
    chapters = [(_BAD_XML.sub("", t), [_BAD_XML.sub("", p) for p in paras]) for t, paras in chapters]
    if fmt == "epub":
        _build_epub(title, author, chapters, lang, path)
    elif fmt == "docx":
        _build_docx(title, author, chapters, path)
    elif fmt == "fb2":
        path.write_bytes(_build_fb2(title, author, chapters, lang))
    elif fmt == "md":
        path.write_bytes(_build_md(title, author, chapters))
    else:
        path.write_bytes(_build_txt(title, author, chapters))


# ---------- сам конвейер ----------

# Чаты, где сейчас пишется большой текст: бот по ним видит, что ответ не завис, и не
# обрывает его своим обычным таймаутом.
RUNNING: collections.Counter = collections.Counter()


def is_running(chat: int) -> bool:
    return RUNNING.get(chat, 0) > 0


async def _pause(attempt: int, deadline: float) -> bool:
    """Пауза перед повтором — растёт от 15 с до 5 мин. False — до потолка уже не успеть."""
    wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
    if time.monotonic() + wait > deadline:
        return False
    await asyncio.sleep(wait)
    return True


def _span(seconds: float) -> str:
    return f"{seconds / 60:.0f} мин" if seconds >= 90 else f"{seconds:.0f} с"


async def write(request: str, size_kb: int = 100, fmt: str = "epub", title: str = "", author: str = "",
                chat: int = 0) -> str:
    """Пишет текст целиком и кладёт файл в очередь отправки. Возвращает отчёт для модели."""
    RUNNING[chat] += 1
    try:
        return await _write(request, size_kb, fmt, title, author)
    finally:
        RUNNING[chat] -= 1
        if RUNNING[chat] <= 0:
            RUNNING.pop(chat, None)


async def _write(request: str, size_kb: int, fmt: str, title: str, author: str) -> str:
    started = time.monotonic()
    deadline = started + MAX_SECONDS

    fmt = (fmt or "epub").lower().lstrip(".")
    if fmt not in FORMATS:
        fmt = "txt"
    size_kb = max(MIN_KB, min(int(size_kb or 100), MAX_KB))
    n = max(2, min(MAX_PARTS, round(size_kb / PART_KB)))
    part_bytes = size_kb * 1024 / n
    lang = "ru" if re.search(r"[а-яё]", request, re.IGNORECASE) else "en"
    chars = int(part_bytes / (2 if lang == "ru" else 1))   # кириллица в UTF-8 — 2 байта на знак
    # Авторы стабильно недописывают процентов 20 (замер: 7 КБ вместо 8,5) — просим с запасом.
    ask_chars = int(chars * 1.2)
    words = round(ask_chars / (6.5 if lang == "ru" else 5.5))
    log.info("longtext: %s КБ → %s частей по ~%s знаков, формат %s", size_kb, n, chars, fmt)

    def gave_up(what: str) -> str:
        return (f"Текст НЕ готов: {what}, а за {_span(time.monotonic() - started)} дописать не удалось — "
                "у моделей, скорее всего, кончилась суточная квота (сбрасывается в полночь по "
                "тихоокеанскому времени). Неполный текст не отправлен. Скажи пользователю об этом прямо "
                "и предложи повторить позже.")

    # 1) План — до победного.
    attempt = 0
    while True:
        try:
            plan = _json(await _ask(PLAN_PROMPT.format(n=n),
                                    f"Заказ: {request}" + (f"\nНазвание: {title}" if title else ""),
                                    REQ_TIMEOUT, as_json=True))
            parts = [p for p in plan.get("parts", []) if isinstance(p, dict) and p.get("summary")][:MAX_PARTS]
            if len(parts) >= 2:
                break
            raise ValueError(f"в плане {len(parts)} частей")
        except Exception as exc:  # noqa: BLE001
            log.warning("longtext: план, попытка %s: %s", attempt + 1, str(exc)[:120] or type(exc).__name__)
        if not await _pause(attempt, deadline):
            return gave_up("не составлен даже план")
        attempt += 1
    for p in parts:  # «Часть 3: …» — номера ставит сборка, а не план
        p["title"] = re.sub(r"^\s*(?:часть|глава|chapter|part)\s*\d+\s*[.:—–-]?\s*", "",
                            str(p.get("title", "")), flags=re.IGNORECASE).strip()
    n = len(parts)
    title = title or str(plan.get("title") or "Без названия")[:150]
    outline = "\n".join(f"{i}. {p.get('title', '')}: {p['summary']}" for i, p in enumerate(parts, 1))

    # 2) Памятка — глоссарий, тон, лицо повествования. Желательна, но не обязательна.
    bible = ""
    for attempt in range(3):
        try:
            bible = await _ask(BIBLE_PROMPT, f"Заказ: {request}\n\nНазвание: {title}\n\nПлан:\n{outline}",
                               90, thinking="LOW")
            break
        except Exception as exc:  # noqa: BLE001
            log.warning("longtext: памятка, попытка %s: %s", attempt + 1, str(exc)[:120] or type(exc).__name__)
            if attempt < 2:
                await asyncio.sleep(BACKOFF[attempt])
    bible = bible or "(памятки нет — держись плана и единого тона)"

    # 3) Части — параллельно, каждая до победного.
    gate = asyncio.Semaphore(PARALLEL)
    system = WRITER_PROMPT.format(words=words, chars=ask_chars)

    async def one(i: int, p: dict) -> str | None:
        where = ("Это первая часть — начни текст. " if i == 1 else "") + ("Это последняя часть — заверши текст." if i == n else "")
        text = (f"Заказ: {request}\n\nНазвание: {title}\n\nПамятка:\n{bible}\n\nПлан всего текста:\n{outline}\n\n"
                f"Твоя часть — №{i} из {n}: «{p.get('title', '')}»\n{p['summary']}\n{where}")
        best, fails, short = None, 0, 0
        while True:
            out = None
            async with gate:   # пауза после ошибки — уже вне очереди, чтобы не держать место
                try:
                    out = _clean(await _ask(system, text, REQ_TIMEOUT, thinking="LOW"), p.get("title", ""))
                except Exception as exc:  # noqa: BLE001
                    log.warning("longtext: часть %s, ошибка %s: %s", i, fails + 1, str(exc)[:120] or type(exc).__name__)
            if out:
                if best is None or len(out) > len(best):
                    best = out
                if len(out) >= chars * 0.85 or short >= 2:
                    return best
                short += 1
                text += (f"\n\nПрошлый вариант вышел коротким ({len(out.split())} слов). "
                         f"Нужно около {words} слов — раскрой пункт плана подробнее.")
                continue
            if not await _pause(fails, deadline):
                return best
            fails += 1

    texts = list(await asyncio.gather(*(one(i, p) for i, p in enumerate(parts, 1))))
    missing = [i for i, t in enumerate(texts, 1) if not t]
    if missing:   # полнота обязательна: текст с дырой не отдаём
        return gave_up(f"не написаны части {', '.join(map(str, missing))} из {n}")

    # 4) Сборка.
    import tools
    chapters = [(p.get("title") or f"Часть {i}", _paragraphs(t)) for i, (p, t) in enumerate(zip(parts, texts), 1)]
    stem = re.sub(r"[^\w\- ]+", "", title)[:60].strip() or "text"
    name = tools._safe_name(f"{stem}.{fmt}")
    tools.FILES_DIR.mkdir(parents=True, exist_ok=True)
    path = tools.FILES_DIR / f"{uuid.uuid4().hex[:8]}_{name}"
    build_file(fmt, title, author, chapters, lang, path)
    body = "\n".join(texts)
    kb = len(body.encode("utf-8")) / 1024
    pending = tools._pending_files.get()
    if pending is None:
        pending = []
        tools._pending_files.set(pending)
    pending.append({"path": path, "name": name, "size": path.stat().st_size})
    took = time.monotonic() - started
    log.info("longtext: «%s» — %s частей, %.0f КБ текста из %s заказанных, %.0f c", title, n, kb, size_kb, took)
    short_note = (f" Объём меньше заказанного ({kb:.0f} КБ из {size_kb}) — скажи об этом прямо."
                  if kb < size_kb * 0.9 else "")
    return (f"Готово: «{title}» — {n} частей, {kb:.0f} КБ текста ({len(body.split())} слов; заказано {size_kb} КБ), "
            f"писалось {_span(took)}. Файл {name} отправлен пользователю.{short_note} "
            "Скажи, что файл готов, назови объём; сам текст в ответ не вставляй и не пересказывай.")
