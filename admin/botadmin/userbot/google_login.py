"""Вход в аккаунт Google."""
from ..core import HERE
from flask import jsonify
from flask import request
import json
import os
import re as _re
import sys
import time
from ..quotas import _GOOGLE_ADC
from .host import admin_only, bp, fail


_GOOGLE_STATE = str(HERE / "google_login.json")


_GOOGLE_CODE = str(HERE / "google_code")


@bp.get("/api/userbot/google/status")
def api_google_status():
    if (r := admin_only()) is not None:
        return r
    st = {}
    try:
        with open(_GOOGLE_STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        pass
    if st.get("state") in ("starting", "waiting") and time.time() - st.get("ts", 0) > 960:
        st = {"state": "error", "error": "время на вход вышло, начни заново"}
    return jsonify(ok=True, logged=os.path.exists(_GOOGLE_ADC), state=st.get("state", ""),
                   url=st.get("url", "") if st.get("state") == "waiting" else "", error=st.get("error", ""))


@bp.post("/api/userbot/google/start")
def api_google_start():
    """Начать вход в Google: фоновый помощник запускает gcloud и отдаёт ссылку."""
    if (r := admin_only()) is not None:
        return r
    import subprocess
    here = str(HERE)
    # Прошлая незавершённая попытка ещё ждёт код — гасим её, чтобы не висели два входа.
    try:
        with open(_GOOGLE_STATE, encoding="utf-8") as f:
            old = json.load(f).get("pid")
        if old:
            os.killpg(int(old), 15)
    except (OSError, ValueError, ProcessLookupError):
        pass
    try:
        os.remove(_GOOGLE_STATE)
    except OSError:
        pass
    subprocess.Popen([sys.executable, os.path.join(here, "google_login.py")], cwd=here,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return jsonify(ok=True)


@bp.post("/api/userbot/google/code")
def api_google_code():
    if (r := admin_only()) is not None:
        return r
    code = str((request.get_json(silent=True) or {}).get("code", "")).strip()
    if not _re.match(r"^[A-Za-z0-9_/.\-]{10,400}$", code):
        return fail("это не похоже на код подтверждения Google")
    fd = os.open(_GOOGLE_CODE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(code)
    return jsonify(ok=True)
