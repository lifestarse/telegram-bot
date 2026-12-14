"""Страница юзербота, статус и вход по QR."""
from flask import current_app
from flask import g
from flask import jsonify
from flask import make_response
from flask import request
from flask import send_file
from pathlib import Path as _Path
import ext_admin as _ext_admin
import json
import os
import secrets as _secrets
import subprocess as _sp
from .host import BASE_DIR, _role_from_cookie, admin_only, bp, fail, ok, valid_tokens


UB_DIR = _Path("/opt/telegram-bot")


UB_DATA = UB_DIR / "userbot_data"


UB_PY = str(UB_DIR / ".venv/bin/python")


UB_UI = os.path.join(BASE_DIR, "userbot_ui.html")


def _ub_env():
    env = dict(os.environ)
    for line in (UB_DIR / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def _ub_running(pattern):
    return _sp.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


@bp.get("/userbot")
def userbot_page():
    return send_file(UB_UI)


_UB_SET_TOKEN = _secrets.token_urlsafe(32)


_UB_SET_API = {"state", "notes", "chat_bot", "settings", "rule", "role", "persona", "templates", "template", "diplomacy", "say", "eleven", "main_chats", "listen",
               "assist", "usage", "log", "user_find", "browser/start", "browser/state", "browser/shot", "browser/act", "browser/stop",
               "wipe", "wipe/state", "wipe/cancel", "joke", "helper", "providers"}
try:
    _ext_admin._INTERNAL[_UB_SET_TOKEN] = _ext_admin.MAIN
    (_ext_admin.BOT / "instances" / _ext_admin.MAIN).mkdir(mode=0o700, exist_ok=True)
except Exception as _exc:  # noqa: BLE001
    print("настройки юзербота не подключены:", _exc)


@bp.get("/userbot/settings")
def userbot_settings_redirect():
    from flask import redirect
    return redirect("/userbot/settings/")


@bp.get("/userbot/settings/")
def userbot_settings_page():
    return send_file(_ext_admin.PAGE, max_age=0)


@bp.route("/userbot/settings/api/<path:rest>", methods=["GET", "POST"])
def userbot_settings_api(rest):
    # путь не начинается с /api/, поэтому общий сторож его не проверяет — проверяем здесь
    tokens = valid_tokens()
    if tokens and getattr(g, "role", None) != "admin" and _role_from_cookie(tokens) != "admin":
        return jsonify({"ok": False, "error": "только для владельца", "auth": True}), 401
    if rest not in _UB_SET_API:
        return jsonify({"ok": False, "error": "нет такого раздела"}), 404
    try:
        endpoint, args = current_app.url_map.bind("").match(f"/ext/{_UB_SET_TOKEN}/api/{rest}", method=request.method)
    except Exception:  # noqa: BLE001
        return jsonify({"ok": False, "error": "нет такого раздела"}), 404
    return current_app.view_functions[endpoint](**args)


# ---------- экземпляры без публичной ссылки: только из админки владельца ----------
# У такого экземпляра нет адреса вида /cat/<токен>/ — войти в его настройки можно лишь отсюда,
# за входом владельца. Внутренний пропуск случайный, наружу не выдаётся и живёт до перезапуска панели.
_PRIVATE: dict[str, str] = {}


def _private_names() -> list[str]:
    """Экземпляры, у которых нет публичной ссылки (и это не основной бот)."""
    try:
        public = set(json.loads(_ext_admin.TOKENS_FILE.read_text()).values())
    except Exception:  # noqa: BLE001
        public = set()
    root = _ext_admin.BOT / "instances"
    return sorted(d.name for d in root.iterdir()
                  if d.is_dir() and d.name != _ext_admin.MAIN and d.name not in public and (d / "env").exists())


def _private_token(name: str) -> str | None:
    if name not in _private_names():
        return None
    if name not in _PRIVATE:
        _PRIVATE[name] = _secrets.token_urlsafe(32)
        _ext_admin._INTERNAL[_PRIVATE[name]] = name
    return _PRIVATE[name]


def _owner_or_401():
    tokens = valid_tokens()
    if tokens and getattr(g, "role", None) != "admin" and _role_from_cookie(tokens) != "admin":
        return jsonify({"ok": False, "error": "только для владельца", "auth": True}), 401
    return None


@bp.get("/userbot/i/<name>")
def userbot_private_redirect(name):
    from flask import redirect
    return redirect(f"/userbot/i/{name}/")


@bp.get("/userbot/i/<name>/")
def userbot_private_page(name):
    if name not in _private_names():
        return jsonify({"ok": False, "error": "нет такого бота"}), 404
    return send_file(_ext_admin.PAGE, max_age=0)


@bp.route("/userbot/i/<name>/api/<path:rest>", methods=["GET", "POST"])
def userbot_private_api(name, rest):
    # путь не начинается с /api/, поэтому общий сторож его не проверяет — проверяем здесь
    if (r := _owner_or_401()) is not None:
        return r
    token = _private_token(name)
    if not token:
        return jsonify({"ok": False, "error": "нет такого бота"}), 404
    try:
        endpoint, args = current_app.url_map.bind("").match(f"/ext/{token}/api/{rest}", method=request.method)
    except Exception:  # noqa: BLE001
        return jsonify({"ok": False, "error": "нет такого раздела"}), 404
    return current_app.view_functions[endpoint](**args)


@bp.get("/api/userbot/status")
def api_userbot_status():
    if (r := admin_only()) is not None:
        return r
    st = UB_DATA / "qr_status"
    logf = UB_DATA / "userbot.log"
    # История чатов теперь в базе юзербота (userbot.db), а не в файлах .jsonl.
    lines, chats = 0, []
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{UB_DATA / 'userbot.db'}?mode=ro", uri=True, timeout=5)
        try:
            for chat, n in con.execute("SELECT chat, COUNT(*) FROM messages GROUP BY chat ORDER BY chat"):
                lines += n
                chats.append(f"{chat}: {n}")
        finally:
            con.close()
    except Exception:  # noqa: BLE001 — базы ещё нет или она занята: покажем пусто
        pass
    tail = ""
    if logf.exists():
        tail = "\n".join(logf.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
    svc = _sp.run(["systemctl", "is-active", "userbot"], capture_output=True, text=True).stdout.strip()
    # Имя и ник аккаунта, какими их сейчас видит сам юзербот (qr_status хранит те, что
    # были в момент входа, и после смены ника показывал бы старые).
    account = {}
    try:
        cur = json.loads((UB_DATA / "me_history.json").read_text(encoding="utf-8")).get("current") or {}
        account = {"name": str(cur.get("name", "")), "username": str(cur.get("username", "")),
                   "id": cur.get("id")}
    except (OSError, ValueError, AttributeError):
        pass
    return jsonify(ok=True, account=account,
                   qr_status=st.read_text().strip() if st.exists() else "",
                   qr_running=_ub_running("userbot_data/qr_login.py"),
                   qr_ready=(UB_DATA / "qr.png").exists(),
                   service=svc, history_messages=lines,
                   history_files=chats, log=tail)


@bp.get("/api/userbot/qr.png")
def api_userbot_qr():
    if (r := admin_only()) is not None:
        return r
    f = UB_DATA / "qr.png"
    if not f.exists():
        return jsonify(ok=False, error="QR нет"), 404
    resp = make_response(send_file(str(f), mimetype="image/png"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/api/userbot/qr_start")
def api_userbot_qr_start():
    if (r := admin_only()) is not None:
        return r
    _sp.run(["pkill", "-f", "userbot_data/qr_login.py"])
    (UB_DATA / "qr.png").unlink(missing_ok=True)
    (UB_DATA / "qr_status").write_text("starting")
    env = _ub_env()
    env["QR_TG"] = "1" if (request.get_json(silent=True) or {}).get("telegram") else "0"
    _sp.Popen([UB_PY, str(UB_DATA / "qr_login.py")], cwd=str(UB_DIR), env=env,
              stdout=open(UB_DATA / "qr_login.out", "w"), stderr=_sp.STDOUT, start_new_session=True)
    return ok()


@bp.post("/api/userbot/password")
def api_userbot_password():
    if (r := admin_only()) is not None:
        return r
    pw = (request.get_json(silent=True) or {}).get("password", "")
    if not pw:
        return fail("пустой пароль")
    p = _sp.run([UB_PY, "userbot.py", "password", pw], cwd=str(UB_DIR), env=_ub_env(),
                capture_output=True, text=True, timeout=60)
    out = (p.stdout + p.stderr).strip().splitlines()
    if p.returncode == 0 and out and out[-1].startswith("ok"):
        (UB_DATA / "qr_status").write_text(out[-1])
        return ok(result=out[-1])
    return jsonify(ok=False, error=(out[-1] if out else "ошибка")[:300])


UB_ENV = UB_DIR / ".env"
