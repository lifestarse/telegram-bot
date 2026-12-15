"""Ключи Gemini основного бота."""
from flask import jsonify
from flask import request
import ext_admin as _ext_admin
import json
import re as _re
import subprocess as _sp
import threading
import urllib.error as _uerr
import urllib.request as _ureq
from ..core import safefile
from .host import admin_only, bp, fail, ok
from .status import UB_ENV


_KEY_PREFIX = "GEMINI_API_KEY"


_KEY_RE = _re.compile(r"^[A-Za-z0-9_.\-]{30,200}$")


_env_lock = threading.Lock()


def _gem_keys():
    """[(имя переменной, значение)] в порядке файла."""
    out = []
    for line in UB_ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith(_KEY_PREFIX) and "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                out.append((k.strip(), v.strip()))
    return out


def _env_write(lines):
    # Вызывается под safefile.locked(UB_ENV): тот же .env правит и гостевая админка (core._env_write) — без общей
    # блокировки одно сохранение затирало другое. Запись атомарная, права 0600.
    safefile.write_text(UB_ENV, "\n".join(lines) + "\n", mode=0o600)


def _mask(v):
    return v[:6] + "…" + v[-4:]


def _gem_call(key, path, body=None, timeout=20):
    """(http-код, краткий текст ошибки). Ключ идёт заголовком, не в адресе."""
    req = _ureq.Request("https://generativelanguage.googleapis.com/v1beta/" + path,
                        data=json.dumps(body).encode() if body is not None else None,
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    try:
        with _ureq.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except _uerr.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace"))["error"]["message"]
        except Exception:  # noqa: BLE001
            msg = e.reason
        return e.code, str(msg).split("\n")[0][:160]
    except Exception as e:  # noqa: BLE001
        return 0, str(e)[:160]


def _main_key_order() -> list:
    try:
        return _ext_admin._ordered_keys(_ext_admin._env_read(_ext_admin.MAIN))
    except Exception:  # noqa: BLE001
        return []


def _rekey_main(before: list) -> None:
    """Счётчики расхода идут за самими ключами, а не за их номерами."""
    try:
        if before:
            _ext_admin._rekey_usage(_ext_admin.MAIN, before, _main_key_order())
    except Exception as exc:  # noqa: BLE001
        print("учёт ключей:", exc)


def _restart_bots():
    # Ключи читаются при старте: перезапускаем оба сервиса, не дожидаясь их.
    _sp.Popen(["systemctl", "restart", "--no-block", "telegram-bot", "userbot"])


@bp.get("/api/userbot/keys")
def api_keys_list():
    if (r := admin_only()) is not None:
        return r
    return jsonify(ok=True, keys=[{"name": k, "mask": _mask(v)} for k, v in _gem_keys()])


@bp.post("/api/userbot/keys/test")
def api_keys_test():
    """Пробный запрос к lite-модели каждым ключом (1 запрос из суточной квоты)."""
    if (r := admin_only()) is not None:
        return r
    res = []
    for k, v in _gem_keys():
        code, msg = _gem_call(v, "models/gemini-3.1-flash-lite:generateContent",
                              {"contents": [{"parts": [{"text": "ok"}]}],
                               "generationConfig": {"maxOutputTokens": 1}})
        state = ("работает" if code == 200 else "квота исчерпана" if code == 429
                 else "модель перегружена, ключ живой" if code in (500, 503)
                 else f"ошибка {code}: {msg}")
        res.append({"name": k, "ok": code in (200, 429, 500, 503), "state": state})
    return jsonify(ok=True, results=res)


@bp.post("/api/userbot/keys/add")
def api_keys_add():
    if (r := admin_only()) is not None:
        return r
    key = str((request.get_json(silent=True) or {}).get("key", "")).strip()
    if not _KEY_RE.match(key):
        return fail("это не похоже на ключ Gemini API")
    with _env_lock:
        cur = _gem_keys()
        if any(v == key for _, v in cur):
            return fail("такой ключ уже добавлен")
        code, msg = _gem_call(key, "models?pageSize=1")
        if code != 200:
            return fail(f"Google не принял ключ ({code}): {msg}")
        # Проверка ключа в Google идёт без файловой блокировки (до 20 с), а номер и запись — под ней,
        # по заново прочитанному файлу: его могла поменять гостевая админка, пока ждали ответа.
        with safefile.locked(UB_ENV):
            cur = _gem_keys()
            if any(v == key for _, v in cur):
                return fail("такой ключ уже добавлен")
            used = {k for k, _ in cur}
            n = 2
            while f"{_KEY_PREFIX}_{n}" in used:
                n += 1
            name = f"{_KEY_PREFIX}_{n}"
            lines = UB_ENV.read_text(encoding="utf-8").splitlines()
            last = max((i for i, l in enumerate(lines) if l.startswith(_KEY_PREFIX)), default=len(lines) - 1)
            before = _main_key_order()
            lines.insert(last + 1, f"{name}={key}")
            _env_write(lines)
        _rekey_main(before)
    _restart_bots()
    return ok(name=name, mask=_mask(key))


@bp.post("/api/userbot/keys/delete")
def api_keys_delete():
    if (r := admin_only()) is not None:
        return r
    name = str((request.get_json(silent=True) or {}).get("name", ""))
    with _env_lock:
        with safefile.locked(UB_ENV):
            cur = _gem_keys()
            if name not in {k for k, _ in cur}:
                return fail("нет такого ключа")
            if len(cur) <= 1:
                return fail("последний ключ удалять нельзя — боты не запустятся")
            before = _main_key_order()
            lines = [l for l in UB_ENV.read_text(encoding="utf-8").splitlines()
                     if l.split("=", 1)[0].strip() != name]
            _env_write(lines)
        _rekey_main(before)
    _restart_bots()
    return ok()
