"""Запуск кода модели в изолированном контейнере.

Код выполняется в контейнере: своя файловая система, никакой сети,
ограничение по памяти и процессору. Обычным процессом (без контейнера) он
запускается только при явном RUN_PYTHON_UNSANDBOXED=1: тогда ключей он не
видит (окружение чистится, секреты вырезаются из вывода), но файловую
систему машины читать может.

Docker ищется сам — сначала нативный, потом внутри WSL. Если его нет,
код не выполняется вовсе (см. RUN_PYTHON_UNSANDBOXED в config.py).
"""
import asyncio
import logging
import os
import shutil
import time
import uuid

from config import (
    SANDBOX_CPUS,
    SANDBOX_ENABLED,
    SANDBOX_FILE_MAX,
    SANDBOX_IMAGE,
    SANDBOX_MAX_CONTAINERS,
    SANDBOX_MEMORY,
    SANDBOX_NETWORK,
)

log = logging.getLogger(__name__)

# Как звать docker: () — не найден, иначе префикс команды.
_docker_cmd: tuple | None = None
_checked = False
_checked_at = 0.0
_probe_lock: asyncio.Lock | None = None
# Неудачную проверку помним недолго: docker мог просто ещё не подняться после перезагрузки.
_RETRY_AFTER = 300
# Больше этого из вывода кода не читаем: бесконечный print не должен съесть память бота.
_OUTPUT_LIMIT = 2_000_000
# Одновременно работающие контейнеры. Без предела пачка сообщений с кодом поднимала десятки
# контейнеров по 512 МБ, и сервер уходил в своп вместе с ботом.
# Предел — на процесс: бот и юзербот — разные службы, и у каждой свои SANDBOX_MAX_CONTAINERS мест.
_slots = asyncio.Semaphore(SANDBOX_MAX_CONTAINERS)
# Дольше этого очереди не ждём: лучше честно сказать «занято», чем висеть до таймаута запроса.
_SLOT_WAIT = 120
_releasers: set = set()   # задачи, отпускающие место после run_script; держим ссылки, чтобы их не съел GC


def _limits() -> list[str]:
    """Общие пределы контейнера (и для run, и для start)."""
    return [
        f"--network={SANDBOX_NETWORK}", f"--memory={SANDBOX_MEMORY}", f"--cpus={SANDBOX_CPUS}",
        "--pids-limit=128",
        # Предел размера одного файла (в байтах). Без него код создавал разреженный файл на
        # терабайт мгновенно, а бот потом жал его и резал на тома прямо в цикле событий.
        "--ulimit", f"fsize={SANDBOX_FILE_MAX}:{SANDBOX_FILE_MAX}",
    ]


async def _take_slot() -> bool:
    """Ждёт свободное место под контейнер. False — очередь не подошла за _SLOT_WAIT секунд."""
    try:
        await asyncio.wait_for(_slots.acquire(), _SLOT_WAIT)
        return True
    except asyncio.TimeoutError:
        log.warning("Песочница: все %s мест заняты дольше %s c", SANDBOX_MAX_CONTAINERS, _SLOT_WAIT)
        return False


