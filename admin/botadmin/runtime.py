"""Запуск вспомогательных команд бота и сбор истории чатов."""
import json
import os
import subprocess
import time
from .core import BOT, _data, _dir, _env_read, _json_file, _keys, _running, _svc


_hist_procs: dict[str, subprocess.Popen] = {}


def _collecting(name: str) -> bool:
    p = _hist_procs.get(name)
    return bool(p and p.poll() is None)


def _stop_collect(name: str) -> None:
    """Сессию аккаунта может держать только один процесс: фоновый сбор истории уступает любому другому действию
    (бот при запуске всё равно доберёт недостающее сам)."""
    p = _hist_procs.pop(name, None)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            p.kill()


def _collect(name: str) -> None:
    """Сразу после добавления чата собирает его историю (последние сообщения), если бот сейчас не работает.
    Работающий бот делает это сам при перезапуске."""
    if _running(name) or _collecting(name) or not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return
    env = _env_read(name)
    if not env.get("USERBOT_GROUP"):
        return
    penv = {"PATH": "/usr/bin:/bin", "HOME": "/root", "BOT_ENV_FILE": str(_dir(name) / "env")}
    if not _keys(env):
        penv["GEMINI_API_KEY"] = "none"
    _hist_procs[name] = subprocess.Popen([str(BOT / ".venv/bin/python"), "userbot.py", "history"], cwd=str(BOT), env=penv,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _chat_counts(name: str) -> dict:
    import sqlite3
    db = _data(name) / "userbot.db"
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = dict(conn.execute("SELECT chat, COUNT(*) FROM messages GROUP BY chat").fetchall())
        conn.close()
        return rows
    except Exception:  # noqa: BLE001
        return {}


_VIA_BOT = {"resolve", "profile", "dialogs", "join"}


def _bot_listens(name: str) -> bool:
    """Работающий бот принимает служебные запросы (пишет метку раз в секунду) — тогда его не нужно останавливать."""
    try:
        return _running(name) and time.time() - (_data(name) / "ctl" / "alive").stat().st_mtime < 15
    except OSError:
        return False


def _ask_bot(name: str, cmd: str, arg: str, timeout: int) -> tuple[int, str]:
    box = _data(name) / "ctl"
    rid = f"{int(time.time() * 1000)}_{os.getpid()}"
    req, res = box / f"{rid}.req.json", box / f"{rid}.res.json"
    tmp = box / f"{rid}.tmp"
    tmp.write_text(json.dumps({"cmd": cmd, "arg": arg}, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(req)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if res.exists():
            out = res.read_text(encoding="utf-8").strip()
            res.unlink(missing_ok=True)
            return (0, out) if out else (1, "бот не вернул ответ")
        time.sleep(0.3)
    req.unlink(missing_ok=True)
    return 1, "бот не ответил вовремя, попробуйте ещё раз"


def _cli(name: str, *args: str, timeout: int = 90, stdin: str | None = None) -> tuple[int, str]:
    """Действие с аккаунтом экземпляра. Если бот работает и слушает служебные запросы — выполняет он сам,
    своим соединением; иначе запускается отдельный процесс userbot.py (служба при этом должна быть остановлена).
    stdin — секрет (облачный пароль), который нельзя класть в аргументы: их видно всем в ps."""
    if args and args[0] in _VIA_BOT and _bot_listens(name):
        return _ask_bot(name, args[0], args[1] if len(args) > 1 else "", timeout)
    _stop_collect(name)
    env = {"PATH": "/usr/bin:/bin", "HOME": "/root", "BOT_ENV_FILE": str(_dir(name) / "env")}
    if not _keys(_env_read(name)):
        env["GEMINI_API_KEY"] = "none"  # config.py требует хотя бы один ключ, для входа в аккаунт он не нужен
    try:
        p = subprocess.run([str(BOT / ".venv/bin/python"), "userbot.py", *args], cwd=str(BOT), env=env,
                           input=stdin,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "Telegram не ответил вовремя, попробуйте ещё раз"
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip().splitlines()
    return p.returncode, out if p.returncode == 0 else (err[-1] if err else out or "ошибка")


def _ready(name: str) -> bool:
    """Всё ли есть для запуска; заодно ставит/снимает метку ready, по которой служба стартует после перезагрузки."""
    env = _env_read(name)
    acc = _json_file(_dir(name) / "account.json", {})
    ok = bool(acc.get("ok") and _keys(env) and (env.get("USERBOT_GROUP") or env.get("USERBOT_DM_USERS")))
    mark = _dir(name) / "ready"
    if ok:
        mark.touch()
    else:
        mark.unlink(missing_ok=True)
    return ok


def _refresh_chats(name: str) -> bool:
    rc, out = _cli(name, "dialogs", timeout=120)
    if rc != 0:
        return False
    try:
        chats = json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        return False
    (_dir(name) / "dialogs.json").write_text(json.dumps(chats, ensure_ascii=False))
    return True


def _with_stopped(name: str, fn):
    """Выполняет действие с сессией аккаунта. Бот, который слушает служебные запросы, сделает его сам;
    старого (или зависшего) приходится остановить на это время и запустить снова."""
    if _bot_listens(name):
        return fn()
    was = _running(name)
    if was:
        subprocess.run(["systemctl", "stop", _svc(name)], timeout=60)
    try:
        return fn()
    finally:
        if was:
            subprocess.Popen(["systemctl", "start", "--no-block", _svc(name)])
