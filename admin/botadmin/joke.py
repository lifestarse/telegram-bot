"""Шуточный журнал: настоящий журнал бота, куда вставлены сообщения выбранных людей так, будто их написал сам бот.

Строки — в том же виде, что пишет бот, когда отвечает в чате: «кому сообщение…», «#… от … — это мне…», иногда ошибка
ключа Gemini, «модель …: '…'» и «злость …». Ничего не отправляется и не меняется: это только показ на странице.
"""
from datetime import datetime, timedelta, timezone
from flask import jsonify
from flask import request
import json
import random
import re
import sqlite3
from .core import MAIN, _data, _dir, _env_read, _err, _instance, _json_file, bp
from .people import _chat_key, _chosen_chats, _people
from .system import _count, _journal

JOKE_FILE = "joke_log.json"
JOKE_MAX = 50          # людей в списке, не больше
JOKE_MSGS = 60         # их сообщений в журнале, не больше (самые свежие)
JOKE_DAYS = 2          # и не старше стольких суток: настоящий журнал короче, поэтому окно своё
_MODELS = ("gemma-4-26b-a4b-it", "gemma-4-31b-it")
_KEY_ERROR = ("ошибка на ключе #1: 503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is currently "
              "experiencing high demand. Spikes in demand")


def _uid(value) -> str | None:
    """id Telegram в одном виде ("0777" → "777"), или None: не число, «--5», «²», больше 64 бит."""
    s = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,19}", s) or not -2 ** 63 <= int(s) < 2 ** 63:
        return None
    return str(int(s))


def _users(name: str) -> list[str]:
    got = _json_file(_data(name) / JOKE_FILE, {})
    users = got.get("users") if isinstance(got, dict) else None
    out: list[str] = []
    for u in users if isinstance(users, list) else []:
        u = _uid(u)
        if u is not None and u not in out:
            out.append(u)
    return out[:JOKE_MAX]


def _save(name: str, users: list[str]) -> None:
    f = _data(name) / JOKE_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"users": users}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)


def _me(name: str) -> str:
    """id аккаунта бота: его сообщения не могут быть тем, на что он «ответил»."""
    acc = {} if name == MAIN else _json_file(_dir(name) / "account.json", {})
    return str(acc.get("id") or _json_file(_data(name) / "titles.json", {}).get("_me") or "")


def _stamp(dt: datetime) -> tuple[str, str]:
    """(ts для сортировки, начало строки как на странице) — время сервера, как у журнала (UTC)."""
    s = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return s, s[5:]