async def _probe(cmd: tuple) -> bool:
    """Отвечает ли docker на эту команду."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, "info", "--format", "{{.ServerVersion}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        return proc.returncode == 0 and bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


async def docker_command() -> tuple | None:
    """Ищет рабочий docker. Результат запоминается на весь запуск."""
    global _probe_lock
    if _checked and (_docker_cmd or not SANDBOX_ENABLED or time.monotonic() - _checked_at < _RETRY_AFTER):
        return _docker_cmd
    if _probe_lock is None:
        _probe_lock = asyncio.Lock()
    # Под замком: иначе второй запрос, пришедший во время проверки, увидит «не найден» и пойдёт без контейнера.
    async with _probe_lock:
        if _checked and (_docker_cmd or not SANDBOX_ENABLED or time.monotonic() - _checked_at < _RETRY_AFTER):
            return _docker_cmd
        return await _find_docker()


async def _find_docker() -> tuple | None:
    global _docker_cmd, _checked, _checked_at
    if not SANDBOX_ENABLED:
        log.info("Песочница отключена в настройках")
        _docker_cmd = None
        _checked = True
        return None

    candidates = []
    if shutil.which("docker"):
        candidates.append(("docker",))
    # Docker Engine внутри WSL: не требует прав администратора Windows,
    # в отличие от Docker Desktop.
    if shutil.which("wsl"):
        candidates.append(("wsl", "-e", "docker"))

    for cmd in candidates:
        if await _probe(cmd):
            log.info("Песочница: docker найден (%s)", " ".join(cmd))
            _docker_cmd = cmd
            _checked = True
            _checked_at = time.monotonic()
            return cmd

    log.warning(
        # По умолчанию (RUN_PYTHON_UNSANDBOXED=0) без докера код не выполняется
        # вовсе — раньше здесь писали, что он идёт обычным процессом, и это сбивало с толку.
        "Docker не найден — код не выполняется "
        "(без контейнера только при RUN_PYTHON_UNSANDBOXED=1)."
    )
    _docker_cmd = None
    _checked = True
    _checked_at = time.monotonic()
    return None


async def _read_capped(proc) -> bytes:
    """Читает вывод до конца, но хранит только первые _OUTPUT_LIMIT байт."""
    chunks, size = [], 0
    while True:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            break
        if size < _OUTPUT_LIMIT:
            chunks.append(chunk[: _OUTPUT_LIMIT - size])
        size += len(chunk)
    await proc.wait()
    raw = b"".join(chunks)
    if size > _OUTPUT_LIMIT:
        raw += "\n[вывод обрезан: слишком длинный]".encode()
    return raw


def _to_container_path(windows_path: str, cmd: tuple) -> str:
    """Путь для монтирования. Из WSL диск C: виден как /mnt/c."""
    if cmd and cmd[0] == "wsl":
        path = windows_path.replace("\\", "/")
        if len(path) > 1 and path[1] == ":":
            return f"/mnt/{path[0].lower()}{path[2:]}"
        return path
    return windows_path


async def ensure_image(cmd: tuple) -> bool:
    """Тянет образ, если его ещё нет локально."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, "image", "inspect", SANDBOX_IMAGE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        if await proc.wait() == 0:
            return True

        log.info("Скачиваю образ песочницы %s (это разово)", SANDBOX_IMAGE)
        proc = await asyncio.create_subprocess_exec(
            *cmd, "pull", SANDBOX_IMAGE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=300)
        if proc.returncode == 0:
            return True
        log.warning("Не скачать образ: %s", (err or b"").decode(errors="replace")[:200])
    except Exception as exc:  # noqa: BLE001
        log.warning("Ошибка при подготовке образа: %s", exc)
    return False


async def run(workdir: str, script_name: str, timeout: int,
              inputs: str | None = None) -> tuple[str, bool]:
    """Выполняет скрипт в контейнере.

    inputs — папка с входными файлами (вложения задачи): видна коду как /in,
    только для чтения. Лежит вне /work, поэтому обратно в чат не уходит.

    Возвращает (вывод, получилось ли). Второй флаг False означает,
    что контейнер недоступен и нужно откатиться на обычный процесс.
    """
    cmd = await docker_command()
    if not cmd or not await ensure_image(cmd):
        return "", False
    if not await _take_slot():
        # True: контейнер есть, просто занят — откатываться на запуск без песочницы нельзя.
        return "[песочница занята другими задачами, попробуй чуть позже]", True
    try:
        return await _run_in_slot(cmd, workdir, script_name, timeout, inputs)
    finally:
        _slots.release()


