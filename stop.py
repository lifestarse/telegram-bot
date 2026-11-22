"""Останавливает только этого бота — по PID из bot.pid.

Раньше для перезапуска использовался taskkill по имени python.exe,
который заодно убивал все остальные скрипты пользователя.
"""
import os
import signal
import subprocess
import sys

from config import PID_FILE


def running(pid: int) -> bool:
    """Жив ли процесс и это действительно наш бот, а не занятый заново PID."""
    out = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True,
    ).stdout
    return "python" in out.lower()


def main() -> int:
    if not PID_FILE.exists():
        print("bot.pid не найден — бот, похоже, не запущен")
        return 1

    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        print(f"Не удалось прочитать bot.pid: {exc}")
        return 1

    if not running(pid):
        print(f"Процесс {pid} уже не работает")
        PID_FILE.unlink(missing_ok=True)
        return 0

    try:
        os.kill(pid, signal.SIGTERM)
        print(f"Бот остановлен (PID {pid})")
    except OSError:
        # SIGTERM на Windows работает не всегда — добиваем адресно по PID.
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        print(f"Бот остановлен принудительно (PID {pid})")

    PID_FILE.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
