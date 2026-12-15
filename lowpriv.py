"""Запуск ffmpeg, ffprobe и Tesseract на чужих файлах — без прав root и с потолком ресурсов.

Бот работает от root, а ролики, гифки и картинки в эти программы приходят из чатов: дыра в
декодере (их находят регулярно) превратилась бы в root на сервере — с .env, сессиями Telegram
и базами переписки. Поэтому каждая такая программа запускается через prlimit (процессорное
время, память, размер файлов) и setpriv — от отдельного пользователя без доступа к файлам бота
(SANDBOX_USER, по умолчанию botsandbox).

Одной смены пользователя мало: на сервере многое под /opt читается всеми (сессии, базы), а процесс,
отделившийся от ffmpeg, пережил бы таймаут и копался бы в рабочих папках других задач. Поэтому сверх
неё программа идёт в bwrap: видны только /usr (программы и библиотеки) и её рабочая папка, свой /tmp,
свои PID (всё дерево гибнет вместе с ней или при убийстве bwrap), без сети, а окружение — чистое:
ключи из .env, загруженные в os.environ, до неё не доходят ни в каком из режимов.

Пользователя нет (ещё не создали) — работаем как раньше, от текущего пользователя, но с теми же
лимитами и чистым окружением, и один раз пишем предупреждение в лог. bwrap нет или он не
запускается — только смена пользователя, тоже с предупреждением. Файлы для такой программы кладём
в workdir() и передаём её в cmd(wd=...): кроме этой папки, программа файлов бота не видит.
"""
import functools
import logging
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

try:
    import pwd
except ImportError:   # Windows (машина разработки): понижать права там нечем и незачем
    pwd = None

log = logging.getLogger(__name__)

SANDBOX_USER = os.getenv("SANDBOX_USER", "botsandbox")
# Где создавать рабочие папки: по умолчанию системная временная (у службы бота это её личный /tmp).
# Папки бота не годятся — непривилегированный пользователь не пройдёт в них по пути.
SANDBOX_TMP = os.getenv("SANDBOX_TMP", "")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)   # на Windows такого флага нет


@functools.cache
def account() -> tuple[int, int] | None:
    """(uid, gid) пользователя для чужих файлов или None — понижать права некуда или нечем."""
    if pwd is None or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None   # бот и так не root: сменить пользователя без прав нельзя, а нужды нет
    try:
        pw = pwd.getpwnam(SANDBOX_USER)
    except KeyError:
        log.warning("Пользователя %s нет: ffmpeg и Tesseract работают от root (только с лимитами). "
                    "Создайте его: useradd --system --no-create-home --shell /usr/sbin/nologin %s",
                    SANDBOX_USER, SANDBOX_USER)
        return None
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        log.warning("SANDBOX_USER=%s — это root, понижение прав не имеет смысла", SANDBOX_USER)
        return None
    if not shutil.which("setpriv"):
        log.warning("Нет setpriv (util-linux): ffmpeg и Tesseract работают от root")
        return None
    return pw.pw_uid, pw.pw_gid


