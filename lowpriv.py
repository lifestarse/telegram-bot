"""Запуск ffmpeg, ffprobe и Tesseract на чужих файлах — без прав root и с потолком ресурсов.

Бот работает от root, а ролики, гифки и картинки в эти программы приходят из чатов: дыра в
декодере (их находят регулярно) превратилась бы в root на сервере — с .env, сессиями Telegram
и базами переписки. Поэтому каждая такая программа запускается через prlimit (процессорное
время, память, размер файлов) и setpriv — от отдельного пользователя без доступа к файлам бота
(SANDBOX_USER, по умолчанию botsandbox).

Пользователя нет (ещё не создали) — работаем как раньше, от текущего пользователя, но с теми же
лимитами, и один раз пишем предупреждение в лог. Файлы для такой программы кладём в workdir():
временную папку, которую этот пользователь может читать и писать, — в папки бота ему хода нет.
"""
import functools
import logging
import os
import shutil
import stat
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


def cmd(argv: list[str], *, cpu: int = 120, mem_mb: int = 2048, fsize_mb: int = 512) -> list[str]:
    """Команда с понижением прав и лимитами. И prlimit, и setpriv заменяют себя программой
    (exec), поэтому PID остаётся тем же — таймаут subprocess убивает саму программу.

    cpu — секунды процессорного времени, mem_mb — адресное пространство (у ffmpeg с libx264 оно
    заметно больше реально занятой памяти, отсюда запас), fsize_mb — потолок одного файла на выходе.
    """
    out = list(argv)
    acc = account()
    if acc:
        uid, gid = acc
        out = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--no-new-privs",
               "--inh-caps=-all", "--"] + out
    if shutil.which("prlimit"):
        # Лимиты ставит prlimit до смены пользователя: от root можно задать любые, а снять их
        # непривилегированный процесс потом уже не сможет.
        out = ["prlimit", f"--cpu={cpu}", f"--as={mem_mb << 20}", f"--fsize={fsize_mb << 20}",
               "--core=0", "--"] + out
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
