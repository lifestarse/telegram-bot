"""Счета отношений."""
from flask import jsonify
from flask import request
import json
from .core import _data, _env_read, _err, _instance, _json_file, bp
from .people import _chat_list, _people


@bp.route("/ext/<token>/api/diplomacy", methods=["GET", "POST"])
def diplomacy(token):
    """Скрытые счёты дипломатии: посмотреть и сбросить (одного человека или всех)."""
    import time as _time
    name = _instance(token)
    f = _data(name) / "diplomacy.json"
    data = _json_file(f, {})
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        pid = str(body.get("id", ""))
        if body.get("all"):
            data = {}
        elif "set" in body:
            # Для проверок: задать счёт вручную (−100…100). Пишется в журнал как ручная правка.
            scale = max(10.0, float(_env_read(name).get("USERBOT_DIP_SCALE") or 100))
            try:
                val = max(-scale, min(scale, float(str(body["set"]).replace(" ", ""))))
            except (TypeError, ValueError):
                return _err(f"Счёт — число от −{scale:g} до {scale:g}")
            if not pid.isdigit():
                return _err("Выберите человека")
            e = data.setdefault(pid, {"s": 0, "t": _time.time(), "ev": []})
            before = float(e.get("s", 0))
            name_ = e.get("name") or next((p["name"] for p in _people(name) if p["id"] == pid), "ID " + pid)
            e.update({"s": val, "t": _time.time(), "ev": [], "name": name_, "why": "задано вручную в админке"})
            e["log"] = (e.get("log") or [])[-29:] + [{"t": int(_time.time()), "d": round(val - before, 1), "s": round(val),
                                                      "why": "задано вручную в админке", "said": "", "chat": ""}]
        else:
            data.pop(pid, None)
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return jsonify({"ok": True})
    env = _env_read(name)
    try:
        scale = max(10.0, float(env.get("USERBOT_DIP_SCALE") or 100))
        fade = float(env.get("USERBOT_DIP_FADE", 2)) * scale / 100
        forgive = float(env.get("USERBOT_DIP_FORGIVE", 1)) * scale / 100
    except ValueError:
        scale, fade, forgive = 100.0, 2.0, 1.0
    out = []
    for pid, e in data.items():
        days = max(0.0, _time.time() - e.get("t", 0)) / 86400
        v = float(e.get("s", 0))
        v = max(0.0, v - days * fade) if v > 0 else min(0.0, v + days * forgive)
        if abs(v) < scale / 100:
            continue
        rank = ("близкий друг" if v >= 0.6 * scale else "друг" if v >= 0.25 * scale else "враг" if v <= -0.6 * scale
                else "недруг" if v <= -0.25 * scale else "")
        out.append({"id": pid, "name": e.get("name") or pid, "score": round(v), "rank": rank, "why": e.get("why", ""),
                    "log": list(reversed(e.get("log") or []))})
    out.sort(key=lambda x: -x["score"])
    chats = _chat_list(name, env)
    where = {p["id"]: p["chats"] for p in _people(name)}
    title_key = {c["title"]: c["key"] for c in chats}
    for p in out:   # где человек бывает: по базе сообщений и по событиям дипломатии
        p["in"] = sorted(set(where.get(p["id"], [])) | {title_key.get(ev.get("chat"), "") for ev in p["log"]} - {""})
    feed = sorted(({**ev, "name": e.get("name") or pid} for pid, e in data.items() for ev in (e.get("log") or [])),
                  key=lambda x: -x.get("t", 0))[:400]
    for ev in feed:
        ev["key"] = title_key.get(ev.get("chat"), "")
    return jsonify({"ok": True, "on": env.get("USERBOT_DIPLOMACY", "0") == "1", "people": out, "feed": feed, "chats": chats,
                    "scale": round(scale)})
