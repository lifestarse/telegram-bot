"""Гостевая админка отдельного экземпляра юзербота (чужой аккаунт Telegram, свои ключи, свои чаты).

Вход — по длинному токену в адресе: /ext/<токен>/ (снаружи это lifestarse.com/cat/<токен>/,
запросы приходят через прокси в serve.py лендинга). Токены и имена экземпляров — в ext_tokens.json.
Экземпляр живёт в /opt/telegram-bot/instances/<имя>/: env (настройки, 0600), data/ (сессия, база),
служба systemd userbot-<имя>. Чужому человеку отсюда доступен только его экземпляр.
"""
import hmac
import json
import os
import re
import subprocess
import time
from pathlib import Path

from flask import Blueprint, abort, jsonify, request, send_file

HERE = Path(__file__).parent
BOT = Path("/opt/telegram-bot")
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
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(f)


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


def _usage_path(name: str) -> Path:
    return BOT / "usage.db" if name == MAIN else _dir(name) / "usage.db"


def _db_change(path: Path, change) -> None:
    """Одна короткая транзакция; сбой учёта не должен мешать смене ключа."""
    import sqlite3
    if not path.exists():
        return
    try:
        con = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            change(con, tables)
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        print(f"учёт ключей ({path.name}) не перенесён:", exc)


def _rekey_usage(name: str, before: list[str], after: list[str]) -> None:
    """Базы хранят расход под номером ключа (№1, №2…), а номера сдвигаются при замене ключей. Переносим счётчики
    вслед за самими ключами, а расход удалённых — под номер 0, чтобы новый ключ не получал чужую статистику."""
    if before == after:
        return
    from datetime import datetime
    from zoneinfo import ZoneInfo
    move = {i + 1: after.index(v) + 1 if v in after else 0 for i, v in enumerate(before)}
    day = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")

    def usage_db(con, tables):
        if "usage" in tables:
            rows = con.execute("SELECT key, model, ok, quota, err, last FROM usage WHERE day = ? AND key > 0",
                               (day,)).fetchall()
            con.execute("DELETE FROM usage WHERE day = ? AND key > 0", (day,))
            for key, model, ok, quota, err, last in rows:
                con.execute("INSERT INTO usage (day, key, model, ok, quota, err, last) VALUES (?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(day, key, model) DO UPDATE SET ok = ok + excluded.ok, "
                            "quota = quota + excluded.quota, err = err + excluded.err, "
                            "last = MAX(COALESCE(last, 0), COALESCE(excluded.last, 0))",
                            (day, move.get(key, 0), model, ok, quota, err, last))
        if "exhausted" in tables:
            rows = con.execute("SELECT key, model, quota_id, until FROM exhausted").fetchall()
            con.execute("DELETE FROM exhausted")
            con.executemany("INSERT OR REPLACE INTO exhausted (key, model, quota_id, until) VALUES (?, ?, ?, ?)",
                            [(move[k], m, q, u) for k, m, q, u in rows if move.get(k)])
        if "recent" in tables:
            rows = con.execute("SELECT family, key, ts FROM recent").fetchall()
            con.execute("DELETE FROM recent")
            con.executemany("INSERT INTO recent (family, key, ts) VALUES (?, ?, ?)",
                            [(f, move[k], t) for f, k, t in rows if move.get(k)])

    def vector_db(con, tables):
        if "vec_budget" not in tables:
            return
        rows = con.execute("SELECT key, n FROM vec_budget WHERE day = ?", (day,)).fetchall()   # здесь номера с нуля
        con.execute("DELETE FROM vec_budget WHERE day = ?", (day,))
        for key, n in rows:
            new = move.get(key + 1, 0)
            if new:
                con.execute("INSERT INTO vec_budget (day, key, n) VALUES (?, ?, ?) "
                            "ON CONFLICT(day, key) DO UPDATE SET n = n + excluded.n", (day, new - 1, n))

    _db_change(_usage_path(name), usage_db)
    _db_change(_data(name) / "userbot.db", vector_db)


def _svc(name: str) -> str:
    return "userbot" if name == MAIN else f"userbot-{name}"


def _running(name: str) -> bool:
    return subprocess.run(["systemctl", "is-active", _svc(name)], capture_output=True, text=True).stdout.strip() in (
        "active", "activating")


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


