"""Локальное чтение текста с картинок и из видео: Tesseract + ffmpeg, без запросов к API.

Главная экономия — распознавать мало кадров: из видео берём до 8 кадров равномерно
по ролику, уменьшаем, выкидываем одинаковые, и лишь остаток отдаём OCR.
"""
import asyncio
import difflib
import io
import os
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

import lowpriv

LANGS = os.getenv("OCR_LANGS", "rus+eng")
MIN_CONF = 60          # слова увереннее этого считаем прочитанными
MAX_FRAMES = 8         # кадров на одно видео
MAX_SECONDS = 120      # смотрим не дальше этого места в ролике
# На сервере 2 ядра — не занимаем оба. Добавка к чистому окружению lowpriv: ключи из .env Tesseract не нужны.
_ENV = {"OMP_THREAD_LIMIT": "1"}
_sem = asyncio.Semaphore(1)
_WORD = re.compile(r"[A-Za-zА-Яа-яЁё0-9]")
_LETTERS = re.compile(r"[A-Za-zА-Яа-яЁё]")


def _prepare(img: Image.Image) -> bytes:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, "white")
        bg.alpha_composite(img)
        img = bg
    img = img.convert("L")
    w, h = img.size
    side = max(w, h)
    if side > 1600:
        k = 1600 / side
        img = img.resize((int(w * k), int(h * k)), Image.LANCZOS)
    elif side < 700:
        k = min(3.0, 1000 / side)
        img = img.resize((int(w * k), int(h * k)), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _tesseract(png: bytes) -> list[str]:
    """Строки уверенно прочитанного текста. Мусор, который Tesseract «видит» на
    фото без текста, отсекаем по уверенности каждого слова."""
    try:
        # Картинка чужая: Tesseract — без прав root и с потолком ресурсов (см. lowpriv).
        p = subprocess.run(lowpriv.cmd(["nice", "-n", "10", "tesseract", "stdin", "stdout", "-l", LANGS, "--psm", "11",
                                        "tsv"], env=_ENV, cpu=30, mem_mb=1536, fsize_mb=16),
                           input=png, capture_output=True, timeout=25)
    except (subprocess.TimeoutExpired, OSError):
        return []
    lines: dict[tuple, list[str]] = {}
    for row in p.stdout.decode("utf-8", "replace").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        word = cols[11].strip()
        if conf < MIN_CONF or not _WORD.search(word):
            continue
        if len(word) == 1 and not word.isdigit() and word.lower() not in "аявиксоуaiyoу":
            continue  # одиночные буквы — почти всегда шум
        lines.setdefault((cols[2], cols[3], cols[4]), []).append(word)
    return [" ".join(ws) for ws in lines.values()]


def _clean(lines: list[str], count: bool = False) -> str:
    """count=True (картинки): повторы строки не выбрасываем молча, а считаем —
    в таблице «Поражение ×14 / Победа ×4» и есть смысл скриншота. Для видео повторы —
    это одна и та же надпись на соседних кадрах, там их считать нельзя."""
    seen: dict[str, int] = {}
    out, reps = [], []
    for line in lines:
        key = re.sub(r"\W+", "", line.lower())
        if key in seen:
            reps[seen[key]] += 1
            continue
        # Обрывки в пару букв («SS», «is») — шум с фактурного фона, не текст.
        if len(_LETTERS.findall(line)) < 4 and not (len(line.split()) >= 2 and len(key) >= 4):
            continue
        # Та же надпись, прочитанная с соседнего кадра чуть иначе («Пишем бредик» /
        # «Пишеморедик») — оставляем первый вариант.
        # Только для видео: на снимке похожие строки (таблица, список, чат) — это разные строки, и склейка
        # превращала «Вася: 100 очков», «Петя: 120 очков» в одну строку «×2».
        near = None if count else next((k for k in seen if difflib.SequenceMatcher(None, key, k).ratio() > 0.6
                                        or (len(key) >= 4 and key in k)), None)
        if near is not None:
            reps[seen[near]] += 1
            continue
        seen[key] = len(out)
        out.append(line.strip(" ‚,.;:|_-—'\"«»"))
        reps.append(1)
    if count:
        out = [f"{t} ×{n}" if n >= 3 else t for t, n in zip(out, reps)]
    return " / ".join(out)


def enough(text: str) -> bool:
    """Текста достаточно, чтобы понять картинку без описания моделью."""
    return len(_LETTERS.findall(text)) >= 12 and len(text.split()) >= 3


def image_text_sync(data: bytes) -> str:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:  # noqa: BLE001 — битая картинка: текста нет
        return ""
    return _clean(_tesseract(_prepare(img)), count=True)


def _ahash(img: Image.Image) -> int:
    small = img.convert("L").resize((16, 16), Image.BILINEAR)
    px = list(small.getdata())
    avg = sum(px) / len(px)
    return sum(1 << i for i, v in enumerate(px) if v > avg)


def video_text_sync(path: str) -> str:
    # Ролик чужой: ffmpeg работает без прав root, поэтому сам файл копируем в его рабочую папку —
    # до папки бота, где ролик скачан, он не дотянется.
    with lowpriv.workdir(prefix="ocr_") as tmp:
        try:
            path = str(lowpriv.stage(path, tmp, "src"))
        except OSError:
            return ""
        # Встроенные субтитры — текст даром, без распознавания.
        subs = ""
        try:
            p = subprocess.run(lowpriv.cmd(["ffmpeg", "-v", "error", "-t", str(MAX_SECONDS), "-i", path, "-map", "0:s:0",
                                            "-f", "srt", "-"], wd=tmp, cpu=20), capture_output=True, timeout=15)
            if p.returncode == 0:
                rows = [l.strip() for l in p.stdout.decode("utf-8", "replace").splitlines()]
                subs = _clean([re.sub(r"<[^>]+>", "", l) for l in rows
                               if l and not l.isdigit() and "-->" not in l])
        except (subprocess.TimeoutExpired, OSError):
            pass
        # Кадры равномерно по ролику, сразу уменьшенные. По смене сцены нельзя:
        # сменившаяся подпись на том же фоне сменой сцены не считается.
        dur = 0.0
        try:
            p = subprocess.run(lowpriv.cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                            "-of", "csv=p=0", path], wd=tmp, cpu=15), capture_output=True, timeout=10)
            dur = float(p.stdout.decode().strip() or 0)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        span = min(dur, MAX_SECONDS) if dur > 0 else 0
        fps = MAX_FRAMES / span if span > MAX_FRAMES / 2 else 2
        try:
            subprocess.run(lowpriv.cmd(["nice", "-n", "10", "ffmpeg", "-v", "error", "-t", str(MAX_SECONDS), "-i", path,
                                        "-vf", f"fps={fps:.4f},scale='min(960,iw)':-2",
                                        "-frames:v", str(MAX_FRAMES), "-threads", "1",
                                        str(Path(tmp) / "f%03d.png")], wd=tmp, cpu=40), capture_output=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            pass
        hashes, lines = [], []
        for f in sorted(Path(tmp).glob("f*.png")):
            try:
                img = Image.open(io.BytesIO(lowpriv.read_out(f) or b""))   # не по ссылке — см. read_out
                img.load()
            except Exception:  # noqa: BLE001
                continue
            h = _ahash(img)
            if any(bin(h ^ o).count("1") <= 2 for o in hashes):
                continue  # почти тот же кадр
            hashes.append(h)
            lines += _tesseract(_prepare(img))
        text = _clean(lines)
        return " / ".join(t for t in (subs, text) if t)


async def image_text(data: bytes) -> str:
    async with _sem:
        return await asyncio.to_thread(image_text_sync, data)


async def video_text(path: str) -> str:
    async with _sem:
        return await asyncio.to_thread(video_text_sync, path)
