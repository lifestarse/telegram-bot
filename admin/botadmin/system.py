"""Журнал и питание экземпляра."""
from flask import jsonify
from flask import request
import re
import subprocess
from .core import _err, _instance, _svc, bp
from .runtime import _ready, _stop_collect


_LOG_PREFIX = re.compile(r"^\S+\s+\S+\s+python\[\d+\]:\s?")


_LOG_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+) [\w.]+: ")


_LOG_NOISE = re.compile(r"HTTP Request:|AFC is enabled|httpx|Got difference|Connecting to|Connection to .* complete")


@bp.route("/ext/<token>/api/log")
def log(token):
    name = _instance(token)
    try:
        n = min(max(int(request.args.get("n", 200)), 20), 600)
    except ValueError:
        n = 200
    p = subprocess.run(["journalctl", "-u", _svc(name), "-n", str(n * 3), "--no-pager", "-o", "cat"],
                       capture_output=True, text=True, timeout=20)
    lines = []
    for raw in p.stdout.splitlines():
        line = _LOG_PREFIX.sub("", raw)
        if not line.strip() or _LOG_NOISE.search(line):
            continue
        m = _LOG_STAMP.match(line)
        level = m.group(2) if m else ""
        if m:
            line = m.group(1)[5:] + "  " + line[m.end():]
        lines.append({"t": line[:600], "lvl": level})
    return jsonify({"ok": True, "lines": lines[-n:]})


@bp.route("/ext/<token>/api/power", methods=["POST"])
def power(token):
    name = _instance(token)
    on = bool((request.get_json(silent=True) or {}).get("on"))
    if on and not _ready(name):
        return _err("Сначала войдите в аккаунт, добавьте ключ Gemini и выберите хотя бы один чат")
    _stop_collect(name)
    subprocess.run(["systemctl", "start" if on else "stop", "--no-block", _svc(name)], timeout=30)
    return jsonify({"ok": True})
