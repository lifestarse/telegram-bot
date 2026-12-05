"""Чаты бота: список, вступление, личка."""
from flask import abort
from flask import jsonify
from flask import request
import json
import re
import subprocess
from .core import MAIN, _data, _dir, _env_read, _env_write, _err, _instance, _json_file, _restart_if_running, _running, _svc, bp
from .runtime import _bot_listens, _cli, _collect, _ready, _refresh_chats, _stop_collect, _with_stopped


@bp.route("/ext/<token>/api/chats_refresh", methods=["POST"])
def chats_refresh(token):
    name = _instance(token)
    ok = _with_stopped(name, lambda: _refresh_chats(name))
    return jsonify({"ok": True}) if ok else _err("Не удалось получить список чатов — войдите в аккаунт заново")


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
            # Тот же чат в другом написании (hell_ps / Hell_PS / @hell_ps) — не второй чат: иначе бот
            # обслуживал бы его дважды и отвечал бы по два раза.
            same = next((k for k in known if k.lstrip("@").lower() == g.lower()), None)
            g = same or g
            if same is None:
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