# Что программе можно знать из окружения: остальное (ключи API, токены Telegram из .env) не передаём.
_PASS_ENV = ("TESSDATA_PREFIX", "OMP_THREAD_LIMIT", "TZ")
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def child_env(wd=None, extra: dict | None = None) -> dict[str, str]:
    """Чистое окружение для программы на чужих данных: PATH, язык, HOME в рабочей папке и разрешённое."""
    env = {"PATH": _PATH, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": str(wd) if wd else "/nonexistent"}
    env.update({k: os.environ[k] for k in _PASS_ENV if k in os.environ})
    env.update(extra or {})
    return env


def _bwrap_argv(wd, env: dict) -> list[str]:
    """bwrap от root: свои пространства имён, видны только /usr и рабочая папка. Права сбрасываются
    (остаются лишь CAP_SETUID/SETGID — для setpriv следом), а дальше setpriv уводит к SANDBOX_USER."""
    out = ["bwrap", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts", "--unshare-cgroup-try",
           # --die-with-parent: бот убил bwrap по таймауту или сам упал — гибнет всё дерево, а не только bwrap.
           # Свой PID-неймспейс: что ffmpeg ни запустит в фоне, умрёт вместе с ним.
           "--die-with-parent", "--new-session", "--clearenv"]
    for k, v in env.items():
        out += ["--setenv", k, v]
    out += ["--ro-bind", "/usr", "/usr"]
    for name in ("bin", "sbin", "lib", "lib32", "lib64"):   # на merged-usr это ссылки в /usr, иначе — папки
        host = "/" + name
        if os.path.islink(host):
            out += ["--symlink", os.readlink(host), host]
        elif os.path.isdir(host):
            out += ["--ro-bind", host, host]
    # Из /etc — только нужное загрузчику библиотек (ffmpeg тянет libblas через alternatives), без секретов.
    out += ["--perms", "0755", "--dir", "/etc",
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    if wd:
        wd = os.path.abspath(str(wd))
        # Родительские папки внутри песочницы создаёт bwrap; с umask службы (077) они были бы закрыты.
        for parent in reversed(Path(wd).parents):
            if str(parent) not in ("/", "/tmp"):
                out += ["--perms", "0755", "--dir", str(parent)]
        out += ["--bind", wd, wd]
    # Текущая папка бота (/opt/telegram-bot) не должна оставаться доступной по относительным путям.
    return out + ["--chdir", "/", "--cap-drop", "ALL", "--cap-add", "CAP_SETUID", "--cap-add", "CAP_SETGID", "--"]


def _setpriv_argv(acc: tuple[int, int]) -> list[str]:
    uid, gid = acc
    return ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--no-new-privs",
            "--inh-caps=-all", "--"]


@functools.cache
def bwrap_ok() -> bool:
    """Работает ли bwrap (один раз пробуем запустить в нём true). Нет — остаётся только смена пользователя."""
    acc = account()
    if not acc:
        return False
    if not shutil.which("bwrap"):
        log.warning("Нет bwrap (пакет bubblewrap): ffmpeg и Tesseract работают от %s без изоляции файлов и "
                    "процессов — видят всё, что читается всеми. Установите: apt install bubblewrap", SANDBOX_USER)
        return False
    try:
        p = subprocess.run(_bwrap_argv(None, child_env()) + _setpriv_argv(acc) + ["true"],
                           capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("bwrap не запускается (%s): ffmpeg и Tesseract — только от %s", exc, SANDBOX_USER)
        return False
    if p.returncode != 0:
        log.warning("bwrap не запускается (%s): ffmpeg и Tesseract — только от %s",
                    p.stderr.decode("utf-8", "replace").strip()[-200:], SANDBOX_USER)
        return False
    return True


def cmd(argv: list[str], *, wd=None, env: dict | None = None, cpu: int = 120, mem_mb: int = 2048,
        fsize_mb: int = 512) -> list[str]:
    """Команда с понижением прав, изоляцией и лимитами. prlimit, bwrap и setpriv заменяют себя
    программой (exec) или ждут её, поэтому таймаут subprocess убивает всё дерево (см. _bwrap_argv).

    wd — рабочая папка (workdir) с файлами программы: только она видна внутри песочницы, поэтому все
    пути в argv должны вести в неё. env — добавки к чистому окружению (child_env).
    cpu — секунды процессорного времени, mem_mb — адресное пространство (у ffmpeg с libx264 оно
    заметно больше реально занятой памяти, отсюда запас), fsize_mb — потолок одного файла на выходе.
    """
    clean = child_env(wd, env)
    out = list(argv)
    acc = account()
    if acc and bwrap_ok():
        out = _bwrap_argv(wd, clean) + _setpriv_argv(acc) + out
    elif shutil.which("env"):
        # Без bwrap окружение чистит env -i (и уводит из папки бота: -C /), а права — setpriv, если есть кому.
        out = ["env", "-i", "-C", "/", "--"] + [f"{k}={v}" for k, v in clean.items()] + out
        if acc:
            out = _setpriv_argv(acc) + out
    elif acc:
        out = _setpriv_argv(acc) + out
    if shutil.which("prlimit"):
        # Лимиты ставит prlimit до смены пользователя: от root можно задать любые, а снять их
        # непривилегированный процесс потом уже не сможет. --nproc считается на всего пользователя
        # (вместе с браузером в его службе) и не даёт форк-бомбе от его имени разрастись.
        out = ["prlimit", f"--cpu={cpu}", f"--as={mem_mb << 20}", f"--fsize={fsize_mb << 20}",
               "--core=0"] + (["--nproc=1024"] if acc else []) + ["--"] + out
    return out


class workdir(tempfile.TemporaryDirectory):
    """Временная папка, в которой программа с пониженными правами читает входные файлы и пишет
    результат. Владелец — SANDBOX_USER (права 0700): другим непривилегированным процессам она
    закрыта, а root (сам бот) читает и удаляет в ней всё и так."""

    def __init__(self, prefix: str = "media_"):
        super().__init__(prefix=prefix, dir=SANDBOX_TMP or None)
        acc = account()
        if acc:
            os.chown(self.name, *acc)

    def __enter__(self) -> Path:
        return Path(self.name)


def stage(src, folder: Path, name: str) -> Path:
    """Кладёт входной файл (путь или байты) в рабочую папку. Пишем с O_EXCL|O_NOFOLLOW: папка
    принадлежит SANDBOX_USER, и подложенная туда ссылка не должна увести запись root-а в чужой файл."""
    dst = Path(folder) / name
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | getattr(os, "O_BINARY", 0), 0o644)
    with os.fdopen(fd, "wb") as f:
        if isinstance(src, (bytes, bytearray)):
            f.write(src)
        else:
            with open(src, "rb") as s:
                shutil.copyfileobj(s, f)
    os.chmod(dst, 0o644)   # umask службы мог срезать чтение для других
    return dst


def read_out(path) -> bytes | None:
    """Читает результат программы. Только обычный файл и не по ссылке: процесс с правами
    SANDBOX_USER мог бы подменить результат символьной ссылкой на /opt/telegram-bot/.env, и бот
    (root) прочитал бы и отправил его. None — файла нет или он не обычный."""
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read()


def collect(path, dst) -> bool:
    """Переносит результат из рабочей папки к боту (тоже без перехода по ссылкам)."""
    data = read_out(path)
    if data is None:
        return False
    Path(dst).write_bytes(data)
    return True
