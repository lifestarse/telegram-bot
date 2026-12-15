"""Настройка glibc malloc против разрастания памяти от больших буферов.

Импортировать первым, до тяжёлых библиотек и до появления потоков:

    import memtune  # noqa: F401

Зачем. Юзербот качает картинки и видео в bytes (до 10 МБ), декодирует их PIL
в asyncio.to_thread и кодирует в base64/JSON для Gemini. У glibc порог mmap
по умолчанию плавающий: после первого освобождения большого блока он растёт
до 32 МБ, и дальше многомегабайтные буферы ложатся в кучу (brk) и в арены
потоков. Освободить их обратно ОС glibc почти никогда не может — куча
фрагментирована, а на каждый поток executor-а заводится своя арена. Отсюда
живой рост на 50-80 МБ за полчаса работы, который не уходит.

Что делаем:
  * M_MMAP_THRESHOLD = 128 КБ — фиксированный порог: всё крупнее 128 КБ
    выделяется отдельным mmap и при free сразу возвращается ОС (munmap).
    Фиксированное значение заодно выключает «плавание» порога.
  * M_ARENA_MAX = 2 — не больше двух арен на процесс, чтобы потоки
    to_thread не плодили свои кучи с застрявшими кусками.

Цена: на каждый блок больше 128 КБ — пара системных вызовов mmap/munmap.
При нашем темпе (несколько картинок на сообщение) это незаметно.

Если в окружении уже заданы MALLOC_MMAP_THRESHOLD_ / MALLOC_ARENA_MAX
(например, в systemd-юните), их уважаем и сами не трогаем — glibc прочитал
их при старте. На не-glibc системах (macOS, musl, Windows) модуль ничего не делает.
Выключить: MEMTUNE=0.
"""
import ctypes
import ctypes.util
import os
import sys

# Константы из <malloc.h>
_M_MMAP_THRESHOLD = -3
_M_ARENA_MAX = -8

MMAP_THRESHOLD = 128 * 1024
ARENA_MAX = 2

applied: dict[str, int] = {}


def apply() -> dict[str, int]:
    """Выставить параметры malloc. Возвращает то, что реально применили."""
    if os.getenv("MEMTUNE", "1") == "0" or not sys.platform.startswith("linux"):
        return applied
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        mallopt = libc.mallopt
    except (OSError, AttributeError):
        return applied  # не glibc — настраивать нечего
    mallopt.argtypes = (ctypes.c_int, ctypes.c_int)
    mallopt.restype = ctypes.c_int
    # mallopt возвращает 1 при успехе, 0 при ошибке.
    if "MALLOC_MMAP_THRESHOLD_" not in os.environ and mallopt(_M_MMAP_THRESHOLD, MMAP_THRESHOLD) == 1:
        applied["mmap_threshold"] = MMAP_THRESHOLD
    if "MALLOC_ARENA_MAX" not in os.environ and mallopt(_M_ARENA_MAX, ARENA_MAX) == 1:
        applied["arena_max"] = ARENA_MAX
    return applied


apply()