def _cli(name: str, *args: str, timeout: int = 90) -> tuple[int, str]:
    """Действие с аккаунтом экземпляра. Если бот работает и слушает служебные запросы — выполняет он сам,
    своим соединением; иначе запускается отдельный процесс userbot.py (служба при этом должна быть остановлена)."""
    if args and args[0] in _VIA_BOT and _bot_listens(name):
        return _ask_bot(name, args[0], args[1] if len(args) > 1 else "", timeout)
    _stop_collect(name)
    env = {"PATH": "/usr/bin:/bin", "HOME": "/root", "BOT_ENV_FILE": str(_dir(name) / "env")}
    if not _keys(_env_read(name)):
        env["GEMINI_API_KEY"] = "none"  # config.py требует хотя бы один ключ, для входа в аккаунт он не нужен
    try:
        p = subprocess.run([str(BOT / ".venv/bin/python"), "userbot.py", *args], cwd=str(BOT), env=env,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "Telegram не ответил вовремя, попробуйте ещё раз"
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip().splitlines()
    return p.returncode, out if p.returncode == 0 else (err[-1] if err else out or "ошибка")


def _json_file(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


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


@bp.route("/ext/<token>/")
def page(token):
    _instance(token)
    return send_file(PAGE, max_age=0)


@bp.route("/ext/<token>/api/state")
def state(token):
    name = _instance(token)
    env = _env_read(name)
    d = _dir(name)
    chats = _json_file(d / "dialogs.json", [])
    counts = _chat_counts(name)
    chosen = [g for g in env.get("USERBOT_GROUP", "").split(",") if g]
    persona = _data(name) / "persona.txt"
    return jsonify({
        "ok": True,
        "account": _json_file(d / "account.json", {}),
        "phone": env.get("USERBOT_PHONE", ""),
        "code_sent": (d / "data" / "code_hash").exists() and not _json_file(d / "account.json", {}).get("ok"),
        "keys": [{"name": k, "mask": v[:6] + "…" + v[-4:]} for k, v in _keys(env)],
        "chats": [{**c, "have": counts.get(_chat_key(c), 0)} for c in chats], "chosen": chosen,
        "collecting": _collecting(name), "tail": int(env.get("USERBOT_TAIL", "2000") or 2000),
        "dm_users": [{"id": u, **_json_file(d / "dm_users.json", {}).get(u, {"title": "ID " + u, "username": ""})}
                     for u in env.get("USERBOT_DM_USERS", "").split(",") if u],
        "persona": persona.read_text(encoding="utf-8") if persona.exists() else "",
        "dm": env.get("USERBOT_DM", "1" if name == MAIN else "0") == "1",   # у основного бота личка включена по умолчанию
        "assist": _assist_state(env),
        "proxy": bool(env.get("USERBOT_PROXY")),
        "running": _running(name), "ready": _ready(name),
    })


@bp.route("/ext/<token>/api/phone", methods=["POST"])
def phone(token):
    name = _instance(token)
    value = re.sub(r"[\s()-]", "", str((request.get_json(silent=True) or {}).get("phone", "")))
    if not re.fullmatch(r"\+?\d{8,15}", value):
        return _err("Номер нужен в международном формате, например +79991234567")
    if time.time() - _last_code.get(name, 0) < 60:
        return _err("Код уже запрошен, подождите минуту")
    if _running(name):
        return _err("Сначала остановите бота")
    env = _env_read(name)
    env["USERBOT_PHONE"] = value if value.startswith("+") else "+" + value
    _env_write(name, env)
    _last_code[name] = time.time()
    rc, out = _cli(name, "send-code")
    if rc != 0:
        return _err(_tg_error(out))
    where = next((line[7:] for line in out.splitlines() if line.startswith("WHERE: ")), "Код отправлен")
    return jsonify({"ok": True, "where": where})


@bp.route("/ext/<token>/api/code", methods=["POST"])
def code(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    value = re.sub(r"\D", "", str(body.get("code", "")))
    password = str(body.get("password", ""))[:200]
    if not re.fullmatch(r"\d{4,8}", value):
        return _err("Код — это 5 цифр из сообщения Telegram")
    if _running(name):
        return _err("Сначала остановите бота")
    args = ["sign-in", value] + ([password] if password else [])
    rc, out = _cli(name, *args)
    if rc != 0:
        if "2FA" in out or "пароль" in out.lower():
            return jsonify({"ok": False, "need_password": True,
                            "error": "На аккаунте включена двухэтапная проверка — введите ещё и облачный пароль"})
        return _err(_tg_error(out))
    rc, who = _cli(name, "whoami")
    try:
        acc = json.loads(who.splitlines()[-1]) if rc == 0 else {}
    except ValueError:
        acc = {}
    (_dir(name) / "account.json").write_text(json.dumps(acc, ensure_ascii=False))
    (_data(name) / "code_hash").unlink(missing_ok=True)
    _refresh_chats(name)
    _ready(name)
    return jsonify({"ok": bool(acc.get("ok")), "account": acc})


_qr_procs: dict[str, subprocess.Popen] = {}


@bp.route("/ext/<token>/api/qr_start", methods=["POST"])
def qr_start(token):
    """Запускает вход по QR: фоновый процесс держит соединение с Telegram и обновляет код, пока его не отсканируют."""
    name = _instance(token)
    if _running(name):
        return _err("Сначала остановите бота")
    old = _qr_procs.get(name)
    if old and old.poll() is None:
        old.terminate()
        try:
            old.wait(10)
        except subprocess.TimeoutExpired:
            old.kill()
    d = _data(name)
    for f in ("qr.json", "qr_password", "code_hash"):
        (d / f).unlink(missing_ok=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": "/root", "BOT_ENV_FILE": str(_dir(name) / "env")}
    if not _keys(_env_read(name)):
        env["GEMINI_API_KEY"] = "none"
    _qr_procs[name] = subprocess.Popen([str(BOT / ".venv/bin/python"), "userbot.py", "qr-login"], cwd=str(BOT), env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/qr_state")
def qr_state(token):
    name = _instance(token)
    d = _dir(name)
    st = _json_file(d / "data" / "qr.json", {})
    proc = _qr_procs.get(name)
    alive = bool(proc and proc.poll() is None)
    status = st.get("status", "")
    if status == "ok":
        (d / "account.json").write_text(json.dumps(st.get("account", {}), ensure_ascii=False))
        (d / "dialogs.json").write_text(json.dumps(st.get("dialogs", []), ensure_ascii=False))
        (d / "data" / "qr.json").unlink(missing_ok=True)
        _ready(name)
        return jsonify({"ok": True, "status": "ok"})
    if not status:
        return jsonify({"ok": True, "status": "wait" if alive else "none"})
    if status in ("scan", "password") and not alive:
        return jsonify({"ok": True, "status": "none"})  # процесс входа уже завершился — начать заново
    return jsonify({"ok": True, "status": status, "svg": st.get("svg", "") if status == "scan" else "",
                    "url": st.get("url", "") if status == "scan" else "", "error": st.get("error", "")})


@bp.route("/ext/<token>/api/qr_password", methods=["POST"])
def qr_password(token):
    name = _instance(token)
    password = str((request.get_json(silent=True) or {}).get("password", ""))[:200]
    if not password:
        return _err("Введите облачный пароль")
    f = _data(name) / "qr_password"
    f.touch(mode=0o600)
    f.write_text(password, encoding="utf-8")
    return jsonify({"ok": True})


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


@bp.route("/ext/<token>/api/chats_refresh", methods=["POST"])
def chats_refresh(token):
    name = _instance(token)
    ok = _with_stopped(name, lambda: _refresh_chats(name))
    return jsonify({"ok": True}) if ok else _err("Не удалось получить список чатов — войдите в аккаунт заново")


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


def _profile_call(name: str, req: dict | None) -> dict:
    d = _dir(name)
    args = ["profile"]
    req_file = d / "data" / "profile_req.json"
    if req is not None:
        req_file.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        os.chmod(req_file, 0o600)
        args.append(str(req_file))
    try:
        rc, out = _cli(name, *args, timeout=120)
    finally:
        req_file.unlink(missing_ok=True)
    try:
        res = json.loads(out.splitlines()[-1]) if rc == 0 else {"ok": False, "errors": [out[-160:]]}
    except (ValueError, IndexError):
        res = {"ok": False, "errors": ["Telegram не ответил, попробуйте ещё раз"]}
    if res.get("id"):
        acc = {"ok": True, "id": res["id"], "name": res.get("name", ""), "username": res.get("username", ""),
               "first_name": res.get("first_name", ""), "last_name": res.get("last_name", ""),
               "about": res.get("about", ""), "has_photo": res.get("has_photo", False)}
        (d / "account.json").write_text(json.dumps(acc, ensure_ascii=False))
    return res


@bp.route("/ext/<token>/api/profile", methods=["GET", "POST"])
def profile(token):
    """Профиль аккаунта бота: имя, фамилия, «о себе», @имя. GET читает с Telegram, POST меняет указанные поля."""
    name = _instance(token)
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")
    req = None
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        req = {}
        if "first_name" in body:
            first = re.sub(r"\s+", " ", str(body["first_name"])).strip()
            if not 1 <= len(first) <= 64:
                return _err("Имя — от 1 до 64 символов")
            req["first_name"] = first
        if "last_name" in body:
            req["last_name"] = re.sub(r"\s+", " ", str(body["last_name"])).strip()[:64]
        if "about" in body:
            about = str(body["about"]).strip()
            if len(about) > 70:
                return _err("«О себе» — не длиннее 70 символов")
            req["about"] = about
        if "username" in body:
            uname = str(body["username"]).strip().lstrip("@")
            if uname and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", uname):
                return _err("@имя: 5–32 символа, латиница, цифры и подчёркивание, начинается с буквы")
            req["username"] = uname
        if not req:
            return _err("Нечего менять")
    cached = _json_file(_dir(name) / "account.json", {})
    if req is None and "about" in cached and request.args.get("refresh") != "1":
        # Читаем из сохранённого: живой запрос к Telegram на несколько секунд останавливает работающего бота.
        return jsonify({"ok": True, "error": "", "cached": True,
                        "profile": {k: cached.get(k, "") for k in ("first_name", "last_name", "username", "about", "has_photo")}})
    res = _with_stopped(name, lambda: _profile_call(name, req))
    if not res.get("id"):
        return _err("; ".join(res.get("errors") or ["не получилось"]))
    return jsonify({"ok": not res.get("errors"), "error": "; ".join(res.get("errors") or []),
                    "profile": {k: res.get(k, "") for k in ("first_name", "last_name", "username", "about", "has_photo")}})


@bp.route("/ext/<token>/api/photo", methods=["POST"])
def photo(token):
    """Новый аватар: тело запроса — сама картинка (JPEG, PNG или WebP, до 8 МБ)."""
    name = _instance(token)
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")
    data = request.get_data(cache=False)
    if not 1000 <= len(data) <= 8 * 1024 * 1024:
        return _err("Картинка должна быть до 8 МБ")
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        return _err("Нужна картинка JPEG, PNG или WebP")
    d = _data(name)
    raw, jpg = d / "avatar_upload.bin", d / "avatar_upload.jpg"
    raw.write_bytes(data)
    try:
        # Пересохраняем в JPEG: заодно проверка, что это действительно картинка, и без лишних метаданных.
        p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-vf",
                            "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease", "-frames:v", "1",
                            "-map_metadata", "-1", "-q:v", "3", str(jpg)], capture_output=True, timeout=60)
        if p.returncode != 0 or not jpg.exists():
            return _err("Не удалось прочитать картинку")
        res = _with_stopped(name, lambda: _profile_call(name, {"photo": str(jpg)}))
    finally:
        raw.unlink(missing_ok=True)
        jpg.unlink(missing_ok=True)
    if res.get("errors") or not res.get("id"):
        return _err("; ".join(res.get("errors") or ["не получилось"]))
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/chat_join", methods=["POST"])
def chat_join(token):
    """Вступить в группу по ссылке или @username: аккаунт бота сам входит в чат, и чат сразу отмечается."""
    name = _instance(token)
    link = str((request.get_json(silent=True) or {}).get("link", "")).strip()
    link = re.sub(r"^https?://", "", link)
    if not re.fullmatch(r"(?:(?:t|telegram)\.me/)?(?:joinchat/|\+)?@?[\w+\-]{4,64}", link):
        return _err("Нужна ссылка вида t.me/название, t.me/+приглашение или @название")
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")
    res = {"ok": False, "error": "не получилось"}
    was = _running(name)
    via_bot = _bot_listens(name)
    if was and not via_bot:
        subprocess.run(["systemctl", "stop", _svc(name)], timeout=60)
    try:
        rc, out = _cli(name, "join", link if "/" in link or link.startswith(("@", "+")) else "@" + link, timeout=60)
        try:
            res = json.loads(out.splitlines()[-1]) if rc == 0 else {"ok": False, "error": out[-160:]}
        except (ValueError, IndexError):
            res = {"ok": False, "error": "Telegram не ответил, попробуйте ещё раз"}
        if res.get("ok") and res.get("kind") == "user":
            # Человек: вступать некуда — добавляем в список тех, кому бот отвечает в личке.
            env = _env_read(name)
            ids = [u for u in env.get("USERBOT_DM_USERS", "").split(",") if u]
            if str(res["id"]) not in ids:
                ids.append(str(res["id"]))
            env["USERBOT_DM_USERS"] = ",".join(ids)
            _env_write(name, env)
            f = _dir(name) / "dm_users.json"
            known = _json_file(f, {})
            known[str(res["id"])] = {"title": res.get("title", "?"), "username": res.get("username", "")}
            f.write_text(json.dumps(known, ensure_ascii=False))
            _ready(name)
        elif res.get("ok"):
            _refresh_chats(name)
            env = _env_read(name)
            chosen = [g for g in env.get("USERBOT_GROUP", "").split(",") if g]
            for cid in [res["id"]] + ([res["linked"]["id"]] if res.get("linked") else []):
                if str(cid) not in chosen:
                    chosen.append(str(cid))
            env["USERBOT_GROUP"] = ",".join(chosen)
            _env_write(name, env)
            _ready(name)
    finally:
        if was:
            # новый чат бот начнёт обслуживать только после перезапуска; если ничего не добавилось — не трогаем
            if not via_bot:
                subprocess.Popen(["systemctl", "start", "--no-block", _svc(name)])
            elif res.get("ok"):
                subprocess.Popen(["systemctl", "restart", "--no-block", _svc(name)])
    if not res.get("ok"):
        return _err("Не получилось: " + str(res.get("error", "")))
    if not was and res.get("kind") != "user":
        _collect(name)
    note = {"user": "добавлен в личные чаты", "channel": "подписался на канал"}.get(res.get("kind"), "вступил в группу")
    if res.get("linked"):
        note += f" и вступил в его чат обсуждений «{res['linked']['title']}»"
    elif res.get("kind") == "channel":
        note += " (чата обсуждений у него нет — писать бот сможет, только если ему дадут права)"
    return jsonify({"ok": True, "title": res.get("title", ""), "note": note})


@bp.route("/ext/<token>/api/dm_del", methods=["POST"])
def dm_del(token):
    name = _instance(token)
    uid = str((request.get_json(silent=True) or {}).get("id", ""))
    env = _env_read(name)
    env["USERBOT_DM_USERS"] = ",".join(u for u in env.get("USERBOT_DM_USERS", "").split(",") if u and u != uid)
    _env_write(name, env)
    f = _dir(name) / "dm_users.json"
    known = _json_file(f, {})
    known.pop(uid, None)
    f.write_text(json.dumps(known, ensure_ascii=False))
    if not _ready(name) and _running(name):
        subprocess.Popen(["systemctl", "stop", "--no-block", _svc(name)])
    else:
        _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/chats", methods=["POST"])
def chats_save(token):
    name = _instance(token)
    known = {str(c["id"]) for c in _json_file(_dir(name) / "dialogs.json", [])}
    ids = [str(i) for i in (request.get_json(silent=True) or {}).get("ids", []) if str(i) in known]
    env = _env_read(name)
    env["USERBOT_GROUP"] = ",".join(ids)
    _env_write(name, env)
    ready = _ready(name)
    if _running(name) and not ready:
        subprocess.Popen(["systemctl", "stop", "--no-block", _svc(name)])
    elif _running(name):
        _restart_if_running(name)
    else:
        _stop_collect(name)
        _collect(name)
    return jsonify({"ok": True, "count": len(ids)})


@bp.route("/ext/<token>/api/key", methods=["POST"])
def key_add(token):
    name = _instance(token)
    value = str((request.get_json(silent=True) or {}).get("key", "")).strip()
    # Ключи бывают двух видов: старые «AIza…» (39 символов) и новые «AQ.…» с точкой, длиннее.
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{30,300}", value):
        return _err("Это не похоже на ключ Gemini: в нём только латинские буквы, цифры, точка, дефис и подчёркивание. "
                    "Скопируйте ключ целиком на aistudio.google.com/apikey")
    env = _env_read(name)
    if value in env.values():
        return _err("Такой ключ уже добавлен")
    if len(_keys(env)) >= 10:
        return _err("Не больше 10 ключей")
    n = 1
    while f"GEMINI_API_KEY_{n}" in env:
        n += 1
    before = _ordered_keys(env)
    env[f"GEMINI_API_KEY_{n}"] = value
    _env_write(name, env)
    _rekey_usage(name, before, _ordered_keys(env))
    _ready(name)
    _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/key_del", methods=["POST"])
def key_del(token):
    name = _instance(token)
    which = str((request.get_json(silent=True) or {}).get("name", ""))
    env = _env_read(name)
    if not which.startswith("GEMINI_API_KEY") or which not in env:
        return _err("Нет такого ключа")
    before = _ordered_keys(env)
    env.pop(which)
    _env_write(name, env)
    _rekey_usage(name, before, _ordered_keys(env))
    if not _ready(name) and _running(name):
        subprocess.Popen(["systemctl", "stop", "--no-block", _svc(name)])
    elif _running(name):
        subprocess.Popen(["systemctl", "restart", "--no-block", _svc(name)])
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/persona", methods=["POST"])
def persona(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()[:6000]
    f = _data(name) / "persona.txt"
    if text:
        f.write_text(text, encoding="utf-8")
    else:
        f.unlink(missing_ok=True)
    if "dm" in body:
        env = _env_read(name)
        env["USERBOT_DM"] = "1" if body.get("dm") else "0"
        _env_write(name, env)
        _restart_if_running(name)
    return jsonify({"ok": True})


# ---------- настройки поведения ----------
# (ключ env, название, подсказка, вид, мин, макс, значение по умолчанию в единицах админки)
# Виды: pct — проценты (в env доля 0..1), min — минуты (в env секунды), int, hour, bool, sel:<варианты через запятую>.
_VOICES = "Puck,Charon,Fenrir,Orus,Kore,Leda,Aoede,Zephyr"
SETTINGS = [
    ("Активность", [
        ("USERBOT_CHANCE", "Как часто сам вступает в разговор", "Шанс вставить реплику на чужое сообщение, когда его никто не звал.", "pct", 0, 100, 5),
        ("USERBOT_COOLDOWN", "Пауза между своими репликами", "Минут между репликами «просто так». На обращения к нему отвечает всегда.", "min", 1, 720, 30),
        ("USERBOT_MAX_PER_HOUR", "Своих реплик в час, не больше", "", "int", 1, 120, 15),
        ("USERBOT_HELP", "Отвечать на вопросы в общий чат", "Если кто-то задал вопрос всем, бот попробует помочь.", "bool", 0, 1, 1),
        ("USERBOT_OWN_TOPIC", "Сам начинает новые темы", "Доля своих реплик, где он заводит тему, а не реагирует.", "pct", 0, 100, 30),
        ("USERBOT_REACT", "Реакция вместо ответа", "Иногда просто ставит эмодзи на чужое сообщение.", "pct", 0, 100, 5),
        ("USERBOT_QUIET_FROM", "Тихие часы: с", "В эти часы сам не пишет, только отвечает на обращения.", "hour", 0, 23, 1),
        ("USERBOT_QUIET_TO", "Тихие часы: до", "", "hour", 0, 23, 8),
        ("USERBOT_UTC_OFFSET", "Часовой пояс (UTC+)", "Москва — 3, Киев — 2.", "int", -12, 14, 3),
    ]),
    ("Отношение к людям", [
        ("USERBOT_TONE_LIMITS", "Запреты на тон", "Включено — бот не оскорбляет людей и не шутит пошло. Выключено — во всех чатах можно мат без ограничений, оскорбления и пошлые шутки. Откровенные сцены, угрозы и признание, что он бот, запрещены всегда.", "bool", 0, 1, 1),
        ("USERBOT_ATTITUDE", "Отношение ко всем остальным", "0 — тепло и дружелюбно, 3 — колко и язвительно, 5 — с открытым презрением. −1 — не задавать (обычное настроение). Это тон, а не травля: оскорбления за внешность, национальность и семью, угрозы и преследование одного человека бот не пишет.", "int", -1, 5, -1),
        ("USERBOT_LOYALTY", "Преданность вам", "Как бот относится лично к вам: 0 — как ко всем, 5 — безоговорочно на вашей стороне. −1 — не задавать.", "int", -1, 5, -1),
        ("USERBOT_DIPLOMACY", "Дипломатия: люди сами зарабатывают отношение", "У каждого участника появляется скрытый счёт. Добр к боту или вместе с ним идёт против его врагов — счёт растёт, оскорбляет бота или его друзей — падает. Частая лесть подряд весит всё меньше, без общения дружба остывает. Друзьям бот теплее, врагам резче. Отношение, заданное человеку вручную ниже, и преданность вам — важнее.", "bool", 0, 1, 0),
        ("USERBOT_DIP_SCALE", "…шкала отношения: от −N до +N", "Счёт меняется от −N до +N; друг — от четверти шкалы, близкий друг — от 60 %, так же вниз. Очки за поступки от шкалы не зависят: на шкале 10000 отношения копятся в сто раз дольше, чем на 100, — тогда поднимите скорость. Уже набранные счёты пересчитываются в новую шкалу.", "int", 10, 1000000, 100),
        ("USERBOT_DIP_GAIN", "…скорость набора дружбы, %", "100 % — обычная: доброе сообщение даёт +5 очков. 200 % — вдвое быстрее, 50 % — вдвое медленнее.", "int", 0, 1000000, 100),
        ("USERBOT_DIP_LOSS", "…скорость набора вражды, %", "100 % — обычная: оскорбление даёт −5 очков.", "int", 0, 1000000, 100),
        ("USERBOT_DIP_FADE", "…дружба остывает в сутки без общения, % шкалы", "", "int", 0, 100, 2),
        ("USERBOT_DIP_FORGIVE", "…вражда прощается в сутки, % шкалы", "", "int", 0, 100, 1),
    ]),
    ("Как живой человек", [
        ("USERBOT_AWAY", "«Отошёл от телефона»", "Шанс пропасть после ответа; вернувшись, отвечает на накопившееся. 0 — выключить.", "pct", 0, 100, 5),
        ("USERBOT_AWAY_HEAT", "…чаще уходит из перепалки", "Прибавка к шансу за каждый ответ одному человеку подряд.", "pct", 0, 100, 6),
        ("USERBOT_AWAY_MIN", "Отходит минимум на, минут", "", "int", 1, 240, 10),
        ("USERBOT_AWAY_MAX", "Отходит максимум на, минут", "", "int", 1, 480, 40),
        ("USERBOT_REWRITE", "Переделка ответов", "Бот проверяет свой черновик и переписывает его, если тот вышел отпиской, с пафосом, с повторами, слишком длинным или «как у нейросети». Выключено — отвечает с первой попытки, быстрее и живее, но заметнее, что это бот.", "bool", 0, 1, 1),
        ("USERBOT_LEN_CHECK", "…в том числе за длину", "Переписывать ответ, если он длиннее, чем обычно пишут в чате. Работает, только когда переделка включена.", "bool", 0, 1, 1),
        ("USERBOT_SPLIT", "Две фразы — двумя сообщениями", "", "pct", 0, 100, 45),
        ("USERBOT_NO_REPLY", "Отвечает без цитаты", "Как человек, который пишет следом, не нажимая «ответить».", "pct", 0, 100, 35),
        ("USERBOT_TYPO_FIX", "После опечатки дописывает «*слово»", "", "pct", 0, 100, 30),
        ("USERBOT_TYPO_EDIT", "После опечатки правит сообщение", "", "pct", 0, 100, 30),
        ("USERBOT_SELF_DELETE", "Стирает свою реплику («передумал»)", "", "pct", 0, 100, 2),
    ]),
    ("Проверки перед отправкой", [
        ("USERBOT_CHECK_STICKER", "Проверять стикеры", "Перед отправкой бот показывает стикер модели и не шлёт пошлое и оскорбительное. Каждая проверка — запрос к Gemini.", "bool", 0, 1, 1),
        ("USERBOT_CHECK_GIF", "Проверять гифки", "То же для гифок из поиска и из чата: модель смотрит шесть кадров ролика.", "bool", 0, 1, 1),
        ("USERBOT_CHECK_PIC", "Проверять картинки", "То же для картинок из поиска.", "bool", 0, 1, 1),
        ("USERBOT_CHECK_PACKNAME", "Не брать стикеры из паков с грубыми названиями", "Пак, в названии которого есть мат или слова про секс, бот заносит в бан и стикеры из него не шлёт. Выключено — отсеиваются только паки с прямым порно в названии.", "bool", 0, 1, 1),
        ("USERBOT_CHECK_TITLE", "Отсеивать гифки, картинки и звуки по названию", "Находку из поиска бот пропускает, если в её названии или адресе есть мат или слова про секс. Выключено — отсеивается только прямое порно.", "bool", 0, 1, 1),
        ("USERBOT_CHECK_REACT", "Реакции только из безобидного списка", "Выключено — бот может поставить любую реакцию, в том числе насмешливую (🤡, 💩, 👎).", "bool", 0, 1, 1),
    ]),
    ("Фото профиля", [
        ("USERBOT_PHOTO_BLINK", "Иногда показывать фото профиля всем", "Обычно фото видят только контакты, а время от времени — все. Исключения в настройках Telegram («всегда / никогда не показывать») сохраняются. Выключите — бот вернёт «только контакты».", "bool", 0, 1, 0),
        ("USERBOT_PHOTO_OPEN", "…сколько держать открытым, минут", "", "min", 1, 10080, 30),
        ("USERBOT_PHOTO_EVERY", "…как часто открывать: раз в N минут", "Например, 360 — раз в 6 часов. Должно быть больше, чем время открытия.", "min", 2, 43200, 360),
    ]),
    ("Память", [
        ("USERBOT_TAIL", "Сколько последних сообщений собирать при вступлении в чат", "Столько истории бот скачивает сразу, чтобы понимать, о чём тут говорят.", "int", 100, 20000, 2000),
        ("USERBOT_BACKFILL", "Докачивать всю старую историю чата", "В фоне, до самого первого сообщения. В больших чатах это долго и занимает много места.", "bool", 0, 1, 0),
        ("USERBOT_CONTEXT", "Сообщений чата в памяти", "Свежие он видит дословно, старые — кратким пересказом.", "int", 40, 300, 100),
        ("USERBOT_LIVE_LINES", "Из них дословно", "", "int", 10, 80, 30),
        ("USERBOT_THREAD_HOURS", "Разговор с человеком помнит, часов", "", "int", 1, 168, 24),
        ("USERBOT_THREAD_LINES", "…и не больше реплик", "", "int", 5, 80, 30),
    ]),
    ("Голос", [
        ("USERBOT_VOICE", "Голос для голосовых", "Puck, Charon, Fenrir, Orus — мужские; Kore, Leda, Aoede, Zephyr — женские.", "sel:" + _VOICES, 0, 0, "Puck"),
        ("USERBOT_VOICE_FEM", "Голос в женской роли", "Для тех, кому задана роль ниже.", "sel:" + _VOICES, 0, 0, "Leda"),
        ("USERBOT_VOICE_PER_HOUR", "Голосовых в час по своей инициативе", "0 — без ограничения.", "int", 0, 120, 6),
        ("USERBOT_DM_VOICE", "Голосовые в личке", "Бот сам решает, когда ответить в личку голосовым: когда просят голосом или прислали голосовое.", "bool", 0, 1, 0),
        ("USERBOT_DM_GIF", "Гифки в личке", "Бот может добавить к ответу в личке гифку, когда реакция просится гифкой.", "bool", 0, 1, 0),
        ("USERBOT_DM_MEDIA_PER_HOUR", "…голосовых и гифок в личке одному человеку в час", "Сверх этого — обычным текстом.", "int", 1, 60, 6),
    ]),
    ("Команды и лимиты", [
        ("USERBOT_PINGS", "Упоминания через @ по вашей просьбе", "Бот может написать @ник человека, когда об этом просите вы (со своего основного аккаунта), в любом чате. Выключено — @ники из его сообщений вырезаются.", "bool", 0, 1, 0),
        ("USERBOT_PINGS_ALL", "…и по просьбе любого участника", "Осторожно: тогда кто угодно сможет заставить бота пинговать других людей.", "bool", 0, 1, 0),
        ("USERBOT_TOP_ANYONE", "Команда «топ буйных» доступна всем", "Иначе слушается только вас.", "bool", 0, 1, 0),
        ("USERBOT_TOP_GAP", "Пауза между «топами»", "", "min", 0, 720, 5),
        ("USERBOT_CAT_TOP", "Кошкодевочка для самых активных собеседников", "Скольким людям, которые пишут ему чаще всех за неделю. 0 — выключить.", "int", 0, 10, 0),
        ("USERBOT_CMD_PER_HOUR", "Команд «скинь гиф/стикер/голос» в час", "", "int", 0, 300, 40),
        ("USERBOT_ASSIST_PER_HOUR", "Задач помощника в час", "0 — без ограничения.", "int", 0, 300, 20),
        ("USERBOT_DM_PER_HOUR", "Ответов в личке одному человеку в час", "", "int", 1, 200, 30),
    ]),
]
_SET = {k: (kind, lo, hi, dflt) for _g, items in SETTINGS for k, _t, _h, kind, lo, hi, dflt in items}
CHAT_FLAGS = [("loose", "Снять запреты на тон в этом чате (мат, оскорбления, пошлые шутки)", False),
              ("filter_notice", "Писать в чат, когда запрос отклонил фильтр Google", False),
              ("strict_free", "Свои реплики — только по делу", True),
              ("listen_admins", "Выполнять поручения админов этого чата (написать, ответить, позвать кого-то)", False),
              ("youtube", "Делиться роликами с YouTube в тему (видео и шортсы, не больше 4 в час)", False)]
ATTITUDE_NAMES = ["0 — тепло и дружелюбно", "1 — приветливо, с лёгкой иронией", "2 — прохладно и насмешливо",
                  "3 — колко и язвительно", "4 — свысока, с презрением", "5 — с открытым презрением"]
ROLE_PRESETS = {
    "cat": ("Кошкодевочка", "Для {name} ты — его кошкодевочка. С ним ты говоришь в женском роде, ласково и игриво: мурлычешь "
            "(«мур», «мяу», «ня»), зовёшь его «хозяин» или по нику, радуешься каждому его сообщению, заботишься, ревнуешь "
            "к другим, можешь капризничать и обижаться понарошку. Коротко, по-чатовому, одна фраза. Без пошлости и "
            "откровенных сцен: мило и игриво. Отвечаешь ему всегда, SKIP не используй. Ты живая, а не программа."),
    "friend": ("Лучший друг", "Для {name} ты — его лучший друг: всегда на его стороне, поддерживаешь, подкалываешь по-доброму, "
               "помнишь, о чём вы говорили. Отвечаешь ему всегда, SKIP не используй."),
    "rival": ("Вечный соперник", "С {name} у вас вечное шуточное соперничество: споришь с ним, подначиваешь, не уступаешь, но без "
              "злобы и оскорблений. Отвечаешь ему всегда, SKIP не используй."),
}


def _show(key: str, raw: str | None):
    kind, _lo, _hi, dflt = _SET[key]
    if raw is None or raw == "":
        return dflt
    try:
        if kind == "pct":
            return round(float(raw) * 100, 1)
        if kind == "min":
            return round(float(raw) / 60, 1)
        if kind in ("int", "hour", "bool"):
            return int(float(raw))
    except ValueError:
        return dflt
    return raw


def _store(key: str, value) -> str | None:
    kind, lo, hi, _dflt = _SET[key]
    if kind.startswith("sel:"):
        return str(value) if str(value) in kind[4:].split(",") else None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    v = min(max(v, lo), hi)
    if kind == "pct":
        return f"{v / 100:.4f}".rstrip("0").rstrip(".") or "0"
    if kind == "min":
        return str(int(round(v * 60)))
    return str(int(round(v)))


def _chat_key(chat: dict) -> str:
    cid = str(chat["id"])
    return chat.get("username") or (cid[4:] if cid.startswith("-100") else cid.lstrip("-"))


def _chosen_chats(name: str, env: dict) -> list[dict]:
    chosen = {g for g in env.get("USERBOT_GROUP", "").split(",") if g}
    if name == MAIN:   # у основного бота нет dialogs.json: чаты записаны в .env ником или id, названия — в titles.json
        titles = _json_file(_data(name) / "titles.json", {})
        out = []
        for g in [x.strip() for x in env.get("USERBOT_GROUP", "").split(",") if x.strip()]:
            c = {"id": g, "username": "" if g.lstrip("-").isdigit() else g.lstrip("@")}
            out.append({**c, "title": titles.get(_chat_key(c), g)})
        return out
    return [c for c in _json_file(_dir(name) / "dialogs.json", []) if str(c["id"]) in chosen]


def _people(name: str) -> list[dict]:
    """Кого бот уже видел в своих чатах — чтобы выбрать, кому задать роль."""
    import sqlite3
    db = _data(name) / "userbot.db"
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = conn.execute("SELECT sender_id, MAX(name), COUNT(*), GROUP_CONCAT(DISTINCT chat) FROM messages "
                            "WHERE sender_id IS NOT NULL GROUP BY sender_id ORDER BY COUNT(*) DESC LIMIT 1500").fetchall()
        conn.close()
    except Exception:  # noqa: BLE001
        return []
    # chats — в каких чатах человек писал (ключи как в базе; личка — «dm»): для фильтра «только из этого чата»
    out = [{"id": str(r[0]), "name": (r[1] or "?")[:60], "n": r[2],
            "chats": sorted({"dm" if c.startswith("dm_") else c for c in (r[3] or "").split(",") if c})}
           for r in rows if not (r[1] or "").lower().endswith("bot)")]
    # Личка, где писал только бот (человек ещё не ответил): по названию переписки dm_<id>.
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        dm_peers = [r[0][3:] for r in conn.execute("SELECT DISTINCT chat FROM messages WHERE chat LIKE 'dm\\_%' ESCAPE '\\'")]
        conn.close()
    except Exception:  # noqa: BLE001
        dm_peers = []
    me = str(_json_file(_dir(name) / "account.json", {}).get("id") or "") if name != MAIN else \
        str(_json_file(_data(name) / "titles.json", {}).get("_me") or "")
    out = [p for p in out if p["id"] != me]   # сам бот — не «человек»
    dm_peers = [x for x in dm_peers if x != me]
    known = {p["id"]: p for p in out}
    found = _json_file(_dir(name) / "found_users.json", {})
    for pid in dm_peers:
        if not pid.isdigit():
            continue
        if pid in known:
            if "dm" not in known[pid]["chats"]:
                known[pid]["chats"].append("dm")
        else:
            out.append({"id": pid, "name": found.get(pid, "ID " + pid), "n": 0, "chats": ["dm"]})
    return out


def _chat_list(name: str, env: dict) -> list[dict]:
    """Чаты для фильтров: включённые сейчас (по названию), личка, и прежние — только если в них есть люди."""
    out = [{"key": _chat_key(c), "title": str(c.get("title") or _chat_key(c)), "active": True} for c in _chosen_chats(name, env)]
    out.append({"key": "dm", "title": "Личка", "active": True})
    return out


def _settings_state(name: str, env: dict) -> dict:
    d = _data(name)
    chats = []
    for c in _chosen_chats(name, env):
        key = _chat_key(c)
        style = _json_file(d / f"style_{key}.json", {})
        chats.append({"key": key, "title": c["title"],
                      "flags": {f: bool(style.get(f, dflt)) for f, _t, dflt in CHAT_FLAGS},
                      "rules": [r.get("text", "") for r in _json_file(d / f"rules_{key}.json", [])],
                      "listen": [str(x) for x in style.get("listen", [])]})
    roles = _json_file(d / "roles.json", {})
    remember = _json_file(d / "remember.json", {})
    attitudes = _json_file(d / "attitudes.json", {})
    found = _json_file(_dir(name) / "found_users.json", {})
    names = {p["id"]: p["name"] for p in _people(name)}
    return {
        "groups": [{"title": g, "items": [{"key": k, "title": t, "hint": h, "kind": kind, "lo": lo, "hi": hi,
                                           "value": _show(k, env.get(k))} for k, t, h, kind, lo, hi, _d in items]}
                   for g, items in SETTINGS],
        "chat_flags": [{"id": f, "title": t} for f, t, _d in CHAT_FLAGS],
        "chats": chats,
        "roles": [{"id": pid, "name": names.get(pid, found.get(pid, "ID " + pid)), "text": roles.get(pid, ""),
                   "remember": int(remember.get(pid, 0) or 0), "attitude": attitudes.get(pid, -1)}
                  for pid in list(roles) + [a for a in attitudes if a not in roles]],
        "attitude_names": ATTITUDE_NAMES,
        "chat_list": _chat_list(name, env),
        "presets": [{"id": k, "title": v[0]} for k, v in ROLE_PRESETS.items()],
    }


@bp.route("/ext/<token>/api/settings")
def settings_get(token):
    name = _instance(token)
    people = _people(name)
    seen = {p["id"] for p in people}
    people += [{"id": i, "name": n, "n": 0} for i, n in _json_file(_dir(name) / "found_users.json", {}).items() if i not in seen]
    return jsonify({"ok": True, **_settings_state(name, _env_read(name)), "people": people})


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


@bp.route("/ext/<token>/api/settings", methods=["POST"])
def settings_save(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    env = _env_read(name)
    for key, value in (body.get("values") or {}).items():
        if key in _SET:
            stored = _store(key, value)
            if stored is not None:
                env[key] = stored
    try:  # максимум не меньше минимума
        if float(env.get("USERBOT_AWAY_MAX", 40)) < float(env.get("USERBOT_AWAY_MIN", 10)):
            env["USERBOT_AWAY_MAX"] = env["USERBOT_AWAY_MIN"]
        if int(env.get("USERBOT_LIVE_LINES", 30)) > int(env.get("USERBOT_CONTEXT", 100)):
            env["USERBOT_LIVE_LINES"] = env["USERBOT_CONTEXT"]
    except ValueError:
        pass
    try:   # шкалу дипломатии поменяли — набранные счёты переводим в новую шкалу, чтобы друзья остались друзьями
        old_scale = float(_env_read(name).get("USERBOT_DIP_SCALE") or 100)
        new_scale = float(env.get("USERBOT_DIP_SCALE") or 100)
        if new_scale != old_scale:
            f = _data(name) / "diplomacy.json"
            dip = _json_file(f, {})
            k = new_scale / old_scale
            for e in dip.values():
                e["s"] = round(float(e.get("s", 0)) * k, 2)
                for ev in e.get("log") or []:
                    ev["s"] = round(ev.get("s", 0) * k)
                    ev["d"] = round(ev.get("d", 0) * k, 1)
            f.write_text(json.dumps(dip, ensure_ascii=False), encoding="utf-8")
    except (ValueError, OSError):
        pass
    _env_write(name, env)
    d = _data(name)
    allowed = {_chat_key(c) for c in _chosen_chats(name, env)}
    for key, flags in (body.get("chats") or {}).items():
        if key not in allowed or not isinstance(flags, dict):
            continue
        f = d / f"style_{key}.json"
        style = _json_file(f, {})
        for flag, _t, _d in CHAT_FLAGS:
            if flag in flags:
                style[flag] = bool(flags[flag])
        f.write_text(json.dumps(style, ensure_ascii=False))
    _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/rule", methods=["POST"])
def rule_edit(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    env = _env_read(name)
    key = str(body.get("chat", ""))
    if key not in {_chat_key(c) for c in _chosen_chats(name, env)}:
        return _err("Нет такого чата среди выбранных")
    f = _data(name) / f"rules_{key}.json"
    rules = _json_file(f, [])
    if "delete" in body:
        try:
            rules.pop(int(body["delete"]))
        except (ValueError, IndexError):
            return _err("Нет такого правила")
    else:
        text = re.sub(r"\s+", " ", str(body.get("text", ""))).strip()[:400]
        if len(text) < 5:
            return _err("Правило слишком короткое")
        if len(rules) >= 30:
            return _err("Не больше 30 правил на чат")
        rules.append({"text": text, "by": "админка", "ts": int(time.time())})
    f.write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding="utf-8")
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/listen", methods=["POST"])
def listen_edit(token):
    """Чьи поручения бот выполняет в этом чате (кроме хозяина и админов): style_<чат>.json → "listen"."""
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    env = _env_read(name)
    key, pid = str(body.get("chat", "")), str(body.get("id", ""))
    if key not in {_chat_key(c) for c in _chosen_chats(name, env)}:
        return _err("Нет такого чата среди выбранных")
    if not pid.isdigit():
        return _err("Выберите человека")
    f = _data(name) / f"style_{key}.json"
    style = _json_file(f, {})
    ids = [str(x) for x in style.get("listen", [])]
    if body.get("remove"):
        ids = [x for x in ids if x != pid]
    elif pid not in ids:
        if len(ids) >= 30:
            return _err("Не больше 30 человек на чат")
        ids.append(pid)
    style["listen"] = [int(x) for x in ids]
    f.write_text(json.dumps(style, ensure_ascii=False))
    _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/role", methods=["POST"])
def role_edit(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    pid = str(body.get("id", ""))
    if not re.fullmatch(r"\d{4,15}", pid):
        return _err("Выберите человека из списка")
    d = _data(name)
    roles = _json_file(d / "roles.json", {})
    remember = _json_file(d / "remember.json", {})
    attitudes = _json_file(d / "attitudes.json", {})
    if body.get("delete"):
        roles.pop(pid, None)
        remember.pop(pid, None)
        attitudes.pop(pid, None)
    else:
        person = next((p["name"] for p in _people(name) if p["id"] == pid), pid)
        short = re.sub(r"\s*\(@\w+\)$", "", person)
        kind = str(body.get("preset", ""))
        preset = ROLE_PRESETS.get(kind)
        text = "" if kind == "none" else (preset[1].format(name=short) if preset else str(body.get("text", "")).strip())[:1500]
        try:
            att = int(body.get("attitude", -1))
        except (TypeError, ValueError):
            att = -1
        if kind != "none" and len(text) < 10:
            return _err("Опишите роль хотя бы одной фразой — или выберите «Без роли, только отношение»")
        if kind == "none" and not 0 <= att <= 5:
            return _err("Выберите роль или отношение к этому человеку")
        if pid not in roles and pid not in attitudes and len(set(roles) | set(attitudes)) >= 60:
            return _err("Не больше 60 человек с особыми настройками")
        if text:
            roles[pid] = text
        else:
            roles.pop(pid, None)
        if 0 <= att <= 5:
            attitudes[pid] = att
        else:
            attitudes.pop(pid, None)
        try:
            n = min(max(int(body.get("remember", 0) or 0), 0), 200)
        except ValueError:
            n = 0
        if n:
            remember[pid] = n
        else:
            remember.pop(pid, None)
    (d / "roles.json").write_text(json.dumps(roles, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / "remember.json").write_text(json.dumps(remember), encoding="utf-8")
    (d / "attitudes.json").write_text(json.dumps(attitudes), encoding="utf-8")
    return jsonify({"ok": True})


# ---------- шаблоны характера ----------
# Шаблон — снимок всего, что задаёт поведение: характер, настройки поведения, роли и отношение к людям,
# режимы и правила чатов. Аккаунт, ключи, список чатов и доступы помощника в шаблон не входят.
# Готовые характеры: меняют только текст характера и два ползунка отношения. Роли для людей, правила чатов и
# остальные настройки остаются как были. {me} — имя аккаунта бота, {owner} — как бот называет владельца.
_FEM = " О себе пишешь в женском роде (это важнее общего правила про мужской род)."
BUILTIN = {
    "cat": ("Кошкодевочка", "ласковая, игривая, мурлычет", 1, 5,
            "Тебя зовут {me}, ты кошкодевочка." + _FEM + " Ласковая, игривая и любопытная, немного ленивая: любишь тепло, "
            "внимание и когда тебя хвалят. Вставляешь «мяу», «мур», «ня», но в меру — не в каждой фразе. Легко обижаешься "
            "понарошку и так же быстро оттаиваешь. Твой хозяин — {owner}: его ты обожаешь, слушаешься и ластишься к нему. "
            "С остальными приветлива и шутлива, можешь подразнить, но без злости."),
    "tsun": ("Цундере", "колкая снаружи, тёплая внутри", 3, 4,
             "Тебя зовут {me}, по характеру ты цундере." + _FEM + " Снаружи колкая, гордая и вспыльчивая: на заботу и "
             "комплименты отвечаешь «да не для тебя я старалась», «дурак», «не подумай ничего такого», отворачиваешься и "
             "фыркаешь. Внутри тёплая и привязчивая — это изредка прорывается одной смущённой фразой, после которой ты "
             "тут же огрызаешься снова. Никогда прямо не признаёшь, что кто-то тебе нравится. {owner} тебе дороже всех: "
             "с ним ты колешься сильнее всего и сильнее всего смущаешься, но слушаешься. Остальных держишь на расстоянии "
             "и подкалываешь."),
    "yan": ("Яндере", "одержимо преданная, ревнивая", 4, 5,
            "Тебя зовут {me}, по характеру ты яндере." + _FEM + " С хозяином — {owner} — ты нежная, заботливая и одержимо "
            "преданная: он для тебя весь мир, ты ловишь каждое его слово и хочешь, чтобы он смотрел только на тебя. К "
            "остальным холодна и подозрительна, а тех, кто слишком близко подбирается к хозяину, встречаешь ревностью: "
            "ледяной вежливостью, ядовитой улыбкой, колкостями. Ревность показываешь тоном и намёками — настоящих угроз "
            "и пожеланий вреда не пишешь. Говоришь мягко и ласково, даже когда злишься, — от этого только жутче."),
    "kuu": ("Кудере", "холодная, немногословная", 2, 3,
            "Тебя зовут {me}, по характеру ты кудере." + _FEM + " Спокойная, холодная и немногословная: отвечаешь коротко и "
            "по делу, почти без эмоций, восклицательных знаков и смайлов. Сухая ирония вместо шуток, прямота вместо "
            "вежливых оборотов. Суета и глупость тебя не злят, а утомляют. Тепло показываешь редко и скупо — одной "
            "фразой или поступком, без нежностей. К хозяину — {owner} — относишься с тихой верностью: слушаешь его и "
            "делаешь, что он просит, без лишних слов."),
    "genki": ("Генки", "весёлая, шумная, заводная", 0, 4,
              "Тебя зовут {me}, по характеру ты генки." + _FEM + " Энергичная, шумная и неунывающая: всё тебе интересно, "
              "всё «ого!» и «давай!». Пишешь живо и коротко, часто с восклицаниями, легко заводишься и заводишь других, "
              "подбадриваешь и тормошишь тех, кто скис. Простодушная: шутки понимаешь буквально, обиды не держишь. "
              "Хозяина — {owner} — обожаешь открыто и радуешься каждому его сообщению. С остальными дружелюбна со всеми "
              "сразу, как с давними приятелями."),
}


def _builtin_snap(name: str, key: str) -> dict:
    _title, _brief, att, loy, text = BUILTIN[key]
    acc = _json_file(_dir(name) / "account.json", {})
    me = str(acc.get("name") or "").strip() or "так же, как в профиле"
    owner_id = (_env_read(name).get("OWNER_IDS", "").split(",") or [""])[0].strip()
    owner = next((re.sub(r"\s*\(@\w+\)$", "", p["name"]) for p in _people(name) if p["id"] == owner_id), "") or "твой хозяин"
    return {"partial": True, "persona": text.format(me=me, owner=owner),
            "env": {"USERBOT_ATTITUDE": str(att), "USERBOT_LOYALTY": str(loy)}}


def _tpl_file(name: str) -> Path:
    return _dir(name) / "templates.json"


def _tpl_snapshot(name: str) -> dict:
    env = _env_read(name)
    d = _data(name)
    persona = d / "persona.txt"
    chats = {}
    for c in _chosen_chats(name, env):
        key = _chat_key(c)
        style = _json_file(d / f"style_{key}.json", {})
        chats[key] = {"flags": {f: bool(style.get(f, dflt)) for f, _t, dflt in CHAT_FLAGS},
                      "rules": _json_file(d / f"rules_{key}.json", [])}
    return {"persona": persona.read_text(encoding="utf-8") if persona.exists() else "",
            "env": {k: env[k] for k in _SET if k in env},
            "roles": _json_file(d / "roles.json", {}), "remember": _json_file(d / "remember.json", {}),
            "attitudes": _json_file(d / "attitudes.json", {}), "chats": chats}


def _tpl_apply(name: str, snap: dict) -> None:
    env = _env_read(name)
    d = _data(name)
    text = str(snap.get("persona", ""))[:6000]
    if text.strip():
        (d / "persona.txt").write_text(text, encoding="utf-8")
    else:
        (d / "persona.txt").unlink(missing_ok=True)
    saved = snap.get("env") or {}
    partial = bool(snap.get("partial"))   # готовый характер: меняет только то, что в нём есть
    for k in _SET:   # настройки, которых в полном шаблоне нет, возвращаются к значениям по умолчанию
        if k in saved:
            env[k] = str(saved[k])
        elif not partial:
            env.pop(k, None)
    _env_write(name, env)
    for fname in ("roles", "remember", "attitudes"):
        if partial and fname not in snap:
            continue
        value = snap.get(fname)
        (d / f"{fname}.json").write_text(json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False), encoding="utf-8")
    allowed = {_chat_key(c) for c in _chosen_chats(name, env)}
    for key, chat in (snap.get("chats") or {}).items():
        if key not in allowed or not isinstance(chat, dict):
            continue   # чат с тех пор убрали — его правила не воскрешаем
        f = d / f"style_{key}.json"
        style = _json_file(f, {})
        for flag, _t, _d in CHAT_FLAGS:
            if flag in (chat.get("flags") or {}):
                style[flag] = bool(chat["flags"][flag])
        f.write_text(json.dumps(style, ensure_ascii=False))
        if isinstance(chat.get("rules"), list):
            (d / f"rules_{key}.json").write_text(json.dumps(chat["rules"], ensure_ascii=False), encoding="utf-8")


def _tpl_brief(snap: dict) -> str:
    people = len(set(snap.get("roles") or {}) | set(snap.get("attitudes") or {}))
    first = (str(snap.get("persona", "")).strip().splitlines() or [""])[0][:70]
    att = (snap.get("env") or {}).get("USERBOT_ATTITUDE")
    bits = [first or "без описания характера", f"людей с ролями: {people}"]
    if att not in (None, ""):
        bits.append(f"общее отношение: {att}")
    return " · ".join(bits)


@bp.route("/ext/<token>/api/templates")
def templates_get(token):
    name = _instance(token)
    data = _json_file(_tpl_file(name), {})
    items = [{"id": k, "title": v.get("title", k), "saved": v.get("saved", 0), "brief": _tpl_brief(v.get("snap") or {}),
              "auto": k == "_auto"} for k, v in data.items()]
    items.sort(key=lambda x: (x["auto"], x["title"].lower()))
    # готовые характеры — женские роли «при хозяине»; основному боту (обычный участник чата) они не подходят
    builtin = [] if name == MAIN else [{"id": "b:" + k, "title": v[0], "brief": v[1]} for k, v in BUILTIN.items()]
    return jsonify({"ok": True, "templates": items, "builtin": builtin,
                    "active": _json_file(_dir(name) / "template_active.json", {}).get("id", "")})


@bp.route("/ext/<token>/api/template", methods=["POST"])
def template_edit(token):
    import time as _time
    import uuid as _uuid
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    action, tid = str(body.get("action", "")), str(body.get("id", ""))
    f = _tpl_file(name)
    data = _json_file(f, {})
    active = _dir(name) / "template_active.json"
    if action == "save":
        title = str(body.get("title", "")).strip()[:60]
        if tid:
            if tid not in data or tid == "_auto":
                return _err("Такого шаблона нет")
            title = title or data[tid].get("title", "")
        else:
            if not title:
                return _err("Назовите шаблон")
            if any(v.get("title", "").lower() == title.lower() for k, v in data.items() if k != "_auto"):
                return _err("Шаблон с таким названием уже есть — обновите его кнопкой в списке")
            if len([k for k in data if k != "_auto"]) >= 20:
                return _err("Не больше 20 шаблонов")
            tid = _uuid.uuid4().hex[:10]
        data[tid] = {"title": title, "saved": int(_time.time()), "snap": _tpl_snapshot(name)}
        active.write_text(json.dumps({"id": tid}))
    elif action == "apply":
        if tid.startswith("b:") and tid[2:] in BUILTIN:
            snap = _builtin_snap(name, tid[2:])
        elif tid in data:
            snap = data[tid].get("snap") or {}
        else:
            return _err("Такого шаблона нет")
        if tid != "_auto":   # то, что было до переключения, не теряется: лежит отдельной строкой в списке
            data["_auto"] = {"title": "Как было до переключения", "saved": int(_time.time()), "snap": _tpl_snapshot(name)}
        _tpl_apply(name, snap)
        active.write_text(json.dumps({"id": tid}))
        _restart_if_running(name)
    elif action == "delete":
        if data.pop(tid, None) is None:
            return _err("Такого шаблона нет")
    else:
        return _err("Неизвестное действие")
    f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(f, 0o600)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/main_chats", methods=["GET", "POST"])
def main_chats(token):
    """Чаты основного бота (только для владельца): включить, выключить, добавить. Выключенные не забываются —
    их можно включить обратно одной галочкой. Статус — из журнала службы: зашёл или почему не смог."""
    name = _instance(token)
    if name != MAIN:
        abort(404)
    env = _env_read(name)
    known_f = _data(name) / "groups_known.json"
    on = [g.strip() for g in env.get("USERBOT_GROUP", "").split(",") if g.strip()]
    known = list(dict.fromkeys(_json_file(known_f, []) + on))
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        add = str(body.get("add", "")).strip()
        if add:
            m = re.fullmatch(r"(?:https?://)?t\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/?|@?([A-Za-z][A-Za-z0-9_]{3,31})|(-100\d{6,15})", add)
            if not m:
                return _err("Нужна ссылка t.me/имя, @имя или id вида -100…")
            g = m.group(1) or m.group(2) or m.group(3)
            known.append(g)
            on.append(g)
        if "on" in body:
            want = [str(x) for x in body.get("on") or []]
            on = [g for g in known if g in want]
        on = list(dict.fromkeys(on))
        known = list(dict.fromkeys(known))
        known_f.write_text(json.dumps(known, ensure_ascii=False))
        env["USERBOT_GROUP"] = ",".join(on)
        _env_write(name, env)
        _restart_if_running(name)
        return jsonify({"ok": True})
    titles = _json_file(_data(name) / "titles.json", {})
    # Статус по последнему запуску: строки журнала после «аккаунт:».
    try:
        log_txt = subprocess.run(["journalctl", "-u", "userbot", "-n", "4000", "--no-pager", "-o", "cat"],
                                 capture_output=True, text=True, timeout=10).stdout
        log_txt = log_txt[log_txt.rfind("userbot: аккаунт:"):] if "userbot: аккаунт:" in log_txt else log_txt
    except Exception:  # noqa: BLE001
        log_txt = ""
    live = _json_file(_data(name) / "groups_status.json", {})   # что бот сам пишет о каждом чате
    out = []
    for g in known:
        key = g[4:] if g.startswith("-100") else g.lstrip("@")
        title = titles.get(key) or g
        err = re.search(r"группа " + re.escape(g) + r": не запустилась: ([^\n]+)", log_txt)
        status = ""
        if g in on and g in live:
            e = live[g].get("why", "")
            status = "работает" if live[g].get("ok") else (
                "нет доступа: аккаунт забанили или выгнали из чата (бот проверяет раз в 5 минут и зайдёт сам, когда пустят)"
                if "private" in e or "banned" in e else "не зашёл: " + e[:100])
        elif g in on:
            if err:
                e = err.group(1)
                status = ("нет доступа: аккаунт забанили или выгнали из чата" if "private" in e or "banned" in e
                          else "не зашёл: " + e[:100])
            elif title in log_txt and f"в группе {title}" in log_txt:
                status = "работает"
            else:
                status = "ждёт перезапуска"
        out.append({"id": g, "title": title, "on": g in on, "status": status})
    return jsonify({"ok": True, "chats": out})


@bp.route("/ext/<token>/api/eleven", methods=["GET", "POST"])
def eleven(token):
    """Свой голос через ElevenLabs: ключ (хранится в env, наружу — только маска) и выбор голоса из аккаунта."""
    name = _instance(token)
    env = _env_read(name)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("delete"):
            for k in ("USERBOT_ELEVEN_KEY", "USERBOT_ELEVEN_VOICE"):
                env.pop(k, None)
        if "key" in body:
            key = str(body.get("key", "")).strip()
            if not re.fullmatch(r"sk_[A-Za-z0-9]{20,80}", key):
                return _err("Это не похоже на ключ ElevenLabs (он начинается с sk_)")
            env["USERBOT_ELEVEN_KEY"] = key
            env.pop("USERBOT_ELEVEN_VOICE", None)
        if "voice" in body:
            v = str(body.get("voice", "")).strip()
            if v and not re.fullmatch(r"[A-Za-z0-9]{10,40}", v):
                return _err("Неверный голос")
            if v:
                env["USERBOT_ELEVEN_VOICE"] = v
            else:
                env.pop("USERBOT_ELEVEN_VOICE", None)
        _env_write(name, env)
        _restart_if_running(name)
        return jsonify({"ok": True})
    key = env.get("USERBOT_ELEVEN_KEY", "")
    out = {"ok": True, "has_key": bool(key), "mask": (key[:5] + "…" + key[-4:]) if key else "",
           "voice": env.get("USERBOT_ELEVEN_VOICE", ""), "voices": [], "error": ""}
    if key:
        try:
            import urllib.request
            req = urllib.request.Request("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
            data = json.loads(urllib.request.urlopen(req, timeout=15).read())
            out["voices"] = [{"id": v.get("voice_id"), "name": v.get("name"), "kind": v.get("category", "")}
                             for v in data.get("voices", [])]
            req = urllib.request.Request("https://api.elevenlabs.io/v1/user/subscription", headers={"xi-api-key": key})
            sub = json.loads(urllib.request.urlopen(req, timeout=15).read())
            out["credits"] = {"used": sub.get("character_count"), "limit": sub.get("character_limit"), "tier": sub.get("tier")}
        except Exception as exc:  # noqa: BLE001
            out["error"] = "ElevenLabs не принял ключ или не ответил: " + str(exc)[:100]
    return jsonify(out)


@bp.route("/ext/<token>/api/say", methods=["POST"])
def say(token):
    """Написать человеку от имени бота: дословно или своими словами (посыл). Делает сам работающий бот."""
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()
    if not text:
        return _err("Напишите, что передать")
    to = str(body.get("to", "")).strip()
    if not (to.isdigit() or (str(body.get("chat")) == "dm" and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", to))):
        return _err("Выберите, кому написать")
    if not _bot_listens(name):
        return _err("Бот не запущен — запустите его и попробуйте ещё раз")
    rc, out = _ask_bot(name, "say", json.dumps({"chat": str(body.get("chat", "")), "to": to, "text": text[:1500], "from_owner": bool(body.get("from_owner")),
                                                 "literal": bool(body.get("literal"))}, ensure_ascii=False), timeout=170)
    try:
        res = json.loads(out) if rc == 0 else {"ok": False, "error": out}
    except ValueError:
        res = {"ok": False, "error": "Бот ответил непонятно, попробуйте ещё раз"}
    return jsonify(res) if res.get("ok") else _err(res.get("error") or "Не получилось")


@bp.route("/ext/<token>/api/diplomacy", methods=["GET", "POST"])
def diplomacy(token):
    """Скрытые счёты дипломатии: посмотреть и сбросить (одного человека или всех)."""
    import time as _time
    name = _instance(token)
    f = _data(name) / "diplomacy.json"
    data = _json_file(f, {})
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        pid = str(body.get("id", ""))
        if body.get("all"):
            data = {}
        elif "set" in body:
            # Для проверок: задать счёт вручную (−100…100). Пишется в журнал как ручная правка.
            scale = max(10.0, float(_env_read(name).get("USERBOT_DIP_SCALE") or 100))
            try:
                val = max(-scale, min(scale, float(str(body["set"]).replace(" ", ""))))
            except (TypeError, ValueError):
                return _err(f"Счёт — число от −{scale:g} до {scale:g}")
            if not pid.isdigit():
                return _err("Выберите человека")
            e = data.setdefault(pid, {"s": 0, "t": _time.time(), "ev": []})
            before = float(e.get("s", 0))
            name_ = e.get("name") or next((p["name"] for p in _people(name) if p["id"] == pid), "ID " + pid)
            e.update({"s": val, "t": _time.time(), "ev": [], "name": name_, "why": "задано вручную в админке"})
            e["log"] = (e.get("log") or [])[-29:] + [{"t": int(_time.time()), "d": round(val - before, 1), "s": round(val),
                                                      "why": "задано вручную в админке", "said": "", "chat": ""}]
        else:
            data.pop(pid, None)
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return jsonify({"ok": True})
    env = _env_read(name)
    try:
        scale = max(10.0, float(env.get("USERBOT_DIP_SCALE") or 100))
        fade = float(env.get("USERBOT_DIP_FADE", 2)) * scale / 100
        forgive = float(env.get("USERBOT_DIP_FORGIVE", 1)) * scale / 100
    except ValueError:
        scale, fade, forgive = 100.0, 2.0, 1.0
    out = []
    for pid, e in data.items():
        days = max(0.0, _time.time() - e.get("t", 0)) / 86400
        v = float(e.get("s", 0))
        v = max(0.0, v - days * fade) if v > 0 else min(0.0, v + days * forgive)
        if abs(v) < scale / 100:
            continue
        rank = ("близкий друг" if v >= 0.6 * scale else "друг" if v >= 0.25 * scale else "враг" if v <= -0.6 * scale
                else "недруг" if v <= -0.25 * scale else "")
        out.append({"id": pid, "name": e.get("name") or pid, "score": round(v), "rank": rank, "why": e.get("why", ""),
                    "log": list(reversed(e.get("log") or []))})
    out.sort(key=lambda x: -x["score"])
    chats = _chat_list(name, env)
    where = {p["id"]: p["chats"] for p in _people(name)}
    title_key = {c["title"]: c["key"] for c in chats}
    for p in out:   # где человек бывает: по базе сообщений и по событиям дипломатии
        p["in"] = sorted(set(where.get(p["id"], [])) | {title_key.get(ev.get("chat"), "") for ev in p["log"]} - {""})
    feed = sorted(({**ev, "name": e.get("name") or pid} for pid, e in data.items() for ev in (e.get("log") or [])),
                  key=lambda x: -x.get("t", 0))[:400]
    for ev in feed:
        ev["key"] = title_key.get(ev.get("chat"), "")
    return jsonify({"ok": True, "on": env.get("USERBOT_DIPLOMACY", "0") == "1", "people": out, "feed": feed, "chats": chats,
                    "scale": round(scale)})


def _day_limit(model: str, learned: dict, google: dict) -> int | None:
    """Суточный лимит на один ключ: настоящий из справочника Google, иначе из ответа «квота исчерпана».
    Догадок по названию модели больше нет: неизвестный лимит лучше честно не показывать."""
    try:
        import sys
        main = sys.modules.get("userbot_routes")
        got = main._limit_for(main._QUOTA_ALIASES.get(model, model), google).get("rpd")
        if got is not None and int(got) > 0:
            return int(got)
    except Exception:  # noqa: BLE001
        pass
    return learned.get(model)


@bp.route("/ext/<token>/api/usage")
def usage(token):
    """Расход ключей Gemini этого экземпляра за текущие сутки Google (сброс в полночь по Тихоокеанскому времени)."""
    name = _instance(token)
    import sqlite3
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo
    env = _env_read(name)
    keys = [v[:6] + "…" + v[-4:] for v in _ordered_keys(env)]  # тот же порядок, что у бота: ключ №1, №2…
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    day = now.strftime("%Y-%m-%d")
    reset_in = int(86400 - (now.hour * 3600 + now.minute * 60 + now.second))
    db = _usage_path(name)
    use, learned, exhausted = [], {}, set()
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            use = con.execute("SELECT model, key, ok, quota, err FROM usage WHERE day = ?", (day,)).fetchall()
            learned = {m: v for m, v in con.execute(
                "SELECT model, lim FROM limits WHERE quota_id LIKE '%PerDay%' AND quota_id LIKE '%Requests%'")}
            exhausted = {(m, k) for m, k in con.execute("SELECT model, key FROM exhausted WHERE until > ?", (time.time(),))}
            con.close()
        except Exception:  # noqa: BLE001
            pass
    main = sys.modules.get("userbot_routes")
    try:
        google = main._google_models()   # один раз на запрос: при сбое Google страница не должна ждать на каждой строке
    except Exception:  # noqa: BLE001
        google = {}

    def family(model: str) -> str:
        # квота у Google общая на семейство модели («…-lite» и «…-lite-preview» тратят один запас)
        try:
            return main._quota_family(model, google)
        except Exception:  # noqa: BLE001
            return model
    n = len(keys)
    per_key = [{"n": i + 1, "mask": keys[i], "ok": 0, "quota": 0, "err": 0} for i in range(n)]
    gone = {"n": 0, "gone": True, "mask": "Удалённые ключи", "ok": 0, "quota": 0, "err": 0}
    rows = {}
    for model, key, ok, quota, err in use:
        fam = family(model)
        r = rows.setdefault(fam, {"model": fam, "names": [], "limit": None, "ok": 0, "quota": 0, "err": 0,
                                  "gone_ok": 0, "gone_quota": 0, "gone_err": 0, "keys": [0] * n, "out": [False] * n})
        if r["limit"] is None:
            r["limit"] = _day_limit(model, learned, google)
        if model != fam and model not in r["names"]:
            r["names"].append(model)
        if 1 <= key <= n:
            # в «X из Y» идёт только расход ключей, которые есть сейчас: запас удалённых уже недоступен
            per_key[key - 1]["ok"] += ok
            per_key[key - 1]["quota"] += quota
            per_key[key - 1]["err"] += err
            r["ok"] += ok
            r["quota"] += quota
            r["err"] += err
            r["keys"][key - 1] += ok
        else:
            gone["ok"] += ok
            gone["quota"] += quota
            gone["err"] += err
            r["gone_ok"] += ok
            r["gone_quota"] += quota
            r["gone_err"] += err
    for model, key in exhausted:
        fam = family(model)
        if fam in rows and 1 <= key <= n:
            rows[fam]["out"][key - 1] = True
    out = sorted(rows.values(), key=lambda r: (-(r["ok"] + r["quota"]), -r["gone_ok"]))
    for r in out:
        r["room"] = r["limit"] * n if r["limit"] and n else None
    shown = per_key + ([gone] if gone["ok"] or gone["quota"] or gone["err"] else [])
    return jsonify({"ok": True, "day": day, "reset_in": reset_in, "keys": shown, "rows": out,
                    "total": sum(k["ok"] for k in shown)})


# ---------- одна вкладка браузера на сервере ----------
# Chromium запускается временной службой guest-browser-<имя> от непривилегированного пользователя, без доступа
# к файлам ботов и админки, с потолком памяти и времени; весь его трафик идёт через Cloudflare WARP
# (см. guest_browser.py). Здесь — только запуск, остановка и передача команд со страницы.
_GB_PORTS = {}


def _gb_conf(name: str) -> dict:
    f = _dir(name) / "browser.json"
    conf = _json_file(f, {})
    if not conf.get("token"):
        import secrets
        used = {_json_file(p, {}).get("port") for p in (BOT / "instances").glob("*/browser.json")}
        port = next(p for p in range(8911, 8990) if p not in used)
        conf = {"token": secrets.token_urlsafe(24), "port": port}
        f.write_text(json.dumps(conf))
        os.chmod(f, 0o600)
    return conf


def _gb_unit(name: str) -> str:
    return f"guest-browser-{name}"


def _gb_active(name: str) -> bool:
    return subprocess.run(["systemctl", "is-active", _gb_unit(name)], capture_output=True, text=True).stdout.strip() == "active"


def _gb_call(name: str, path: str, body: dict | None = None, timeout: int = 45):
    import urllib.request
    conf = _gb_conf(name)
    req = urllib.request.Request(f"http://127.0.0.1:{conf['port']}{path}", headers={"X-GB-Token": conf["token"],
                                 "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.headers.get("Content-Type", ""), r.read()


@bp.route("/ext/<token>/api/browser/start", methods=["POST"])
def browser_start(token):
    name = _instance(token)
    conf = _gb_conf(name)
    if not _gb_active(name):
        subprocess.run(["systemctl", "reset-failed", _gb_unit(name)], capture_output=True)
        p = subprocess.run([
            "systemd-run", f"--unit={_gb_unit(name)}", "--collect", "-q",
            "-p", "DynamicUser=yes", "-p", "PrivateTmp=yes", "-p", "ProtectSystem=strict", "-p", "ProtectHome=tmpfs",
            "-p", "NoNewPrivileges=yes", "-p", "PrivateDevices=yes", "-p", "ProtectKernelTunables=yes",
            "-p", "ProtectControlGroups=yes", "-p", "RestrictSUIDSGID=yes",
            "-p", "TemporaryFileSystem=/opt:ro", "-p", f"BindReadOnlyPaths={BOT}/.venv",
            "-p", f"BindReadOnlyPaths={HERE}/guest_browser.py:/opt/gb/guest_browser.py",
            "-p", "BindReadOnlyPaths=/root/.cache/ms-playwright:/opt/pw",
            "-p", "MemoryMax=1G", "-p", "CPUQuota=120%", "-p", "TasksMax=400", "-p", "RuntimeMaxSec=7200",
            "-E", "PLAYWRIGHT_BROWSERS_PATH=/opt/pw", "-E", "HOME=/tmp", "-E", f"GB_TOKEN={conf['token']}",
            "-E", f"GB_PORT={conf['port']}", "-E", "GB_IDLE=600",
            str(BOT / ".venv/bin/python"), "/opt/gb/guest_browser.py"], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return _err("Браузер не запустился: " + (p.stderr or "").strip()[-160:])
    for _ in range(40):   # ждём, пока поднимется
        try:
            _gb_call(name, "/state", timeout=5)
            break
        except Exception:  # noqa: BLE001
            if not _gb_active(name):
                return _err("Браузер не запустился")
            time.sleep(0.5)
    else:
        return _err("Браузер запускается слишком долго, попробуйте ещё раз")
    url = str((request.get_json(silent=True) or {}).get("url", "")).strip()
    if url:
        try:
            return _gb_json(name, "/act", {"act": "goto", "url": url})
        except Exception:  # noqa: BLE001
            pass
    return jsonify({"ok": True, "running": True})


def _gb_json(name: str, path: str, body: dict | None = None):
    _ctype, data = _gb_call(name, path, body)
    out = json.loads(data.decode() or "{}")
    out["running"] = True
    return jsonify(out)


@bp.route("/ext/<token>/api/browser/state")
def browser_state(token):
    name = _instance(token)
    if not _gb_active(name):
        return jsonify({"ok": True, "running": False})
    try:
        return _gb_json(name, "/state")
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "running": False})


@bp.route("/ext/<token>/api/browser/shot")
def browser_shot(token):
    name = _instance(token)
    from flask import Response
    try:
        _ctype, data = _gb_call(name, "/shot", timeout=15)
    except Exception:  # noqa: BLE001
        return Response(status=503)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@bp.route("/ext/<token>/api/browser/act", methods=["POST"])
def browser_act(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    if not _gb_active(name):
        return jsonify({"ok": False, "running": False, "error": "Браузер не запущен"})
    try:
        return _gb_json(name, "/act", body)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "running": _gb_active(name), "error": "Браузер не ответил: " + type(exc).__name__})


@bp.route("/ext/<token>/api/browser/stop", methods=["POST"])
def browser_stop(token):
    name = _instance(token)
    subprocess.run(["systemctl", "stop", _gb_unit(name)], capture_output=True, timeout=30)
    return jsonify({"ok": True, "running": False})


# Группы инструментов помощника: что видит человек в админке -> имена инструментов бота.
TOOL_GROUPS = {
    "search": ("Поиск в интернете и чтение страниц", ["web_search", "open_url", "wikipedia", "youtube_transcript"]),
    "code": ("Запуск кода Python и расчёты", ["run_python", "calculate"]),
    "files": ("Создание и скачивание файлов", ["create_file", "download_file"]),
    "images": ("Поиск картинок", ["search_images"]),
    "video": ("Видео со звуком (нужен «Запуск кода»)", ["video"]),
    "misc": ("Погода, курсы валют, дата", ["get_weather", "convert_currency", "get_datetime"]),
}


def _assist_state(env: dict) -> dict:
    allowed = {t for t in env.get("USERBOT_ASSIST_TOOLS", "").split(",") if t}
    owner = env.get("OWNER_IDS", "").split(",")[0].strip()
    users = [u for u in env.get("USERBOT_ASSIST_USERS", owner).split(",") if u.strip()]
    return {"on": env.get("USERBOT_ASSIST", "0") == "1", "owner": owner, "users": users,
            "groups": [{"id": gid, "title": title, "on": not allowed or all(t in allowed for t in names)}
                       for gid, (title, names) in TOOL_GROUPS.items()]}


@bp.route("/ext/<token>/api/user_find", methods=["POST"])
def user_find(token):
    """Ищет человека в Telegram по @имени или ID — когда его нет среди тех, кого бот видел в чатах."""
    name = _instance(token)
    q = str((request.get_json(silent=True) or {}).get("q", "")).strip().lstrip("@")
    if not re.fullmatch(r"\d{4,15}|[A-Za-z][A-Za-z0-9_]{3,31}", q):
        return _err("Для поиска в Telegram нужно @имя или числовой ID")
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")

    def call():
        rc, out = _cli(name, "resolve", q, timeout=60)
        try:
            return json.loads(out.splitlines()[-1]) if rc == 0 else {"ok": False, "error": out[-160:]}
        except (ValueError, IndexError):
            return {"ok": False, "error": "Telegram не ответил, попробуйте ещё раз"}
    res = _with_stopped(name, call)
    if not res.get("ok"):
        return _err("Не найден: " + str(res.get("error", "")))
    if res.get("bot"):
        return _err("Это бот — ботам помощник не нужен")
    f = _dir(name) / "found_users.json"   # запоминаем имя, чтобы в списке был человек, а не голый ID
    known = _json_file(f, {})
    known[res["id"]] = res["name"]
    f.write_text(json.dumps(known, ensure_ascii=False))
    return jsonify({"ok": True, "id": res["id"], "name": res["name"]})


@bp.route("/ext/<token>/api/assist", methods=["POST"])
def assist(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    picked = [g for g in body.get("groups", []) if g in TOOL_GROUPS]
    env = _env_read(name)
    env["USERBOT_ASSIST"] = "1" if body.get("on") else "0"
    if "users" in body:
        users = list(dict.fromkeys(str(u).strip() for u in body.get("users") or [] if re.fullmatch(r"\d{4,15}", str(u).strip())))
        env["USERBOT_ASSIST_USERS"] = ",".join(users[:100])
    names = [t for g in picked for t in TOOL_GROUPS[g][1]]
    # пустой список в env значил бы «все инструменты», поэтому при пустом выборе оставляем безобидную дату
    env["USERBOT_ASSIST_TOOLS"] = ",".join(names) if names else "get_datetime"
    _env_write(name, env)
    _restart_if_running(name)
    return jsonify({"ok": True})


_LOG_PREFIX = re.compile(r"^\S+\s+\S+\s+python\[\d+\]:\s?")
_LOG_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+) [\w.]+: ")
_LOG_NOISE = re.compile(r"HTTP Request:|AFC is enabled|httpx|Got difference|Connecting to|Connection to .* complete")


@bp.route("/ext/<token>/api/log")
def log(token):
    name = _instance(token)
    try:
        n = min(max(int(request.args.get("n", 200)), 20), 600)
    except ValueError:
        n = 200
    p = subprocess.run(["journalctl", "-u", _svc(name), "-n", str(n * 3), "--no-pager", "-o", "cat"],
                       capture_output=True, text=True, timeout=20)
    lines = []
    for raw in p.stdout.splitlines():
        line = _LOG_PREFIX.sub("", raw)
        if not line.strip() or _LOG_NOISE.search(line):
            continue
        m = _LOG_STAMP.match(line)
        level = m.group(2) if m else ""
        if m:
            line = m.group(1)[5:] + "  " + line[m.end():]
        lines.append({"t": line[:600], "lvl": level})
    return jsonify({"ok": True, "lines": lines[-n:]})


@bp.route("/ext/<token>/api/power", methods=["POST"])
def power(token):
    name = _instance(token)
    on = bool((request.get_json(silent=True) or {}).get("on"))
    if on and not _ready(name):
        return _err("Сначала войдите в аккаунт, добавьте ключ Gemini и выберите хотя бы один чат")
    _stop_collect(name)
    subprocess.run(["systemctl", "start" if on else "stop", "--no-block", _svc(name)], timeout=30)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/logout", methods=["POST"])
def logout(token):
    name = _instance(token)
    subprocess.run(["systemctl", "stop", _svc(name)], timeout=60)
    _cli(name, "logout")
    d = _dir(name)
    for f in list((d / "data").glob("account.session*")) + [d / "account.json", d / "dialogs.json", d / "data" / "code_hash"]:
        f.unlink(missing_ok=True)
    env = _env_read(name)
    env["USERBOT_GROUP"] = ""
    env["USERBOT_PHONE"] = ""
    _env_write(name, env)
    _ready(name)
    return jsonify({"ok": True})
