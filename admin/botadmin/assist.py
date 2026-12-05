"""Режим помощника и поиск пользователя."""
from flask import jsonify
from flask import request
import json
import re
from .core import MAIN, _dir, _env_read, _env_write, _err, _instance, _json_file, _owner_id, _restart_if_running, bp
from .runtime import _cli, _with_stopped


# Группы инструментов помощника: что видит человек в админке -> имена инструментов бота.
TOOL_GROUPS = {
    "search": ("Поиск в интернете и чтение страниц", ["web_search", "open_url", "wikipedia", "youtube_transcript"]),
    "code": ("Запуск кода Python и расчёты", ["run_python", "calculate", "run_script"]),
    "files": ("Создание и скачивание файлов", ["create_file", "download_file"]),
    "images": ("Поиск и рисование картинок", ["search_images", "generate_image"]),
    "video": ("Видео со звуком (нужен «Запуск кода»)", ["video"]),
    "misc": ("Погода, курсы валют, дата", ["get_weather", "convert_currency", "get_datetime"]),
}


def _assist_state(env: dict, name: str = "") -> dict:
    allowed = {t for t in env.get("USERBOT_ASSIST_TOOLS", "").split(",") if t}
    owner = _owner_id(name, env)
    users = [u for u in env.get("USERBOT_ASSIST_USERS", owner).split(",") if u.strip()]
    return {"on": env.get("USERBOT_ASSIST", "0") == "1", "owner": owner, "users": users,
            "groups": [{"id": gid, "title": title, "on": not allowed or _group_on(names, allowed)}
                       for gid, (title, names) in TOOL_GROUPS.items()]}


# Инструменты, добавленные в группы позже остальных. В списках, сохранённых до этого, их нет — и группа
# показывалась выключенной, а первое же сохранение вкладки убирало из неё рабочие инструменты.
_ADDED_LATER = {"run_script", "generate_image"}


def _group_on(names: list, allowed: set) -> bool:
    old = [t for t in names if t not in _ADDED_LATER] or names
    return all(t in allowed for t in old)


@bp.route("/ext/<token>/api/user_find", methods=["POST"])
def user_find(token):
    """Ищет человека в Telegram по @имени или ID — когда его нет среди тех, кого бот видел в чатах."""
    name = _instance(token)
    q = str((request.get_json(silent=True) or {}).get("q", "")).strip().lstrip("@")
    if not re.fullmatch(r"\d{4,15}|[A-Za-z][A-Za-z0-9_]{3,31}", q):
        return _err("Для поиска в Telegram нужно @имя или числовой ID")
    if name == MAIN:   # поиск останавливает бота и открывает его сессию, для основного аккаунта этого делать нельзя
        return _err("Для основного бота выберите человека из тех, кого он уже видел в чатах")
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")

    def call():
        rc, out = _cli(name, "resolve", q, timeout=60)
        try:
            return json.loads(out.splitlines()[-1]) if rc == 0 else {"ok": False, "error": out[-160:]}
        except (ValueError, IndexError):
            return {"ok": False, "error": "Telegram не ответил, попробуйте ещё раз"}
    res = _with_stopped(name, call)
    if not res.get("ok"):
        return _err("Не найден: " + str(res.get("error", "")))
    if res.get("bot"):
        return _err("Это бот — ботам помощник не нужен")
    f = _dir(name) / "found_users.json"   # запоминаем имя, чтобы в списке был человек, а не голый ID
    known = _json_file(f, {})
    known[res["id"]] = res["name"]
    f.write_text(json.dumps(known, ensure_ascii=False))
    return jsonify({"ok": True, "id": res["id"], "name": res["name"]})


@bp.route("/ext/<token>/api/assist", methods=["POST"])
def assist(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    picked = [g for g in body.get("groups", []) if g in TOOL_GROUPS]
    env = _env_read(name)
    env["USERBOT_ASSIST"] = "1" if body.get("on") else "0"
    if "users" in body:
        users = list(dict.fromkeys(str(u).strip() for u in body.get("users") or [] if re.fullmatch(r"\d{4,15}", str(u).strip())))
        env["USERBOT_ASSIST_USERS"] = ",".join(users[:100])
    names = [t for g in picked for t in TOOL_GROUPS[g][1]]
    # пустой список в env значил бы «все инструменты», поэтому при пустом выборе оставляем безобидную дату
    env["USERBOT_ASSIST_TOOLS"] = ",".join(names) if names else "get_datetime"
    if name == MAIN:
        # У основного бота помощник работает и через «хозяев» чатов (obey). Заданный список USERBOT_ASSIST_USERS
        # при выключенном помощнике отключил бы и их, а список инструментов урезал бы те, что не входят в группы.
        if not body.get("on"):
            env.pop("USERBOT_ASSIST_USERS", None)
        if set(picked) == set(TOOL_GROUPS):
            env.pop("USERBOT_ASSIST_TOOLS", None)
    _env_write(name, env)
    _restart_if_running(name)
    return jsonify({"ok": True})
