"""Настройки поведения, правила, роли и характер."""
from flask import jsonify
from flask import request
import json
import re
import time
from .core import (_UNREADABLE, _data, _dir, _dip_rescale, _env_read, _env_write, _err, _instance, _json_file, _json_update,
                   _restart_if_running, bp, safefile)
from .people import _chat_key, _chat_list, _chosen_chats, _people
from .settings_schema import (ATTITUDE_NAMES, CHAT_FLAGS, MOD_COMMANDS, MOD_RULES_DEFAULT, ROLE_PRESETS, SETTINGS, _SET,
                              _show, _store, mod_apply, mod_state)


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


def _staff(f) -> list[dict]:
    """Должностные лица чата, которых бот собрал по сообщениям Iris: от старших к младшим."""
    got = _json_file(f, {})
    got = got if isinstance(got, dict) else {}
    rows = [{"id": str(k), **v} for k, v in (got.get("people") or {}).items() if isinstance(v, dict)]
    rows += [{"id": "", **v} for v in (got.get("names") or {}).values() if isinstance(v, dict)]
    return sorted(({"id": r["id"], "name": str(r.get("name") or ""), "rank": int(r.get("rank") or 0),
                    "title": str(r.get("title") or "")} for r in rows), key=lambda r: -r["rank"])


def _chat_bots(name: str, key: str, allowed: list) -> list[dict]:
    """Боты, которые писали в этом чате (по отметке Telegram «бот» или нику на …bot), и разрешено ли им отвечать."""
    import sqlite3
    known = {str(x) for x in _json_file(_data(name) / "bots.json", [])}
    rows = []
    db = _data(name) / "userbot.db"
    if db.exists():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            rows = conn.execute("SELECT sender_id, MAX(name), COUNT(*) FROM messages WHERE chat = ? AND sender_id IS NOT NULL "
                                "GROUP BY sender_id", (key,)).fetchall()
            conn.close()
        except Exception:  # noqa: BLE001
            rows = []
    allowed = {str(x) for x in allowed}
    out = [{"id": str(sid), "name": (nm or "?")[:60], "n": n, "on": str(sid) in allowed}
           for sid, nm, n in rows if str(sid) in known or (nm or "").lower().rstrip(")").endswith("bot")
           or str(sid) in allowed]
    return sorted(out, key=lambda b: -b["n"])


