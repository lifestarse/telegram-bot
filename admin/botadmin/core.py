"""Пути экземпляров, чтение и запись env, общие ответы и перезапуск службы."""
from flask import Blueprint
from flask import abort
from flask import jsonify
from pathlib import Path
import hmac
import json
import os
import re
import subprocess
import threading


HERE = Path(os.environ.get("ECOFLOW_DIR", "/opt/ecoflow"))   # папка панели: токены и ссылки на страницы


BOT = Path(os.environ.get("TELEGRAM_BOT_DIR", "/opt/telegram-bot"))


TOKENS_FILE = HERE / "ext_tokens.json"


PAGE = HERE / "ext_admin.html"


bp = Blueprint("ext_admin", __name__)


_last_code: dict[str, float] = {}


# Основной юзербот владельца обслуживается теми же функциями под именем «main»: его настройки лежат не в
# instances/, а в общем .env и userbot_data. Сюда ecoflow_web кладёт случайный внутренний пропуск — наружу он
# не выдаётся, запросы приходят только из админки владельца (за проверкой Cloudflare Access).
_INTERNAL: dict[str, str] = {}


MAIN = "main"


def _instance(token: str) -> str:
    if token in _INTERNAL:
        return _INTERNAL[token]
    try:
        tokens = json.loads(TOKENS_FILE.read_text())
    except (OSError, ValueError):
        tokens = {}
    for known, name in tokens.items():
        if hmac.compare_digest(known.encode(), token.encode()):
            return name
    abort(404)


def _dir(name: str) -> Path:
    return BOT / "instances" / name


def _data(name: str) -> Path:
    return BOT / "userbot_data" if name == MAIN else _dir(name) / "data"


def _env_file(name: str) -> Path:
    return BOT / ".env" if name == MAIN else _dir(name) / "env"


def _env_read(name: str) -> dict:
    out = {}
    for line in _env_file(name).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _env_write(name: str, env: dict) -> None:
    """Правит файл построчно: комментарии, пустые строки и порядок остаются, меняются только значения.
    В общем .env основного бота лежат и чужие настройки с пояснениями — переписывать его целиком нельзя."""
    f = _env_file(name)
    left = dict(env)
    lines = []
    for line in f.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k = line.split("=", 1)[0].strip()
            if k not in left:
                continue          # ключ убрали
            lines.append(f"{k}={left.pop(k)}")
        else:
            lines.append(line)
    lines += [f"{k}={v}" for k, v in left.items()]
    # Имя временного файла своё на каждую запись: два сохранения разом (и запись ключей со страницы
    # владельца) раньше писали в один и тот же «.env.tmp» и могли подменить друг другу содержимое.
    tmp = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(f)
    finally:
        tmp.unlink(missing_ok=True)


def _dip_rescale(name: str, old, new) -> None:
    """Шкалу дипломатии поменяли — набранные счёты переводим в новую шкалу, чтобы друзья остались друзьями.
    Вызывается до записи настроек и из сохранения вкладки, и из применения шаблона."""
    try:
        old_scale, new_scale = float(old or 100), float(new or 100)
        if new_scale == old_scale or old_scale <= 0 or new_scale <= 0:
            return
        f = _data(name) / "diplomacy.json"
        if not f.exists():
            return
        dip = _json_file(f, {})
        k = new_scale / old_scale
        for e in dip.values():
            e["s"] = round(float(e.get("s", 0)) * k, 2)
            for ev in e.get("log") or []:
                ev["s"] = round(ev.get("s", 0) * k)
                ev["d"] = round(ev.get("d", 0) * k, 1)
        f.write_text(json.dumps(dip, ensure_ascii=False), encoding="utf-8")
    except (ValueError, OSError, AttributeError, TypeError):
        pass


def _keys(env: dict) -> list[tuple[str, str]]:
    return [(k, v) for k, v in env.items() if k.startswith("GEMINI_API_KEY") and v]


def _ordered_keys(env: dict) -> list[str]:
    """Значения ключей в том порядке, в каком их перебирает бот (config.collect_keys)."""
    def order(item):
        suffix = item[0][len("GEMINI_API_KEY"):].lstrip("_")
        return (0, 0, "") if not suffix else (1, int(suffix), "") if suffix.isdigit() else (2, 0, suffix)
    out = []
    for _k, value in sorted(_keys(env), key=order):
        value = value.strip()
        if value and value not in out:
            out.append(value)
    return out


def _owner_id(name: str, env: dict) -> str:
    """Владелец экземпляра. У основного бота OWNER_IDS может не быть в .env: тогда действует значение из config.py
    (теперь там пусто — владельца без явного OWNER_IDS нет)."""
    raw = env.get("OWNER_IDS", "")
    if not raw and name == MAIN:
        try:
            found = re.search(r'getenv\("OWNER_IDS",\s*"([^"]*)"', (BOT / "config.py").read_text(encoding="utf-8"))
            raw = found.group(1) if found else ""
        except OSError:
            raw = ""
    return raw.split(",")[0].strip()


def _svc(name: str) -> str:
    return "userbot" if name == MAIN else f"userbot-{name}"


def _running(name: str) -> bool:
    return subprocess.run(["systemctl", "is-active", _svc(name)], capture_output=True, text=True).stdout.strip() in (
        "active", "activating")


def _json_file(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _err(msg: str, code: int = 400):
    return jsonify({"ok": False, "error": msg}), code


def _tg_error(text: str) -> str:
    known = {
        "PhoneNumberInvalid": "Неверный номер телефона", "PhoneCodeInvalid": "Неверный код",
        "PhoneCodeExpired": "Код устарел — запросите новый", "PasswordHashInvalid": "Неверный пароль двухэтапной проверки",
        "FloodWait": "Telegram просит подождать, попробуйте позже", "2FA": "Нужен пароль двухэтапной проверки",
        "PhoneNumberBanned": "Этот номер заблокирован в Telegram", "code_hash": "Сначала запросите код",
        "SendCodeUnavailable": "Telegram не может отправить код сейчас, попробуйте позже",
    }
    for key, msg in known.items():
        if key.lower() in text.lower():
            return msg
    return "Не получилось: " + text[-160:]


_restart_timers: dict = {}


def _restart_if_running(name: str) -> None:
    """Перезапуск с задержкой: настройки сохраняются по одной, и серия правок подряд даёт один перезапуск, а не десять."""
    import threading
    old = _restart_timers.pop(name, None)
    if old:
        old.cancel()
    if not _running(name):
        return

    def go():
        _restart_timers.pop(name, None)
        if _running(name):
            subprocess.Popen(["systemctl", "restart", "--no-block", _svc(name)])
    t = threading.Timer(6.0, go)
    t.daemon = True
    _restart_timers[name] = t
    t.start()
