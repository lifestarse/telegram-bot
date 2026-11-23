"""Маршруты юзербота в веб-админке: страница /userbot, настройки, вход по QR, ключи Gemini, модели,
живой просмотр чатов, поиск и лимиты Google.

Подключается из ecoflow_web.py как blueprint. Проверка доступа и общие ответы остаются в основном приложении
и передаются через init(): ecoflow_web запущен как __main__, импортировать его отсюда нельзя.
Файл лежит в репозитории бота, а в /opt/ecoflow на него стоит ссылка, поэтому BASE_DIR — папка админки.
"""
import json
import os
import sys
import threading
import time

from flask import Blueprint, current_app, g, jsonify, make_response, request, send_file

import ext_admin as _ext_admin

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
bp = Blueprint("userbot_routes", __name__)
_host: dict = {}


def init(**deps) -> None:
    """admin_only, valid_tokens, role_from_cookie, ok, fail — из основного приложения."""
    _host.update(deps)


def admin_only():
    return _host["admin_only"]()


def valid_tokens():
    return _host["valid_tokens"]()


def _role_from_cookie(tokens):
    return _host["role_from_cookie"](tokens)


def ok(**kw):
    return _host["ok"](**kw)


def fail(e):
    return _host["fail"](e)


# ---------- Юзербот (/opt/telegram-bot/userbot.py): вход по QR и статус ----------
import subprocess as _sp
from pathlib import Path as _Path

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


# Настройки основного юзербота — та же страница и те же функции, что в гостевой админке (ext_admin.py),
# но только разделы поведения: характер, шаблоны, настройки, режимы чатов, роли. Доступ — только владельцу.
import secrets as _secrets
_UB_SET_TOKEN = _secrets.token_urlsafe(32)
_UB_SET_API = {"state", "settings", "rule", "role", "persona", "templates", "template", "diplomacy", "say", "eleven", "main_chats", "listen"}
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


# ---------- Ключи Gemini (общие для @gemenidickbot и юзербота, лежат в .env бота) ----------
import re as _re
import urllib.error as _uerr
import urllib.request as _ureq

UB_ENV = UB_DIR / ".env"
_KEY_PREFIX = "GEMINI_API_KEY"
_KEY_RE = _re.compile(r"^[A-Za-z0-9_.\-]{30,200}$")
_env_lock = threading.Lock()


def _gem_keys():
    """[(имя переменной, значение)] в порядке файла."""
    out = []
    for line in UB_ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith(_KEY_PREFIX) and "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                out.append((k.strip(), v.strip()))
    return out


def _env_write(lines):
    tmp = UB_ENV.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, UB_ENV)


def _mask(v):
    return v[:6] + "…" + v[-4:]