def _settings_state(name: str, env: dict) -> dict:
    d = _data(name)
    chats = []
    for c in _chosen_chats(name, env):
        key = _chat_key(c)
        style = _json_file(d / f"style_{key}.json", {})
        chats.append({"key": key, "title": c["title"],
                      "flags": {f: bool(style.get(f, dflt)) for f, _t, dflt in CHAT_FLAGS},
                      "mod": {**mod_state(style), "staff": _staff(d / f"mod_staff_{key}.json")},
                      "rules": [r.get("text", "") for r in _json_file(d / f"rules_{key}.json", [])],
                      "listen": [str(x) for x in style.get("listen", [])],
                      "bots": _chat_bots(name, key, style.get("bots_ok", []))})
    roles = _json_file(d / "roles.json", {})
    remember = _json_file(d / "remember.json", {})
    attitudes = _json_file(d / "attitudes.json", {})
    ignore = _json_file(d / "ignore.json", {})
    found = _json_file(_dir(name) / "found_users.json", {})
    names = {p["id"]: p["name"] for p in _people(name)}
    return {
        "groups": [{"title": g, "items": [{"key": k, "title": t, "hint": h, "kind": kind, "lo": lo, "hi": hi,
                                           "value": _show(k, env.get(k))} for k, t, h, kind, lo, hi, _d in items]}
                   for g, items in SETTINGS],
        "chat_flags": [{"id": f, "title": t} for f, t, _d in CHAT_FLAGS],
        "mod_commands": MOD_COMMANDS, "mod_rules_default": MOD_RULES_DEFAULT,
        "chats": chats,
        "roles": [{"id": pid, "name": names.get(pid, found.get(pid, "ID " + pid)), "text": roles.get(pid, ""),
                   "remember": int(remember.get(pid, 0) or 0), "attitude": attitudes.get(pid, -1),
                   "ignore": pid in ignore}
                  for pid in list(dict.fromkeys(list(roles) + list(attitudes) + list(ignore)))],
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
    _dip_rescale(name, _env_read(name).get("USERBOT_DIP_SCALE"), env.get("USERBOT_DIP_SCALE"))
    _env_write(name, env)
    d = _data(name)
    allowed = {_chat_key(c) for c in _chosen_chats(name, env)}
    failed = []
    for key, flags in (body.get("chats") or {}).items():
        if key not in allowed or not isinstance(flags, dict):
            continue

        def change(style, flags=flags):
            for flag, _t, _d in CHAT_FLAGS:
                if flag in flags:
                    style[flag] = bool(flags[flag])
            mod_apply(style, flags)
        if not _json_update(d / f"style_{key}.json", change, {}):
            failed.append(key)
    _restart_if_running(name)
    if failed:
        return _err(_UNREADABLE + f" (style_{failed[0]}.json)", 500)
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
    text = re.sub(r"\s+", " ", str(body.get("text", ""))).strip()[:400]
    if "delete" not in body and len(text) < 5:
        return _err("Правило слишком короткое")
    problem = []

    def change(rules):
        if "delete" in body:
            try:
                rules.pop(int(body["delete"]))
            except (ValueError, IndexError):
                problem.append("Нет такого правила")
                return safefile.SKIP
        else:
            if len(rules) >= 30:
                problem.append("Не больше 30 правил на чат")
                return safefile.SKIP
            rules.append({"text": text, "by": "админка", "ts": int(time.time())})
    # Правила дописывает и сам бот (по просьбе в чате) — чтение и запись под общей блокировкой.
    if not _json_update(f, change, [], indent=1):
        return _err(_UNREADABLE, 500)
    if problem:
        return _err(problem[0])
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
    problem = []

    def change(style):
        ids = [str(x) for x in style.get("listen", [])]
        if body.get("remove"):
            ids = [x for x in ids if x != pid]
        elif pid not in ids:
            if len(ids) >= 30:
                problem.append("Не больше 30 человек на чат")
                return safefile.SKIP
            ids.append(pid)
        style["listen"] = [int(x) for x in ids]
    if not _json_update(_data(name) / f"style_{key}.json", change, {}):
        return _err(_UNREADABLE, 500)
    if problem:
        return _err(problem[0])
    _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/notes", methods=["GET", "POST"])
def notes(token):
    """Подсказки боту по чатам: что он просто знает и что ненавязчиво вкинет в разговор (notes_<чат>.json)."""
    from .runtime import _ask_bot, _bot_listens
    name = _instance(token)
    env = _env_read(name)
    chats = {_chat_key(c): c["title"] for c in _chosen_chats(name, env)}
    now = time.time()
    if request.method == "GET":
        out = []
        for key, title in chats.items():
            items = [n for n in _json_file(_data(name) / f"notes_{key}.json", []) if not n.get("until") or n["until"] > now]
            out.append({"key": key, "title": title, "notes": items})
        return jsonify({"ok": True, "chats": out})
    body = request.get_json(silent=True) or {}
    key = str(body.get("chat", ""))
    if key not in chats:
        return _err("Нет такого чата среди выбранных")
    f = _data(name) / f"notes_{key}.json"
    items = [n for n in _json_file(f, []) if not n.get("until") or n["until"] > now]
    act = str(body.get("action", ""))
    if act == "add":
        text = re.sub(r"\s+", " ", str(body.get("text", ""))).strip()[:800]
        if len(text) < 3:
            return _err("Напишите, что боту знать")
        mode = "drop" if body.get("mode") in ("drop", "now") else "know"
        try:
            hours = max(0.0, min(720.0, float(body.get("hours") or 0)))
        except ValueError:
            hours = 0.0
        if len(items) >= 30:
            return _err("Не больше 30 подсказок на чат — удалите старые")
        nid = max([int(n.get("id", 0)) for n in items] + [0]) + 1
        items.append({"id": nid, "text": text, "mode": mode, "ts": int(now), "until": int(now + hours * 3600) if hours else 0})
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        if body.get("mode") == "now":
            if not _bot_listens(name):
                return jsonify({"ok": True, "warn": "Сохранено, но бот не запущен — вкинет, когда запустится и будет к месту"})
            rc, out = _ask_bot(name, "note_now", json.dumps({"chat": key, "id": nid}), timeout=170)
            try:
                res = json.loads(out) if rc == 0 else {"ok": False, "error": out}
            except ValueError:
                res = {"ok": False, "error": "бот ответил непонятно"}
            if not res.get("ok"):
                return jsonify({"ok": True, "warn": "Сохранено, но сейчас вкинуть не вышло: " + str(res.get("error"))[:150]})
            return jsonify({"ok": True, "sent": res.get("sent", "")})
        return jsonify({"ok": True})
    if act == "delete":
        items = [n for n in items if str(n.get("id")) != str(body.get("id"))]
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        return jsonify({"ok": True})
    return _err("Неизвестное действие")


@bp.route("/ext/<token>/api/chat_bot", methods=["POST"])
def chat_bot(token):
    """Каким ботам в этом чате можно отвечать: style_<чат>.json → "bots_ok"."""
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    env = _env_read(name)
    key, bid = str(body.get("chat", "")), str(body.get("id", ""))
    if key not in {_chat_key(c) for c in _chosen_chats(name, env)}:
        return _err("Нет такого чата среди выбранных")
    if not bid.isdigit():
        return _err("Неизвестный бот")

    def change(style):
        ids = [str(x) for x in style.get("bots_ok", [])]
        ids = [x for x in ids if x != bid] + ([bid] if body.get("on") else [])
        style["bots_ok"] = [int(x) for x in ids]
    if not _json_update(_data(name) / f"style_{key}.json", change, {}):
        return _err(_UNREADABLE, 500)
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
    # Три файла правятся вместе: держим замок roles.json на всё чтение-изменение-запись, чтобы два сохранения
    # из админки разом не потеряли одно другое. Битый файл не перезаписываем пустым — иначе пропали бы все роли.
    with safefile.locked(d / "roles.json"):
        try:
            roles = safefile.read_json(d / "roles.json", {})
            remember = safefile.read_json(d / "remember.json", {})
            attitudes = safefile.read_json(d / "attitudes.json", {})
            ignore = safefile.read_json(d / "ignore.json", {})
        except safefile.ReadError as exc:
            print("роли не сохранены:", exc)
            return _err("Файл ролей не прочитался — ничего не сохранено, чтобы не стереть остальное", 500)
        return _role_change(name, pid, body, d, roles, remember, attitudes, ignore)


def _role_change(name, pid, body, d, roles, remember, attitudes, ignore=None):
    ignore = {} if ignore is None else ignore
    if body.get("delete"):
        roles.pop(pid, None)
        remember.pop(pid, None)
        attitudes.pop(pid, None)
        ignore.pop(pid, None)
    else:
        was_ignored = pid in ignore
        if body.get("ignore"):
            # «Как бота»: бот ему не отвечает и его не слушает. Роль и отношение при этом не нужны —
            # сохраняем человека с одной этой отметкой, остальные поля как есть.
            ignore[pid] = next((p["name"] for p in _people(name) if p["id"] == pid), pid)
        else:
            ignore.pop(pid, None)
        try:
            att_given = 0 <= int(body.get("attitude", -1)) <= 5
        except (TypeError, ValueError):
            att_given = False
        if str(body.get("preset", "")) == "none" and not att_given and (body.get("ignore") or was_ignored):
            # меняется только отметка «как бота» — роль и отношение не трогаем и не требуем
            safefile.write_json(d / "ignore.json", ignore, indent=1)
            return jsonify({"ok": True})
    if not body.get("delete"):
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
    safefile.write_json(d / "roles.json", roles, indent=1)
    safefile.write_json(d / "remember.json", remember, ensure_ascii=True)
    safefile.write_json(d / "attitudes.json", attitudes, ensure_ascii=True)
    safefile.write_json(d / "ignore.json", ignore, indent=1)
    return jsonify({"ok": True})
