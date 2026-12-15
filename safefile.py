"""Безопасная запись общих файлов настроек: .env и userbot_data/*.json.

Эти файлы правят сразу несколько процессов — админка (Flask, несколько потоков) и сам юзербот. Раньше каждый
читал файл, менял и писал обратно без блокировки и не атомарно: одновременное сохранение теряло чужие
изменения, оборванная запись оставляла пустой или битый файл, а при неудачном чтении бралось «{}» и
затирало все настройки чата (obey, lore, модерацию…).

Здесь:
- locked(path) — межпроцессная блокировка (fcntl.flock на скрытом «.<имя>.lock» рядом с файлом). Держится на
  всё чтение-изменение-запись, поэтому второй писатель видит уже сохранённое первым;
- write_text(path, text) — атомарная запись: временный файл в той же папке, fsync, os.replace. Права и
  владелец прежнего файла сохраняются (у .env — 0600);
- update_json(path, fn, default) — прочитать, изменить, записать под блокировкой. Если существующий непустой
  файл не прочитался, запись отменяется (ReadError): лучше не сохранить одну правку, чем стереть всё остальное.

Модуль без зависимостей: его подключают и юзербот, и пакет админки botadmin (по пути файла).
"""
import contextlib
import copy
import fcntl
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("safefile")

# flock в Linux привязан к открытому файлу, а не к потоку: два потока одного процесса, открывшие замок
# по отдельности, всё равно ждут друг друга. Но на случай, если замок открыть нельзя (чужой владелец),
# держим ещё и замок внутри процесса — потоки админки тогда хотя бы не мешают друг другу.
_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()
# Какие замки уже держит этот поток: вложенный locked() того же файла не берёт flock второй раз — второй
# дескриптор того же процесса ждал бы первый, то есть сам себя, вечно.
_held = threading.local()


# fn в update_json возвращает SKIP, если после чтения выяснилось, что писать нечего (проверка не прошла).
SKIP = object()


class ReadError(Exception):
    """Существующий файл не прочитался или в нём не то, что ждали, — переписывать его нельзя."""


def _real(path) -> Path:
    # Ссылка на .env и сам .env должны запираться одним замком, поэтому замок — рядом с настоящим файлом.
    return Path(os.path.realpath(path))


def _lock_path(path) -> Path:
    real = _real(path)
    return real.with_name(f".{real.name}.lock")   # скрытый: не попадается в списки файлов настроек


@contextlib.contextmanager
def locked(path):
    """Исключительная блокировка файла между процессами на время чтения-изменения-записи."""
    key = str(_real(path))
    held = _held.__dict__.setdefault("keys", set())
    if key in held:
        yield
        return
    with _thread_locks_guard:
        tlock = _thread_locks.setdefault(key, threading.Lock())
    with tlock:
        held.add(key)
        lock = _lock_path(path)
        fd = None
        try:
            # 0644: в замке ничего нет, а открыть его на чтение (flock работает и так) сможет и другой
            # пользователь, если бот и админка когда-нибудь окажутся под разными учётными записями.
            fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        except PermissionError:
            try:
                fd = os.open(lock, os.O_RDONLY)
            except OSError as exc:
                log.warning("замок %s не открыть (%s) — пишу без межпроцессной блокировки", lock, exc)
        except OSError as exc:
            log.warning("замок %s не открыть (%s) — пишу без межпроцессной блокировки", lock, exc)
        try:
            if fd is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            held.discard(key)
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def write_text(path, text: str, mode: int | None = None) -> None:
    """Атомарно заменяет содержимое файла. mode — права нового файла; без него остаются права прежнего
    (а у нового файла — обычные 0644 с учётом umask). Владелец прежнего файла сохраняется, если это позволено."""
    real = _real(path)
    try:
        st = os.stat(real)
    except FileNotFoundError:
        st = None
    if mode is None:
        if st is not None:
            mode = st.st_mode & 0o7777
        else:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(prefix=f".{real.name}.", suffix=".tmp", dir=real.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)   # до записи: секреты из .env ни мгновения не лежат открытыми
            if st is not None:
                try:
                    os.fchown(f.fileno(), st.st_uid, st.st_gid)
                except OSError:
                    pass   # не root — файл останется нашим, как и было бы при обычной записи
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, real)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # Сама замена — запись в папку: без fsync папки после сбоя питания может вернуться старый файл.
    with contextlib.suppress(OSError):
        dfd = os.open(real.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def read_json(path, default):
    """Содержимое JSON-файла. Нет файла или он пустой — копия default. Не прочитался, битый или не того типа
    (ждали словарь — лежит список) — ReadError: такой файл переписывать нельзя."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, UnicodeDecodeError) as exc:
        raise ReadError(f"{p.name}: не прочитался: {exc}") from exc
    if not raw.strip():
        return copy.deepcopy(default)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ReadError(f"{p.name}: битый JSON: {exc}") from exc
    if default is not None and not isinstance(data, type(default)):
        raise ReadError(f"{p.name}: ждали {type(default).__name__}, а там {type(data).__name__}")
    return data


def write_json(path, data, **dumps) -> None:
    """Атомарная запись JSON (без блокировки — для того, что пишется целиком, не по прочитанному)."""
    dumps.setdefault("ensure_ascii", False)
    write_text(path, json.dumps(data, **dumps))


def update_json(path, fn, default, **dumps):
    """Прочитать JSON, дать fn изменить его (на месте или вернуть новое значение) и записать — под блокировкой.
    Возвращает записанное (или SKIP, если fn отказалась от записи). ReadError — файл не прочитался, ничего не записано (вызывающий пишет в лог)."""
    with locked(path):
        data = read_json(path, default)
        got = fn(data)
        if got is SKIP:
            return SKIP
        if got is not None:
            data = got
        write_json(path, data, **dumps)
        return data