def _gem_call(key, path, body=None, timeout=20):
    """(http-код, краткий текст ошибки). Ключ идёт заголовком, не в адресе."""
    req = _ureq.Request("https://generativelanguage.googleapis.com/v1beta/" + path,
                        data=json.dumps(body).encode() if body is not None else None,
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    try:
        with _ureq.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except _uerr.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace"))["error"]["message"]
        except Exception:  # noqa: BLE001
            msg = e.reason
        return e.code, str(msg).split("\n")[0][:160]
    except Exception as e:  # noqa: BLE001
        return 0, str(e)[:160]


def _main_key_order() -> list:
    try:
        return _ext_admin._ordered_keys(_ext_admin._env_read(_ext_admin.MAIN))
    except Exception:  # noqa: BLE001
        return []


def _rekey_main(before: list) -> None:
    """Счётчики расхода идут за самими ключами, а не за их номерами."""
    try:
        if before:
            _ext_admin._rekey_usage(_ext_admin.MAIN, before, _main_key_order())
    except Exception as exc:  # noqa: BLE001
        print("учёт ключей:", exc)


def _restart_bots():
    # Ключи читаются при старте: перезапускаем оба сервиса, не дожидаясь их.
    _sp.Popen(["systemctl", "restart", "--no-block", "telegram-bot", "userbot"])


@bp.get("/api/userbot/keys")
def api_keys_list():
    if (r := admin_only()) is not None:
        return r
    return jsonify(ok=True, keys=[{"name": k, "mask": _mask(v)} for k, v in _gem_keys()])


def _ub_search(*args: str):
    """Запускает помощника поиска из окружения бота (там стоит библиотека словоформ)."""
    import subprocess
    p = subprocess.run(["/opt/telegram-bot/.venv/bin/python", "/opt/telegram-bot/ubsearch.py", *args],
                       capture_output=True, text=True, timeout=60, cwd="/opt/telegram-bot")
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": (p.stderr or "поиск не ответил")[-200:]}


# ---------- автообновление списка моделей Gemini ----------
_MODELS_AUTO = "/opt/telegram-bot/models_auto.json"
_models_lock = threading.Lock()


def _models_update() -> dict:
    """Свежие лимиты у Google + сверка списка моделей (models_update.py). Боты подхватывают результат сами."""
    with _models_lock:
        try:
            _google_limits(force=True)
        except Exception:  # noqa: BLE001 — без свежих лимитов сверка просто ничего не добавит
            pass
        p = _sp.run(["/opt/telegram-bot/.venv/bin/python", "models_update.py", _GOOGLE_LIMITS], cwd="/opt/telegram-bot",
                    capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            return {"ok": False, "error": (p.stderr or p.stdout or "").strip().splitlines()[-1][:200] if (p.stderr or p.stdout) else "не запустилось"}
        try:
            return {"ok": True, **json.loads(p.stdout.strip().splitlines()[-1])}
        except (ValueError, IndexError):
            return {"ok": False, "error": "непонятный ответ проверки"}


def _models_daily():
    time.sleep(180)
    while True:
        try:
            age = time.time() - json.load(open(_MODELS_AUTO, encoding="utf-8")).get("ts", 0)
        except (OSError, ValueError):
            age = 1e9
        if age > 23 * 3600:
            try:
                _models_update()
            except Exception as exc:  # noqa: BLE001
                print("models_update:", exc)
        time.sleep(3600)


threading.Thread(target=_models_daily, daemon=True).start()


@bp.get("/api/userbot/models")
def api_models():
    if (r := admin_only()) is not None:
        return r
    try:
        d = json.load(open(_MODELS_AUTO, encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return jsonify(ok=True, ts=d.get("ts", 0), strong_add=d.get("strong_add", []), weak_add=d.get("weak_add", []),
                   drop=d.get("drop", []), notes=d.get("notes", []), listed=d.get("listed", 0))


@bp.post("/api/userbot/models/check")
def api_models_check():
    if (r := admin_only()) is not None:
        return r
    return jsonify(_models_update())


# ---------- просмотр чатов юзерботов в реальном времени ----------
_UB_HOME = "/opt/telegram-bot"


def _live_bots() -> dict:
    """Все экземпляры юзербота на сервере: основной и те, что заведены через гостевую админку."""
    bots = {"main": {"title": "Основной бот", "data": f"{_UB_HOME}/userbot_data", "service": "userbot"}}
    inst = os.path.join(_UB_HOME, "instances")
    for name in sorted(os.listdir(inst)) if os.path.isdir(inst) else []:
        data = os.path.join(inst, name, "data")
        if not _re.fullmatch(r"[a-z0-9_]{1,32}", name) or not os.path.exists(os.path.join(data, "userbot.db")):
            continue
        try:
            acc = json.load(open(os.path.join(inst, name, "account.json"), encoding="utf-8"))
        except (OSError, ValueError):
            acc = {}
        bots[name] = {"title": acc.get("name") or name, "data": data, "service": f"userbot-{name}"}
    for b in bots.values():
        try:
            b["titles"] = json.load(open(os.path.join(b["data"], "titles.json"), encoding="utf-8"))
        except (OSError, ValueError):
            b["titles"] = {}
    main_me = bots["main"]["titles"].get("_me")
    if main_me:
        try:
            hist = json.load(open(os.path.join(bots["main"]["data"], "me_history.json"), encoding="utf-8"))
            cur = (hist.get("current") or {}) if isinstance(hist, dict) else {}
            bots["main"]["title"] = "Основной бот" + (f" — {cur['name']}" if cur.get("name") else "")
        except Exception:  # noqa: BLE001
            pass
    return bots


def _live_db(bot: dict):
    import sqlite3
    return sqlite3.connect(f"file:{bot['data']}/userbot.db?mode=ro", uri=True, timeout=5)


@bp.get("/api/userbot/guests")
def api_userbot_guests():
    """Ссылки на гостевые админки. Ссылка — это пароль к чужому боту, поэтому отдаётся только владельцу и не лежит в странице."""
    if (r := admin_only()) is not None:
        return r
    try:
        tokens = json.loads(_ext_admin.TOKENS_FILE.read_text())
    except Exception:  # noqa: BLE001
        tokens = {}
    out = []
    for tok, name in tokens.items():
        acc = _ext_admin._json_file(_ext_admin._dir(name) / "account.json", {})
        st = _sp.run(["systemctl", "is-active", f"userbot-{name}"], capture_output=True, text=True).stdout.strip()
        out.append({"name": name, "title": acc.get("name") or name, "running": st == "active",
                    "url": f"https://lifestarse.com/cat/{tok}/"})
    return jsonify(ok=True, guests=out)


@bp.get("/api/userbot/live/bots")
def api_live_bots():
    if (r := admin_only()) is not None:
        return r
    out = []
    for key, b in _live_bots().items():
        st = _sp.run(["systemctl", "is-active", b["service"]], capture_output=True, text=True).stdout.strip()
        out.append({"id": key, "title": b["title"], "running": st == "active"})
    return jsonify(ok=True, bots=out)


@bp.get("/api/userbot/live/chats")
def api_live_chats():
    """Чаты бота: сначала те, где писали недавно. Чужие личные переписки (экземпляры других людей) не показываются."""
    if (r := admin_only()) is not None:
        return r
    bots = _live_bots()
    key = str(request.args.get("bot", "main"))
    if key not in bots:
        return fail("нет такого бота")
    bot = bots[key]
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    now = _dtm.now(_tz.utc)
    hour_ago = (now - _td(hours=1)).isoformat()
    con = _live_db(bot)
    try:
        rows = con.execute("SELECT chat, MAX(id), COUNT(*) FROM messages GROUP BY chat").fetchall()
        out = []
        for chat, last_id, total in rows:
            if chat.startswith("dm_") and key != "main":
                continue
            tail = con.execute("SELECT date, name, text, media FROM messages WHERE chat = ? ORDER BY id DESC LIMIT 400",
                               (chat,)).fetchall()
            if not tail:
                continue
            date, name, text, media = tail[0]
            title = bot["titles"].get(chat)
            if not title and chat.startswith("dm_"):
                # в личке название — имя собеседника, а последним мог писать сам бот
                other = con.execute("SELECT name FROM messages WHERE chat = ? AND sender_id = ? ORDER BY id DESC LIMIT 1",
                                    (chat, chat[3:])).fetchone()
                title = "Личка: " + ((other[0] if other and other[0] else chat[3:]).split(" (@")[0])
            out.append({"chat": chat, "title": title or chat,
                        "last_id": last_id, "total": total, "last_date": date, "hour": sum(1 for t in tail if t[0] >= hour_ago),
                        "last": ((name or "?").split(" (@")[0] + ": " + ((text or "").strip() or media or ""))[:120]})
    finally:
        con.close()
    out.sort(key=lambda c: c["last_date"], reverse=True)
    return jsonify(ok=True, chats=out, me=bot["titles"].get("_me"))


@bp.get("/api/userbot/live/messages")
def api_live_messages():
    """Сообщения чата: без after — последние 80, с after=<id> — только новые (для обновления раз в пару секунд)."""
    if (r := admin_only()) is not None:
        return r
    bots = _live_bots()
    key = str(request.args.get("bot", "main"))
    chat = str(request.args.get("chat", ""))[:80]
    if key not in bots or not chat or (chat.startswith("dm_") and key != "main"):
        return fail("нет такого чата")
    bot = bots[key]
    try:
        after = int(request.args.get("after", 0))
        before = int(request.args.get("before", 0))
    except ValueError:
        after = before = 0
    cols = "SELECT id, date, sender_id, name, text, media, reply_to FROM messages WHERE chat = ? "
    con = _live_db(bot)
    try:
        if after:
            rows = con.execute(cols + "AND id > ? ORDER BY id LIMIT 300", (chat, after)).fetchall()
        elif before:
            rows = con.execute(cols + "AND id < ? ORDER BY id DESC LIMIT 80", (chat, before)).fetchall()[::-1]
        else:
            rows = con.execute(cols + "ORDER BY id DESC LIMIT 80", (chat,)).fetchall()[::-1]
        have = {r[0]: r for r in rows}
        need = sorted({r[6] for r in rows if r[6] and r[6] not in have})[:200]
        quoted = {}
        if need:
            marks = ",".join("?" * len(need))
            for i, n, t, m in con.execute(f"SELECT id, name, text, media FROM messages WHERE chat = ? AND id IN ({marks})",
                                          (chat, *need)):
                quoted[i] = (n, t, m)
    finally:
        con.close()
    me = bot["titles"].get("_me")
    out = []
    for i, date, sid, name, text, media, reply_to in rows:
        q = have.get(reply_to)
        q = (q[3], q[4], q[5]) if q else quoted.get(reply_to)
        out.append({"id": i, "date": date, "name": (name or "?"), "text": text or "", "media": media or "",
                    "mine": bool(me and sid == me),
                    "reply": {"name": (q[0] or "?").split(" (@")[0], "text": ((q[1] or "").strip() or q[2] or "")[:140]} if q else None})
    return jsonify(ok=True, messages=out)


@bp.get("/api/userbot/search")
def api_userbot_search():
    """Поиск по всей истории чатов юзербота: по словам и их формам, по части слова, с опечатками."""
    if (r := admin_only()) is not None:
        return r
    q = str(request.args.get("q", ""))[:200]
    chat = str(request.args.get("chat", ""))[:64]
    author = str(request.args.get("author", ""))[:64]
    if not _re.search(r"[^\W_]{2,}", q):
        return jsonify(ok=True, results=[], more=False, chats=[])
    try:
        return jsonify(_ub_search("search", q, chat, author))
    except Exception as exc:  # noqa: BLE001
        return fail(f"поиск не удался: {str(exc)[:120]}")


@bp.get("/api/userbot/vecstats")
def api_userbot_vecstats():
    """Сколько сообщений уже имеют векторы для поиска по смыслу."""
    if (r := admin_only()) is not None:
        return r
    try:
        return jsonify(_ub_search("vecstats"))
    except Exception as exc:  # noqa: BLE001
        return fail(str(exc)[:120])


@bp.get("/api/userbot/around")
def api_userbot_around():
    """Кусок переписки вокруг найденного сообщения."""
    if (r := admin_only()) is not None:
        return r
    chat = str(request.args.get("chat", ""))[:64]
    try:
        msg_id = int(request.args.get("id", "0"))
    except ValueError:
        return fail("нет номера сообщения")
    if not _re.fullmatch(r"[\w-]{1,64}", chat):
        return fail("нет чата")
    try:
        return jsonify(_ub_search("around", chat, str(msg_id)))
    except Exception as exc:  # noqa: BLE001
        return fail(f"не удалось: {str(exc)[:120]}")


_GOOGLE_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "google_login.json")
_GOOGLE_CODE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "google_code")
_GOOGLE_ADC = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")


@bp.get("/api/userbot/google/status")
def api_google_status():
    if (r := admin_only()) is not None:
        return r
    st = {}
    try:
        with open(_GOOGLE_STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        pass
    if st.get("state") in ("starting", "waiting") and time.time() - st.get("ts", 0) > 960:
        st = {"state": "error", "error": "время на вход вышло, начни заново"}
    return jsonify(ok=True, logged=os.path.exists(_GOOGLE_ADC), state=st.get("state", ""),
                   url=st.get("url", "") if st.get("state") == "waiting" else "", error=st.get("error", ""))


@bp.post("/api/userbot/google/start")
def api_google_start():
    """Начать вход в Google: фоновый помощник запускает gcloud и отдаёт ссылку."""
    if (r := admin_only()) is not None:
        return r
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    # Прошлая незавершённая попытка ещё ждёт код — гасим её, чтобы не висели два входа.
    try:
        with open(_GOOGLE_STATE, encoding="utf-8") as f:
            old = json.load(f).get("pid")
        if old:
            os.killpg(int(old), 15)
    except (OSError, ValueError, ProcessLookupError):
        pass
    try:
        os.remove(_GOOGLE_STATE)
    except OSError:
        pass
    subprocess.Popen([sys.executable, os.path.join(here, "google_login.py")], cwd=here,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return jsonify(ok=True)


@bp.post("/api/userbot/google/code")
def api_google_code():
    if (r := admin_only()) is not None:
        return r
    code = str((request.get_json(silent=True) or {}).get("code", "")).strip()
    if not _re.match(r"^[A-Za-z0-9_/.\-]{10,400}$", code):
        return fail("это не похоже на код подтверждения Google")
    fd = os.open(_GOOGLE_CODE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(code)
    return jsonify(ok=True)


_GOOGLE_LIMITS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "google_limits.json")
_GCLOUD = "/opt/google-cloud-sdk/bin/gcloud"


# Какие метрики Google читаем. Чатовые идут в "models": по ним боты строят каскад и минутный ограничитель.
# Классификатор и векторы — в отдельное поле "other", чтобы их появление не меняло поведение ботов.
_QUOTA_KINDS = {"generate_content_free_tier_requests": "r", "generate_content_free_tier_input_token_count": "t",
                "create_decision_free_tier_requests": "r", "create_decision_free_tier_input_token_count": "t",
                "embed_content_free_tier_requests": "r", "embed_content_free_tier_tokens": "t"}


def _google_limits(force: bool = False) -> dict:
    """Лимиты бесплатного тарифа Gemini по моделям — те же, что на странице Rate Limit в
    AI Studio. Берутся у Google (Service Usage API) под аккаунтом, в который вошли через
    админку; результат хранится час, чтобы не дёргать Google на каждое открытие страницы."""
    import subprocess
    import urllib.parse
    import urllib.request
    if not force:
        try:
            with open(_GOOGLE_LIMITS, encoding="utf-8") as f:
                d = json.load(f)
            if time.time() - d.get("ts", 0) < 3600 and "other" in d:
                return d
        except (OSError, ValueError):
            pass
    if not os.path.exists(_GOOGLE_ADC):
        return {"error": "вход в Google не выполнен"}
    tok = subprocess.run([_GCLOUD, "auth", "application-default", "print-access-token"],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    if not tok:
        return {"error": "Google не выдал токен — войди заново"}

    def get(url):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    try:
        projects = [p["projectId"] for p in get("https://cloudresourcemanager.googleapis.com/v1/projects?pageSize=100")
                    .get("projects", []) if p.get("lifecycleState") == "ACTIVE"]
        # Проект AI Studio называется gen-lang-client-…; если таких нет — пробуем все.
        projects = [p for p in projects if p.startswith("gen-lang-client")] or projects
        models: dict = {}
        other: dict = {}
        used = ""
        for proj in projects:
            metrics, page = [], ""
            base = (f"https://serviceusage.googleapis.com/v1beta1/projects/{proj}/services/"
                    "generativelanguage.googleapis.com/consumerQuotaMetrics?pageSize=100&view=FULL")
            try:
                while True:
                    r = get(base + ("&pageToken=" + urllib.parse.quote(page) if page else ""))
                    metrics += r.get("metrics", [])
                    page = r.get("nextPageToken", "")
                    if not page:
                        break
            except Exception:  # noqa: BLE001 — в этом проекте Gemini API не включён
                continue
            for m in metrics:
                kind = m["metric"].rsplit("/", 1)[-1]
                field = _QUOTA_KINDS.get(kind)
                if not field:
                    continue
                target = models if kind.startswith("generate_content") else other
                for lim in m.get("consumerQuotaLimits", []):
                    per = "pd" if "/d/" in lim.get("unit", "") else "pm"
                    for b in lim.get("quotaBuckets", []):
                        name = (b.get("dimensions") or {}).get("model")
                        if name:
                            target.setdefault(name, {})[field + per] = int(b.get("effectiveLimit", "0"))
            if models:
                used = proj
                break
        if not models:   # сбой у Google не должен затирать последний рабочий справочник
            return {"error": "Google не отдал лимиты"}
        d = {"ts": time.time(), "project": used, "models": models, "other": other}
        tmp = _GOOGLE_LIMITS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _GOOGLE_LIMITS)
        return d
    except Exception as exc:  # noqa: BLE001
        return {"error": f"не удалось прочитать лимиты: {str(exc)[:150]}"}


# Псевдонимы моделей: своего запаса у них нет, запросы списываются с модели, на которую они указывают.
# По расходу за 17.11: «3.5-flash-lite» + «flash-lite-latest» вместе упираются в 500 на каждом ключе.
_QUOTA_ALIASES = {"gemini-flash-lite-latest": "gemini-3.5-flash-lite"}


def _google_models() -> dict:
    """Все известные лимиты для показа. Если Google сейчас недоступен — последние полученные."""
    d = _google_limits()
    if d.get("error"):
        try:
            with open(_GOOGLE_LIMITS, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return {}
    return {**(d.get("models") or {}), **(d.get("other") or {})}


def _quota_family(model: str, models: dict) -> str:
    """Семейство, на которое Google списывает запросы к модели (имя из списка лимитов)."""
    model = _QUOTA_ALIASES.get(model, model)
    return max((k for k in models if model == k or model.startswith(k + "-")), key=len, default="") or model


def _limit_for(model: str, models: dict) -> dict:
    """Квота Google записана на семейство («gemini-3.1-flash-lite»), а в запросах — точное
    имя («gemini-3.1-flash-lite-preview»): берём самое длинное имя квоты, с которого начинается модель."""
    best = max((k for k in models if model == k or model.startswith(k + "-")), key=len, default="")
    return models.get(best, {})


@bp.get("/api/userbot/google/limits")
def api_google_limits():
    if (r := admin_only()) is not None:
        return r
    d = _google_limits(force=request.args.get("refresh") == "1")
    if d.get("error"):
        return jsonify(ok=False, error=d["error"])
    rows = [{"model": k, "rpm": v.get("rpm"), "rpd": v.get("rpd"), "tpm": v.get("tpm")}
            for k, v in {**d["models"], **(d.get("other") or {})}.items()
            if (v.get("rpd") or 0) > 0 and _re.match(r"(gemini|gemma|learnlm|antigravity)", k)]
    rows.sort(key=lambda r: (-(r["rpd"] or 0), r["model"]))
    zero = sorted(k for k, v in d["models"].items()
                  if not (v.get("rpd") or 0) and not (v.get("rpm") or 0) and _re.match(r"(gemini|gemma)", k))
    return jsonify(ok=True, project=d.get("project", ""), age=int(time.time() - d["ts"]), rows=rows, zero=zero)


@bp.get("/api/userbot/limits")
def api_limits():
    """Расход квот Gemini за текущие сутки Google (по Тихоокеанскому времени) —
    из usage.db, куда оба бота записывают каждый запрос и лимиты из ошибок 429."""
    if (r := admin_only()) is not None:
        return r
    import sqlite3
    from datetime import datetime
    from zoneinfo import ZoneInfo
    db = "/opt/telegram-bot/usage.db"
    if not os.path.exists(db):
        return jsonify(ok=True, day="", rows=[], reset_in=0)
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    day = now.strftime("%Y-%m-%d")
    reset_in = int(86400 - (now.hour * 3600 + now.minute * 60 + now.second))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        use = con.execute("SELECT model, key, ok, quota, err FROM usage WHERE day = ? AND key > 0", (day,)).fetchall()
        lim = {m: v for m, v in con.execute(
            "SELECT model, lim FROM limits WHERE quota_id LIKE '%PerDay%' AND quota_id LIKE '%Requests%'")}
        exh = {(m, k) for m, k in con.execute("SELECT model, key FROM exhausted WHERE until > ?", (time.time(),))}
    finally:
        con.close()
    glim = _google_models()
    keys = sorted({k for _, k, *_ in use} | {k for _, k in exh}) or [1]
    # Google считает квоту на семейство модели, а не на имя: «…-lite» и «…-lite-preview» тратят один запас.
    # Поэтому строка таблицы — семейство, а в ней сумма по всем его именам.
    fams: dict = {}
    for m in sorted({m for m, *_ in use} | set(lim)):
        fams.setdefault(_quota_family(m, glim), []).append(m)
    rows = []
    for fam, names in fams.items():
        per = []
        for k in keys:
            hits = [u for u in use if u[0] in names and u[1] == k]
            per.append({"key": k, "ok": sum(u[2] for u in hits), "quota": sum(u[3] for u in hits),
                        "err": sum(u[4] for u in hits), "exhausted": any((m, k) in exh for m in names)})
        g = _limit_for(_QUOTA_ALIASES.get(names[0], names[0]), glim).get("rpd")
        learned = next((lim[m] for m in names if m in lim), None)
        used_names = [m for m in names if any(u[0] == m for u in use)]
        rows.append({"model": fam, "names": used_names if (len(used_names) > 1 or (used_names and used_names[0] != fam)) else [],
                     "limit": g if g is not None else learned, "from_google": g is not None,
                     "keys": per, "total": sum(x["ok"] for x in per)})
    rows.sort(key=lambda r: -r["total"])
    return jsonify(ok=True, day=day, rows=rows, keys=keys, reset_in=reset_in)


@bp.post("/api/userbot/keys/test")
def api_keys_test():
    """Пробный запрос к lite-модели каждым ключом (1 запрос из суточной квоты)."""
    if (r := admin_only()) is not None:
        return r
    res = []
    for k, v in _gem_keys():
        code, msg = _gem_call(v, "models/gemini-3.1-flash-lite:generateContent",
                              {"contents": [{"parts": [{"text": "ok"}]}],
                               "generationConfig": {"maxOutputTokens": 1}})
        state = ("работает" if code == 200 else "квота исчерпана" if code == 429
                 else "модель перегружена, ключ живой" if code in (500, 503)
                 else f"ошибка {code}: {msg}")
        res.append({"name": k, "ok": code in (200, 429, 500, 503), "state": state})
    return jsonify(ok=True, results=res)


@bp.post("/api/userbot/keys/add")
def api_keys_add():
    if (r := admin_only()) is not None:
        return r
    key = str((request.get_json(silent=True) or {}).get("key", "")).strip()
    if not _KEY_RE.match(key):
        return fail("это не похоже на ключ Gemini API")
    with _env_lock:
        cur = _gem_keys()
        if any(v == key for _, v in cur):
            return fail("такой ключ уже добавлен")
        code, msg = _gem_call(key, "models?pageSize=1")
        if code != 200:
            return fail(f"Google не принял ключ ({code}): {msg}")
        used = {k for k, _ in cur}
        n = 2
        while f"{_KEY_PREFIX}_{n}" in used:
            n += 1
        name = f"{_KEY_PREFIX}_{n}"
        lines = UB_ENV.read_text(encoding="utf-8").splitlines()
        last = max((i for i, l in enumerate(lines) if l.startswith(_KEY_PREFIX)), default=len(lines) - 1)
        before = _main_key_order()
        lines.insert(last + 1, f"{name}={key}")
        _env_write(lines)
        _rekey_main(before)
    _restart_bots()
    return ok(name=name, mask=_mask(key))


@bp.post("/api/userbot/keys/delete")
def api_keys_delete():
    if (r := admin_only()) is not None:
        return r
    name = str((request.get_json(silent=True) or {}).get("name", ""))
    with _env_lock:
        cur = _gem_keys()
        if name not in {k for k, _ in cur}:
            return fail("нет такого ключа")
        if len(cur) <= 1:
            return fail("последний ключ удалять нельзя — боты не запустятся")
        before = _main_key_order()
        lines = [l for l in UB_ENV.read_text(encoding="utf-8").splitlines()
                 if l.split("=", 1)[0].strip() != name]
        _env_write(lines)
        _rekey_main(before)
    _restart_bots()
    return ok()
