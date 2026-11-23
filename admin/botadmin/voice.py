"""ElevenLabs и отправка голосом."""
from flask import jsonify
from flask import request
import json
import re
from .core import _env_read, _env_write, _err, _instance, _restart_if_running, bp
from .runtime import _ask_bot, _bot_listens


@bp.route("/ext/<token>/api/eleven", methods=["GET", "POST"])
def eleven(token):
    """Свой голос через ElevenLabs: ключ (хранится в env, наружу — только маска) и выбор голоса из аккаунта."""
    name = _instance(token)
    env = _env_read(name)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("delete"):
            for k in ("USERBOT_ELEVEN_KEY", "USERBOT_ELEVEN_VOICE"):
                env.pop(k, None)
        if "key" in body:
            key = str(body.get("key", "")).strip()
            if not re.fullmatch(r"sk_[A-Za-z0-9]{20,80}", key):
                return _err("Это не похоже на ключ ElevenLabs (он начинается с sk_)")
            env["USERBOT_ELEVEN_KEY"] = key
            env.pop("USERBOT_ELEVEN_VOICE", None)
        if "voice" in body:
            v = str(body.get("voice", "")).strip()
            if v and not re.fullmatch(r"[A-Za-z0-9]{10,40}", v):
                return _err("Неверный голос")
            if v:
                env["USERBOT_ELEVEN_VOICE"] = v
            else:
                env.pop("USERBOT_ELEVEN_VOICE", None)
        _env_write(name, env)
        _restart_if_running(name)
        return jsonify({"ok": True})
    key = env.get("USERBOT_ELEVEN_KEY", "")
    out = {"ok": True, "has_key": bool(key), "mask": (key[:5] + "…" + key[-4:]) if key else "",
           "voice": env.get("USERBOT_ELEVEN_VOICE", ""), "voices": [], "error": ""}
    if key:
        try:
            import urllib.request
            req = urllib.request.Request("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
            data = json.loads(urllib.request.urlopen(req, timeout=15).read())
            out["voices"] = [{"id": v.get("voice_id"), "name": v.get("name"), "kind": v.get("category", "")}
                             for v in data.get("voices", [])]
            req = urllib.request.Request("https://api.elevenlabs.io/v1/user/subscription", headers={"xi-api-key": key})
            sub = json.loads(urllib.request.urlopen(req, timeout=15).read())
            out["credits"] = {"used": sub.get("character_count"), "limit": sub.get("character_limit"), "tier": sub.get("tier")}
        except Exception as exc:  # noqa: BLE001
            out["error"] = "ElevenLabs не принял ключ или не ответил: " + str(exc)[:100]
    return jsonify(out)


@bp.route("/ext/<token>/api/say", methods=["POST"])
def say(token):
    """Написать человеку от имени бота: дословно или своими словами (посыл). Делает сам работающий бот."""
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()
    if not text:
        return _err("Напишите, что передать")
    to = str(body.get("to", "")).strip()
    if not (to.isdigit() or (str(body.get("chat")) == "dm" and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", to))):
        return _err("Выберите, кому написать")
    if not _bot_listens(name):
        return _err("Бот не запущен — запустите его и попробуйте ещё раз")
    rc, out = _ask_bot(name, "say", json.dumps({"chat": str(body.get("chat", "")), "to": to, "text": text[:1500], "from_owner": bool(body.get("from_owner")),
                                                 "literal": bool(body.get("literal"))}, ensure_ascii=False), timeout=170)
    try:
        res = json.loads(out) if rc == 0 else {"ok": False, "error": out}
    except ValueError:
        res = {"ok": False, "error": "Бот ответил непонятно, попробуйте ещё раз"}
    return jsonify(res) if res.get("ok") else _err(res.get("error") or "Не получилось")