async def _run_in_slot(cmd: tuple, workdir: str, script_name: str, timeout: int,
                       inputs: str | None) -> tuple[str, bool]:
    # Контейнер работает от пользователя 1000, а папку создал бот (на сервере
    # это root). Без открытых прав код не сможет записать в неё результат —
    # график или таблицу. Папка временная и удаляется после отправки.
    try:
        os.chmod(workdir, 0o777)
    except OSError as exc:
        log.debug("Права на %s не изменить: %s", workdir, exc)

    mount = _to_container_path(workdir, cmd)
    # Имя нужно, чтобы убить контейнер по таймауту: kill самого `docker run`
    # останавливает только клиент, а контейнер продолжает жить и писать в
    # рабочую папку — например, подменять файл ссылкой на .env, пока бот его
    # проверяет и отправляет.
    name = f"sbx_{uuid.uuid4().hex[:12]}"
    args = [
        *cmd, "run", "--rm", "--name", name,
        # Своя файловая система: код видит только рабочую папку.
        "-v", f"{mount}:/work",
        "-w", "/work",
        # Вложения задачи — отдельно и только для чтения: код их не испортит,
        # а сканер созданных файлов (он смотрит в /work) не отправит их обратно.
        *(["-v", f"{_to_container_path(inputs, cmd)}:/in:ro"] if inputs else []),
        # Сеть отключена: код не сможет ни утащить данные наружу,
        # ни скачать что-то постороннее. Пределы памяти, процессора, процессов
        # и размера файлов — чтобы бесконечный цикл или утечка не положили машину.
        *_limits(),
        # Обычный пользователь вместо root, без права повышать привилегии.
        "--user", "1000:1000",
        "--security-opt", "no-new-privileges",
        SANDBOX_IMAGE,
        # Второй рубеж на случай, если docker rm ниже не сработает: внутри
        # контейнера код сам умрёт по таймауту.
        "timeout", "-s", "KILL", str(timeout + 5),
        "python", "-u", script_name,
    ]

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Контейнер не запустился (%s), выполняю без него", exc)
        return "", False
    try:
        raw = await asyncio.wait_for(_read_capped(proc), timeout=timeout + 15)
        return raw.decode("utf-8", errors="replace"), True
    except asyncio.TimeoutError:
        await _stop(cmd, name, proc)
        return f"[прервано: код выполнялся дольше {timeout} c]", True
    except asyncio.CancelledError:
        # Запрос отменили (рестарт, новое сообщение) — контейнер не оставляем.
        await asyncio.shield(_stop(cmd, name, proc))
        raise


async def start(workdir: str, script_name: str, timeout: int):
    """Запускает скрипт в контейнере и оставляет открытыми stdin/stdout — для скриптов, которые по ходу
    работы обращаются к боту (run_script). Возвращает (процесс, имя контейнера, команда docker) или None,
    если контейнер недоступен. Те же ограничения, что у run(): без сети, без root, пределы памяти и процессов."""
    cmd = await docker_command()
    if not cmd or not await ensure_image(cmd):
        return None
    if not await _take_slot():
        return None
    try:
        os.chmod(workdir, 0o777)
    except OSError as exc:
        log.debug("Права на %s не изменить: %s", workdir, exc)
    name = f"sbx_{uuid.uuid4().hex[:12]}"
    args = [
        *cmd, "run", "--rm", "-i", "--name", name,
        "-v", f"{_to_container_path(workdir, cmd)}:/work", "-w", "/work",
        *_limits(), "--user", "1000:1000", "--security-opt", "no-new-privileges",
        SANDBOX_IMAGE, "timeout", "-s", "KILL", str(timeout + 5), "python", "-u", script_name,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, limit=4 * 1024 * 1024)
    except BaseException:
        _slots.release()
        raise
    # Место отпускаем, когда клиент `docker run` завершится (сам или через stop()): вызывающий код
    # здесь не обязан помнить про очередь.
    task = asyncio.create_task(_release_after(proc))
    _releasers.add(task)
    task.add_done_callback(_releasers.discard)
    return proc, name, cmd


async def _release_after(proc) -> None:
    try:
        await proc.wait()
    finally:
        _slots.release()


async def stop(cmd: tuple, name: str, proc) -> None:
    await _stop(cmd, name, proc)


async def _stop(cmd: tuple, name: str, proc) -> None:
    """Убивает и клиент `docker run`, и сам контейнер."""
    if proc is not None and proc.returncode is None:
        proc.kill()
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
    try:
        killer = await asyncio.create_subprocess_exec(
            *cmd, "rm", "-f", name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=20)
    except Exception as exc:  # noqa: BLE001
        log.warning("Песочница: контейнер %s не удалён: %s", name, exc)


def status() -> str:
    """Строка о состоянии песочницы — для команды /model и диагностики."""
    if not SANDBOX_ENABLED:
        return "выключена в настройках"
    if not _checked:
        return "ещё не проверялась"
    if _docker_cmd:
        return f"контейнер ({' '.join(_docker_cmd)}, образ {SANDBOX_IMAGE})"
    return "docker не найден — код не выполняется (см. RUN_PYTHON_UNSANDBOXED)"
