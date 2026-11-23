"""Сверка доступных моделей."""
from flask import jsonify
import json
import subprocess as _sp
import threading
import time
from ..quotas import _GOOGLE_LIMITS, _google_limits
from .host import admin_only, bp


# ---------- автообновление списка моделей Gemini ----------
_MODELS_AUTO = "/opt/telegram-bot/models_auto.json"


_models_lock = threading.Lock()


def _models_update() -> dict:
    """Свежие лимиты у Google + сверка списка моделей (models_update.py). Боты подхватывают результат сами."""
    with _models_lock:
        try:
            _google_limits(force=True)
        except Exception:  # noqa: BLE001 — без свежих лимитов сверка просто ничего не добавит
            pass
        p = _sp.run(["/opt/telegram-bot/.venv/bin/python", "models_update.py", _GOOGLE_LIMITS], cwd="/opt/telegram-bot",
                    capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            return {"ok": False, "error": (p.stderr or p.stdout or "").strip().splitlines()[-1][:200] if (p.stderr or p.stdout) else "не запустилось"}
        try:
            return {"ok": True, **json.loads(p.stdout.strip().splitlines()[-1])}
        except (ValueError, IndexError):
            return {"ok": False, "error": "непонятный ответ проверки"}


def _models_daily():
    time.sleep(180)
    while True:
        try:
            age = time.time() - json.load(open(_MODELS_AUTO, encoding="utf-8")).get("ts", 0)
        except (OSError, ValueError):
            age = 1e9
        if age > 23 * 3600:
            try:
                _models_update()
            except Exception as exc:  # noqa: BLE001
                print("models_update:", exc)
        time.sleep(3600)
threading.Thread(target=_models_daily, daemon=True).start()


@bp.get("/api/userbot/models")
def api_models():
    if (r := admin_only()) is not None:
        return r
    try:
        d = json.load(open(_MODELS_AUTO, encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return jsonify(ok=True, ts=d.get("ts", 0), strong_add=d.get("strong_add", []), weak_add=d.get("weak_add", []),
                   drop=d.get("drop", []), notes=d.get("notes", []), listed=d.get("listed", 0))


@bp.post("/api/userbot/models/check")
def api_models_check():
    if (r := admin_only()) is not None:
        return r
    return jsonify(_models_update())
