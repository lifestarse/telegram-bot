"""Ключи Gemini экземпляра."""
from flask import jsonify
from flask import request
import re
import subprocess
from .core import _env_read, _env_write, _err, _instance, _keys, _ordered_keys, _restart_if_running, _running, _svc, bp
from .runtime import _ready
from .usage_db import _rekey_usage


@bp.route("/ext/<token>/api/key", methods=["POST"])
def key_add(token):
    name = _instance(token)
    value = str((request.get_json(silent=True) or {}).get("key", "")).strip()
    # Ключи бывают двух видов: старые «AIza…» (39 символов) и новые «AQ.…» с точкой, длиннее.
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{30,300}", value):
        return _err("Это не похоже на ключ Gemini: в нём только латинские буквы, цифры, точка, дефис и подчёркивание. "
                    "Скопируйте ключ целиком на aistudio.google.com/apikey")
    env = _env_read(name)
    if value in env.values():
        return _err("Такой ключ уже добавлен")
    if len(_keys(env)) >= 10:
        return _err("Не больше 10 ключей")
    n = 1
    while f"GEMINI_API_KEY_{n}" in env:
        n += 1
    before = _ordered_keys(env)
    env[f"GEMINI_API_KEY_{n}"] = value
    _env_write(name, env)
    _rekey_usage(name, before, _ordered_keys(env))
    _ready(name)
    _restart_if_running(name)
    return jsonify({"ok": True})


@bp.route("/ext/<token>/api/key_del", methods=["POST"])
def key_del(token):
    name = _instance(token)
    which = str((request.get_json(silent=True) or {}).get("name", ""))
    env = _env_read(name)
    if not which.startswith("GEMINI_API_KEY") or which not in env:
        return _err("Нет такого ключа")
    before = _ordered_keys(env)
    env.pop(which)
    _env_write(name, env)
    _rekey_usage(name, before, _ordered_keys(env))
    if not _ready(name) and _running(name):
        subprocess.Popen(["systemctl", "stop", "--no-block", _svc(name)])
    elif _running(name):
        subprocess.Popen(["systemctl", "restart", "--no-block", _svc(name)])
    return jsonify({"ok": True})
