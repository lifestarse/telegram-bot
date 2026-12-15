"""Живой просмотр чатов."""
from flask import jsonify
from flask import request
import ext_admin as _ext_admin
import json
import os
import re as _re
import subprocess as _sp
from .host import admin_only, bp, fail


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
    from .status import _private_names
    for name in _private_names():   # экземпляры без публичной ссылки — настройки только здесь, в админке
        acc = _ext_admin._json_file(_ext_admin._dir(name) / "account.json", {})
        st = _sp.run(["systemctl", "is-active", f"userbot-{name}"], capture_output=True, text=True).stdout.strip()
        out.append({"name": name, "title": acc.get("name") or name, "running": st == "active",
                    "url": f"/userbot/i/{name}/", "private": True})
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