def _fake(msg: dict, trigger: dict | None, title: str) -> list[dict]:
    """Строки журнала, будто это сообщение написал бот в ответ на trigger. Случайности — от id сообщения:
    при обновлении страницы строки те же."""
    rnd = random.Random(f"{msg['chat']}:{msg['id']}")
    try:
        at = datetime.fromisoformat(str(msg["date"]))
    except ValueError:
        return []
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    out = []

    def add(dt, lvl, text):
        ts, head = _stamp(dt)
        out.append({"ts": ts, "lvl": lvl, "t": (head + "  " + text)[:600]})
    start = at - timedelta(seconds=rnd.uniform(1.5, 4.0))
    if trigger:
        me, about = f"{rnd.uniform(0.5, 0.95):.2f}", f"{rnd.uniform(0.05, 0.6):.2f}"   # как у бота: %.2f
        add(start, "INFO", f"кому сообщение #{trigger['id']} — быстрый классификатор: мне {me}, обо мне {about}")
        add(start, "INFO", f"{title}: #{trigger['id']} от {trigger.get('name') or '?'} — это мне, хоть и без пинга "
                           f"(быстрый классификатор: мне {me}, обо мне {about})")
    model = rnd.choice(_MODELS)
    if rnd.random() < 0.45:   # как обычно: Google перегружен, бот пробует снова
        add(start + timedelta(seconds=0.6), "WARNING", f"{model}: {_KEY_ERROR}")
    mood = rnd.randint(1, 9)
    said = str(msg.get("text") or "") + "\n\nMOOD: " + str(mood)
    add(at - timedelta(seconds=0.2), "INFO", f"модель {model}: {said[:200]!r}")   # бот тоже пишет первые 200
    add(at - timedelta(seconds=0.2), "INFO", f"{title}: злость {mood}.0")
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _messages(name: str, users: list[str], since: str, limit: int = JOKE_MSGS) -> list[tuple[dict, dict | None, str]]:
    """Сообщения людей из списка в чатах бота не раньше since: (сообщение, на что «ответил», название чата)."""
    db = _data(name) / "userbot.db"
    if not users or not db.exists():
        return []
    titles = {_chat_key(c): str(c.get("title") or _chat_key(c)) for c in _chosen_chats(name, _env_read(name))}
    me = _me(name)
    # «Ответить» можно только живому человеку: не боту и не тем из списка — их сообщения здесь и есть слова бота.
    skip = set(users) | ({me} if _uid(me) else set())
    skip_ids = [int(x) for x in skip]
    since_iso = since.replace(" ", "T") if since else ""
    out = []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
    try:
        cols = "chat, id, date, sender_id, name, text, reply_to"
        for chat, title in titles.items():
            for uid in users:
                rows = conn.execute(f"SELECT {cols} FROM messages WHERE chat = ? AND sender_id = ? AND text != '' "
                                    "ORDER BY id DESC LIMIT ?", (chat, int(uid), limit)).fetchall()
                for r in rows:
                    msg = dict(zip(cols.split(", "), r))
                    if since_iso and str(msg["date"])[:19] < since_iso:
                        break
                    trig = None
                    if msg["reply_to"]:
                        t = conn.execute(f"SELECT {cols} FROM messages WHERE chat = ? AND id = ?",
                                         (chat, msg["reply_to"])).fetchone()
                        trig = dict(zip(cols.split(", "), t)) if t else None
                    if trig is None or str(trig["sender_id"]) in skip:
                        marks = ", ".join("?" * len(skip_ids))
                        t = conn.execute(f"SELECT {cols} FROM messages WHERE chat = ? AND id < ? AND sender_id NOT IN "
                                         f"({marks}) ORDER BY id DESC LIMIT 1", (chat, msg["id"], *skip_ids)).fetchone()
                        trig = dict(zip(cols.split(", "), t)) if t else None
                    out.append((msg, trig, title))
    finally:
        conn.close()
    return out


def _names(name: str, users: list[str]) -> dict[str, str]:
    """Последнее имя каждого из списка в чатах бота."""
    db = _data(name) / "userbot.db"
    if not users or not db.exists():
        return {}
    out: dict[str, tuple] = {}
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
    try:
        for c in _chosen_chats(name, _env_read(name)):
            for uid in users:
                r = conn.execute("SELECT id, name FROM messages WHERE chat = ? AND sender_id = ? ORDER BY id DESC "
                                 "LIMIT 1", (_chat_key(c), int(uid))).fetchone()
                if r and r[1] and (uid not in out or r[0] > out[uid][0]):
                    out[uid] = r
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return {k: str(v[1]) for k, v in out.items()}


@bp.route("/ext/<token>/api/joke", methods=["GET", "POST"])
def joke(token):
    name = _instance(token)
    users = _users(name)
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _err("Нужен JSON")
        add, gone = str(body.get("add") or "").strip(), str(body.get("remove") or "").strip()
        if add:
            add = _uid(add)
            if add is None:
                return _err("Неверный id")
            if add not in users:
                if len(users) >= JOKE_MAX:
                    return _err(f"В списке уже {JOKE_MAX} человек")
                users.append(add)
        if gone:
            gone = _uid(gone) or gone
            users = [u for u in users if u != gone]
        _save(name, users)
    real = _journal(name, _count(250))
    since = (_now() - timedelta(days=JOKE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    fake = []
    try:
        got = sorted(_messages(name, users, since), key=lambda x: str(x[0]["date"]))[-JOKE_MSGS:]
        for msg, trig, title in got:
            fake += _fake(msg, trig, title)
    except sqlite3.Error:
        pass
    # Настоящие строки сохраняют свой порядок; придуманные встают между ними по времени (и выше них, если старше).
    lines = sorted(real + fake, key=lambda x: x["ts"])
    names = _names(name, users)
    out = {"ok": True, "lines": [{"t": x["t"], "lvl": x["lvl"]} for x in lines],
           "users": [{"id": u, "name": names.get(u, "")} for u in users]}
    if request.args.get("people"):   # для выбора, кого добавить — только при открытии вкладки (это долгий запрос)
        out["people"] = [{"id": p["id"], "name": p["name"]} for p in _people(name) if p["id"] not in users][:400]
    return jsonify(out)
