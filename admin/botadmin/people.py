"""Выбранные чаты и люди, которых видел бот."""
from .core import MAIN, _data, _dir, _json_file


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
