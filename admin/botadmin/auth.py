"""Страница, состояние и вход в Telegram."""
from flask import jsonify
from flask import request
from flask import send_file
import json
import re
import subprocess
import time
from .assist import _assist_state
from .core import BOT, MAIN, PAGE, _data, _dir, _env_read, _env_write, _err, _instance, _json_file, _keys, _last_code, _running, _svc, _tg_error, bp
from .people import _chat_key
from .runtime import _chat_counts, _cli, _collecting, _ready, _refresh_chats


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
        "assist": _assist_state(env, name),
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
        _last_code.pop(name, None)   # код не ушёл — ждать минуту незачем (например, поправили номер)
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
    # Пароль 2FA — через stdin («-» вместо него в аргументах): аргументы процесса видны всем в ps.
    args = ["sign-in", value] + (["-"] if password else [])
    rc, out = _cli(name, *args, stdin=password + "\n" if password else None)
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
