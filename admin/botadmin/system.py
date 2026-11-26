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


def _count(default: int = 200) -> int:
    try:
        return min(max(int(request.args.get("n", default)), 20), 600)
    except ValueError:
        return default


def _journal(name: str, n: int) -> list[dict]:
    """Последние строки журнала бота, как на странице: {"t": текст, "lvl": уровень, "ts": "ГГГГ-ММ-ДД ЧЧ:ММ:СС"}.
    У строки без отметки времени (продолжение предыдущей) ts — как у предыдущей."""
    p = subprocess.run(["journalctl", "-u", _svc(name), "-n", str(n * 3), "--no-pager", "-o", "cat"],
                       capture_output=True, text=True, timeout=20)
    lines, ts = [], ""
    for raw in p.stdout.splitlines():
        line = _LOG_PREFIX.sub("", raw)
        if not line.strip() or _LOG_NOISE.search(line):
            continue
        m = _LOG_STAMP.match(line)
        level = m.group(2) if m else ""
        if m:
            ts = m.group(1)
            line = m.group(1)[5:] + "  " + line[m.end():]
        lines.append({"t": line[:600], "lvl": level, "ts": ts})
    return lines[-n:]


@bp.route("/ext/<token>/api/log")
def log(token):
    name = _instance(token)
    from .joke import mix_log   # здесь, а не наверху: joke сам берёт журнал из этого модуля
    lines = mix_log(name, _journal(name, _count()))   # шуточные строки, если так включено на вкладке
    return jsonify({"ok": True, "lines": [{"t": x["t"], "lvl": x["lvl"]} for x in lines]})


@bp.route("/ext/<token>/api/power", methods=["POST"])
def power(token):
    name = _instance(token)
    on = bool((request.get_json(silent=True) or {}).get("on"))
    if on and not _ready(name):
        return _err("Сначала войдите в аккаунт, добавьте ключ Gemini и выберите хотя бы один чат")
    _stop_collect(name)
    subprocess.run(["systemctl", "start" if on else "stop", "--no-block", _svc(name)], timeout=30)
    return jsonify({"ok": True})
