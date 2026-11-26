"""Шуточный журнал: настоящий журнал бота, куда вставлены сообщения выбранных людей так, будто их написал сам бот.

Строки — в том же виде, что пишет бот, когда отвечает в чате: «кому сообщение…», «#… от … — это мне…», иногда ошибка
ключа Gemini, «модель …: '…'» и «злость …»; названия моделей — те, что в настоящем журнале этого бота. Видно на вкладке
«Шуточный журнал» и, если включено, в обычном журнале. Ничего не отправляется и не меняется: это только показ.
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
JOKE_DAYS = 2          # и не старше стольких суток
JOKE_BEFORE = 5        # сколько их последних сообщений показать, даже если они старше видимого журнала
JOKE_MODELS = 10       # своих моделей у человека, не больше
_MODEL_NAME = re.compile(r"[\w.\-/:]{1,60}")   # как названия моделей в журнале: без пробелов и кавычек
_MODELS = ("gemini-3.1-flash-lite", "gemma-4-26b-a4b-it")   # (ответила, ошибка ключа) — если в журнале ещё нет своих
_ANSWER = re.compile(r"^\S+ \S+  модель ([\w.\-]+): '")
_KEY_FAIL = re.compile(r"^\S+ \S+  ([\w.\-]+): ошибка на ключе")
_KEY_ERROR = ("ошибка на ключе #1: 503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is currently "
              "experiencing high demand. Spikes in demand")


def _uid(value) -> str | None:
    """id Telegram в одном виде ("0777" → "777"), или None: не число, «--5», «²», больше 64 бит."""
    s = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,19}", s) or not -2 ** 63 <= int(s) < 2 ** 63:
        return None
    return str(int(s))


def _model_list(value) -> list[str] | None:
    """Названия моделей из строки («a, b c») или списка; None — если какое-то название не подходит."""
    parts = re.split(r"[\s,;]+", value) if isinstance(value, str) else value if isinstance(value, list) else None
    if parts is None:
        return None
    out: list[str] = []
    for p in (str(x).strip() for x in parts):
        if not p:
            continue
        if not _MODEL_NAME.fullmatch(p):
            return None
        if p not in out:
            out.append(p)
    return out


def _state(name: str) -> dict:
    """{"users": [id…], "in_log": показывать ли и в обычном журнале (по умолчанию да),
    "models": {id: [названия моделей]} — свои модели у человека; у кого нет — модели этого бота из журнала}."""
    got = _json_file(_data(name) / JOKE_FILE, {})
    got = got if isinstance(got, dict) else {}
    users = got.get("users")
    out: list[str] = []
    for u in users if isinstance(users, list) else []:
        u = _uid(u)
        if u is not None and u not in out:
            out.append(u)
    users = out[:JOKE_MAX]
    models = got.get("models") if isinstance(got.get("models"), dict) else {}
    own = {}
    for k, v in models.items():
        lst = _model_list(v)
        if _uid(k) in users and lst:
            own[_uid(k)] = lst[:JOKE_MODELS]
    return {"users": users, "in_log": got.get("in_log") is not False, "models": own}


def _users(name: str) -> list[str]:
    return _state(name)["users"]


def _save(name: str, users: list[str], in_log: bool = True, models: dict | None = None) -> None:
    f = _data(name) / JOKE_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    own = {u: m for u, m in (models or {}).items() if u in users and m}   # убранный из шутки — и его модели
    tmp.write_text(json.dumps({"users": users, "in_log": bool(in_log), "models": own}, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(f)


def _pick(msg: dict, own: list[str] | None, default: tuple[str, str]) -> tuple[str, str]:
    """(модель ответа, модель с ошибкой ключа) для этого сообщения: из своих моделей человека — случайно, но при
    обновлении та же; ошибка ключа — на другой из его моделей, если их несколько. Без своих — модели бота."""
    if not own:
        return default
    rnd = random.Random(f"{msg['chat']}:{msg['id']}:model")
    ans = rnd.choice(own)
    rest = [m for m in own if m != ans]
    return ans, rnd.choice(rest) if rest else ans


def _models(real: list[dict]) -> tuple[str, str]:
    """(чем бот отвечает, на какой модели ключ падает) — последние из настоящего журнала: подделка не отличается."""
    ans = fail = ""
    for x in reversed(real):
        t = str(x.get("t") or "")
        if not ans and (m := _ANSWER.match(t)):
            ans = m.group(1)
        if not fail and (m := _KEY_FAIL.match(t)):
            fail = m.group(1)
        if ans and fail:
            break
    return ans or _MODELS[0], fail or _MODELS[1]


def _me(name: str) -> str:
    """id аккаунта бота: его сообщения не могут быть тем, на что он «ответил»."""
    acc = {} if name == MAIN else _json_file(_dir(name) / "account.json", {})
    return str(acc.get("id") or _json_file(_data(name) / "titles.json", {}).get("_me") or "")


def _stamp(dt: datetime) -> tuple[str, str]:
    """(ts для сортировки, начало строки как на странице) — время сервера, как у журнала (UTC)."""
    s = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return s, s[5:]


def _fake(msg: dict, trigger: dict | None, title: str, models: tuple[str, str] = _MODELS) -> list[dict]:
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
    model, failed = models
    if rnd.random() < 0.45:   # как обычно: Google перегружен, бот пробует снова
        add(start + timedelta(seconds=0.6), "WARNING", f"{failed}: {_KEY_ERROR}")
    mood = rnd.randint(1, 9)
    said = str(msg.get("text") or "") + "\nMOOD: " + str(mood)   # как у бота: с новой строки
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


def mix(name: str, real: list[dict], users: list[str] | None = None, own: dict | None = None) -> list[dict]:
    """Настоящие строки журнала (с "ts") + придуманные, по времени. Придуманные — за то время, что видно из настоящего
    журнала, и ещё JOKE_BEFORE последних до него (в живом чате журнал покрывает минуты — иначе тот, кто давно молчит,
    в нём не появился бы вовсе). Не старше JOKE_DAYS."""
    if users is None:
        st = _state(name)
        users, own = st["users"], st["models"]
    own = own or {}
    if not users:
        return list(real)
    since = (_now() - timedelta(days=JOKE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    first = next((x["ts"] for x in real if x.get("ts")), "").replace(" ", "T")
    fake: list[dict] = []
    try:
        got = sorted(_messages(name, users, since), key=lambda x: str(x[0]["date"]))[-JOKE_MSGS:]
        if first:
            seen = [g for g in got if str(g[0]["date"])[:19] >= first]
            got = [g for g in got if str(g[0]["date"])[:19] < first][-JOKE_BEFORE:] + seen
        models = _models(real)
        for msg, trig, title in got:
            fake += _fake(msg, trig, title, _pick(msg, own.get(str(msg["sender_id"])), models))
    except (sqlite3.Error, ValueError, OverflowError):
        pass
    # sorted устойчива: настоящие строки сохраняют свой порядок, придуманные встают между ними по времени
    return sorted(list(real) + fake, key=lambda x: x.get("ts") or "")


def mix_log(name: str, real: list[dict]) -> list[dict]:
    """Для обычного журнала: подмешать, если включено. Любая ошибка здесь не должна ломать настоящий журнал."""
    try:
        st = _state(name)
        return mix(name, real, st["users"], st["models"]) if st["in_log"] else real
    except Exception:  # noqa: BLE001
        return real


@bp.route("/ext/<token>/api/joke", methods=["GET", "POST"])
def joke(token):
    name = _instance(token)
    st = _state(name)
    users, in_log, own = st["users"], st["in_log"], st["models"]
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
        if isinstance(body.get("in_log"), bool):
            in_log = body["in_log"]
        if isinstance(body.get("models"), dict):   # {"id": кто, "list": "модель1, модель2"}; пусто — модели бота
            who = _uid(body["models"].get("id"))
            if who is None or who not in users:
                return _err("Этого человека нет в списке")
            lst = _model_list(body["models"].get("list") or "")
            if lst is None:
                return _err("Название модели — латиница, цифры и . - _ / : без пробелов и кавычек")
            if len(lst) > JOKE_MODELS:
                return _err(f"Не больше {JOKE_MODELS} моделей на человека")
            own = {**own, who: lst}
        _save(name, users, in_log, own)
        own = _state(name)["models"]
    lines = mix(name, _journal(name, _count(250)), users, own)
    names = _names(name, users)
    out = {"ok": True, "lines": [{"t": x["t"], "lvl": x["lvl"]} for x in lines], "in_log": in_log,
           "users": [{"id": u, "name": names.get(u, ""), "models": own.get(u, [])} for u in users]}
    if request.args.get("people"):   # для выбора, кого добавить — только при открытии вкладки (это долгий запрос)
        # все, и те, кто уже в списке: страница сама их скрывает и возвращает в выбор, когда их уберут
        out["people"] = [{"id": p["id"], "name": p["name"]} for p in _people(name)][:1500]
    return jsonify(out)
