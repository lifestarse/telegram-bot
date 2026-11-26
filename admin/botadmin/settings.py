"""Настройки поведения, правила, роли и характер."""
from flask import jsonify
from flask import request
import json
import re
import time
from .core import _data, _dir, _env_read, _env_write, _err, _instance, _json_file, _restart_if_running, bp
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
        "mod_commands": MOD_COMMANDS, "mod_rules_default": MOD_RULES_DEFAULT,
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
        mod_apply(style, flags)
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
