"""Поиск по истории."""
from flask import jsonify
from flask import request
import json
import re as _re
from .host import admin_only, bp, fail


def _ub_search(*args: str):
    """Запускает помощника поиска из окружения бота (там стоит библиотека словоформ)."""
    import subprocess
    p = subprocess.run(["/opt/telegram-bot/.venv/bin/python", "/opt/telegram-bot/ubsearch.py", *args],
                       capture_output=True, text=True, timeout=60, cwd="/opt/telegram-bot")
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": (p.stderr or "поиск не ответил")[-200:]}


@bp.get("/api/userbot/search")
def api_userbot_search():
    """Поиск по всей истории чатов юзербота: по словам и их формам, по части слова, с опечатками."""
    if (r := admin_only()) is not None:
        return r
    q = str(request.args.get("q", ""))[:200]
    chat = str(request.args.get("chat", ""))[:64]
    author = str(request.args.get("author", ""))[:64]
    if not _re.search(r"[^\W_]{2,}", q):
        return jsonify(ok=True, results=[], more=False, chats=[])
    try:
        return jsonify(_ub_search("search", q, chat, author))
    except Exception as exc:  # noqa: BLE001
        return fail(f"поиск не удался: {str(exc)[:120]}")


@bp.get("/api/userbot/vecstats")
def api_userbot_vecstats():
    """Сколько сообщений уже имеют векторы для поиска по смыслу."""
    if (r := admin_only()) is not None:
        return r
    try:
        return jsonify(_ub_search("vecstats"))
    except Exception as exc:  # noqa: BLE001
        return fail(str(exc)[:120])


@bp.get("/api/userbot/around")
def api_userbot_around():
    """Кусок переписки вокруг найденного сообщения."""
    if (r := admin_only()) is not None:
        return r
    chat = str(request.args.get("chat", ""))[:64]
    try:
        msg_id = int(request.args.get("id", "0"))
    except ValueError:
        return fail("нет номера сообщения")
    if not _re.fullmatch(r"[\w-]{1,64}", chat):
        return fail("нет чата")
    try:
        return jsonify(_ub_search("around", chat, str(msg_id)))
    except Exception as exc:  # noqa: BLE001
        return fail(f"не удалось: {str(exc)[:120]}")
