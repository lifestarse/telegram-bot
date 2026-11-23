"""Гостевой браузер."""
from flask import jsonify
from flask import request
import json
import os
import subprocess
import time
from .core import BOT, HERE, _dir, _err, _instance, _json_file, bp


# ---------- одна вкладка браузера на сервере ----------
# Chromium запускается временной службой guest-browser-<имя> от непривилегированного пользователя, без доступа
# к файлам ботов и админки, с потолком памяти и времени; весь его трафик идёт через Cloudflare WARP
# (см. guest_browser.py). Здесь — только запуск, остановка и передача команд со страницы.
_GB_PORTS = {}


def _gb_conf(name: str) -> dict:
    f = _dir(name) / "browser.json"
    conf = _json_file(f, {})
    if not conf.get("token"):
        import secrets
        used = {_json_file(p, {}).get("port") for p in (BOT / "instances").glob("*/browser.json")}
        port = next(p for p in range(8911, 8990) if p not in used)
        conf = {"token": secrets.token_urlsafe(24), "port": port}
        f.write_text(json.dumps(conf))
        os.chmod(f, 0o600)
    return conf


def _gb_unit(name: str) -> str:
    return f"guest-browser-{name}"


def _gb_active(name: str) -> bool:
    return subprocess.run(["systemctl", "is-active", _gb_unit(name)], capture_output=True, text=True).stdout.strip() == "active"


def _gb_call(name: str, path: str, body: dict | None = None, timeout: int = 45):
    import urllib.request
    conf = _gb_conf(name)
    req = urllib.request.Request(f"http://127.0.0.1:{conf['port']}{path}", headers={"X-GB-Token": conf["token"],
                                 "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.headers.get("Content-Type", ""), r.read()


@bp.route("/ext/<token>/api/browser/start", methods=["POST"])
def browser_start(token):
    name = _instance(token)
    conf = _gb_conf(name)
    if not _gb_active(name):
        subprocess.run(["systemctl", "reset-failed", _gb_unit(name)], capture_output=True)
        p = subprocess.run([
            "systemd-run", f"--unit={_gb_unit(name)}", "--collect", "-q",
            "-p", "DynamicUser=yes", "-p", "PrivateTmp=yes", "-p", "ProtectSystem=strict", "-p", "ProtectHome=tmpfs",
            "-p", "NoNewPrivileges=yes", "-p", "PrivateDevices=yes", "-p", "ProtectKernelTunables=yes",
            "-p", "ProtectControlGroups=yes", "-p", "RestrictSUIDSGID=yes",
            "-p", "TemporaryFileSystem=/opt:ro", "-p", f"BindReadOnlyPaths={BOT}/.venv",
            "-p", f"BindReadOnlyPaths={HERE}/guest_browser.py:/opt/gb/guest_browser.py",
            "-p", "BindReadOnlyPaths=/root/.cache/ms-playwright:/opt/pw",
            "-p", "MemoryMax=1G", "-p", "CPUQuota=120%", "-p", "TasksMax=400", "-p", "RuntimeMaxSec=7200",
            "-E", "PLAYWRIGHT_BROWSERS_PATH=/opt/pw", "-E", "HOME=/tmp", "-E", f"GB_TOKEN={conf['token']}",
            "-E", f"GB_PORT={conf['port']}", "-E", "GB_IDLE=600",
            str(BOT / ".venv/bin/python"), "/opt/gb/guest_browser.py"], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return _err("Браузер не запустился: " + (p.stderr or "").strip()[-160:])
    for _ in range(40):   # ждём, пока поднимется
        try:
            _gb_call(name, "/state", timeout=5)
            break
        except Exception:  # noqa: BLE001
            if not _gb_active(name):
                return _err("Браузер не запустился")
            time.sleep(0.5)
    else:
        return _err("Браузер запускается слишком долго, попробуйте ещё раз")
    url = str((request.get_json(silent=True) or {}).get("url", "")).strip()
    if url:
        try:
            return _gb_json(name, "/act", {"act": "goto", "url": url})
        except Exception:  # noqa: BLE001
            pass
    return jsonify({"ok": True, "running": True})


def _gb_json(name: str, path: str, body: dict | None = None):
    _ctype, data = _gb_call(name, path, body)
    out = json.loads(data.decode() or "{}")
    out["running"] = True
    return jsonify(out)


@bp.route("/ext/<token>/api/browser/state")
def browser_state(token):
    name = _instance(token)
    if not _gb_active(name):
        return jsonify({"ok": True, "running": False})
    try:
        return _gb_json(name, "/state")
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "running": False})


@bp.route("/ext/<token>/api/browser/shot")
def browser_shot(token):
    name = _instance(token)
    from flask import Response
    try:
        _ctype, data = _gb_call(name, "/shot", timeout=15)
    except Exception:  # noqa: BLE001
        return Response(status=503)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@bp.route("/ext/<token>/api/browser/act", methods=["POST"])
def browser_act(token):
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    if not _gb_active(name):
        return jsonify({"ok": False, "running": False, "error": "Браузер не запущен"})
    try:
        return _gb_json(name, "/act", body)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "running": _gb_active(name), "error": "Браузер не ответил: " + type(exc).__name__})


@bp.route("/ext/<token>/api/browser/stop", methods=["POST"])
def browser_stop(token):
    name = _instance(token)
    subprocess.run(["systemctl", "stop", _gb_unit(name)], capture_output=True, timeout=30)
    return jsonify({"ok": True, "running": False})
