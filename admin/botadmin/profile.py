"""Профиль и фото аккаунта."""
from flask import jsonify
from flask import request
import json
import os
import re
import subprocess
from .core import _data, _dir, _err, _instance, _json_file, bp
from .runtime import _cli, _with_stopped


def _profile_call(name: str, req: dict | None) -> dict:
    d = _dir(name)
    args = ["profile"]
    req_file = d / "data" / "profile_req.json"
    if req is not None:
        req_file.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        os.chmod(req_file, 0o600)
        args.append(str(req_file))
    try:
        rc, out = _cli(name, *args, timeout=120)
    finally:
        req_file.unlink(missing_ok=True)
    try:
        res = json.loads(out.splitlines()[-1]) if rc == 0 else {"ok": False, "errors": [out[-160:]]}
    except (ValueError, IndexError):
        res = {"ok": False, "errors": ["Telegram не ответил, попробуйте ещё раз"]}
    if res.get("id"):
        acc = {"ok": True, "id": res["id"], "name": res.get("name", ""), "username": res.get("username", ""),
               "first_name": res.get("first_name", ""), "last_name": res.get("last_name", ""),
               "about": res.get("about", ""), "has_photo": res.get("has_photo", False)}
        (d / "account.json").write_text(json.dumps(acc, ensure_ascii=False))
    return res


@bp.route("/ext/<token>/api/profile", methods=["GET", "POST"])
def profile(token):
    """Профиль аккаунта бота: имя, фамилия, «о себе», @имя. GET читает с Telegram, POST меняет указанные поля."""
    name = _instance(token)
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")
    req = None
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        req = {}
        if "first_name" in body:
            first = re.sub(r"\s+", " ", str(body["first_name"])).strip()
            if not 1 <= len(first) <= 64:
                return _err("Имя — от 1 до 64 символов")
            req["first_name"] = first
        if "last_name" in body:
            req["last_name"] = re.sub(r"\s+", " ", str(body["last_name"])).strip()[:64]
        if "about" in body:
            about = str(body["about"]).strip()
            if len(about) > 70:
                return _err("«О себе» — не длиннее 70 символов")
            req["about"] = about
        if "username" in body:
            uname = str(body["username"]).strip().lstrip("@")
            if uname and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", uname):
                return _err("@имя: 5–32 символа, латиница, цифры и подчёркивание, начинается с буквы")
            req["username"] = uname
        if not req:
            return _err("Нечего менять")
    cached = _json_file(_dir(name) / "account.json", {})
    if req is None and "about" in cached and request.args.get("refresh") != "1":
        # Читаем из сохранённого: живой запрос к Telegram на несколько секунд останавливает работающего бота.
        return jsonify({"ok": True, "error": "", "cached": True,
                        "profile": {k: cached.get(k, "") for k in ("first_name", "last_name", "username", "about", "has_photo")}})
    res = _with_stopped(name, lambda: _profile_call(name, req))
    if not res.get("id"):
        return _err("; ".join(res.get("errors") or ["не получилось"]))
    return jsonify({"ok": not res.get("errors"), "error": "; ".join(res.get("errors") or []),
                    "profile": {k: res.get(k, "") for k in ("first_name", "last_name", "username", "about", "has_photo")}})


@bp.route("/ext/<token>/api/photo", methods=["POST"])
def photo(token):
    """Новый аватар: тело запроса — сама картинка (JPEG, PNG или WebP, до 8 МБ)."""
    name = _instance(token)
    if not _json_file(_dir(name) / "account.json", {}).get("ok"):
        return _err("Сначала войдите в аккаунт")
    data = request.get_data(cache=False)
    if not 1000 <= len(data) <= 8 * 1024 * 1024:
        return _err("Картинка должна быть до 8 МБ")
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        return _err("Нужна картинка JPEG, PNG или WebP")
    d = _data(name)
    raw, jpg = d / "avatar_upload.bin", d / "avatar_upload.jpg"
    raw.write_bytes(data)
    try:
        # Пересохраняем в JPEG: заодно проверка, что это действительно картинка, и без лишних метаданных.
        p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-vf",
                            "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease", "-frames:v", "1",
                            "-map_metadata", "-1", "-q:v", "3", str(jpg)], capture_output=True, timeout=60)
        if p.returncode != 0 or not jpg.exists():
            return _err("Не удалось прочитать картинку")
        res = _with_stopped(name, lambda: _profile_call(name, {"photo": str(jpg)}))
    finally:
        raw.unlink(missing_ok=True)
        jpg.unlink(missing_ok=True)
    if res.get("errors") or not res.get("id"):
        return _err("; ".join(res.get("errors") or ["не получилось"]))
    return jsonify({"ok": True})
