"""Таблица лимитов основного бота."""
from flask import jsonify
from flask import request
import os
import re as _re
import time
from ..quotas import _QUOTA_ALIASES, _google_limits, _google_models, _limit_for, _quota_family
from .host import admin_only, bp


@bp.get("/api/userbot/google/limits")
def api_google_limits():
    if (r := admin_only()) is not None:
        return r
    d = _google_limits(force=request.args.get("refresh") == "1")
    if d.get("error"):
        return jsonify(ok=False, error=d["error"])
    rows = [{"model": k, "rpm": v.get("rpm"), "rpd": v.get("rpd"), "tpm": v.get("tpm")}
            for k, v in {**d["models"], **(d.get("other") or {})}.items()
            if (v.get("rpd") or 0) > 0 and _re.match(r"(gemini|gemma|learnlm|antigravity)", k)]
    rows.sort(key=lambda r: (-(r["rpd"] or 0), r["model"]))
    zero = sorted(k for k, v in d["models"].items()
                  if not (v.get("rpd") or 0) and not (v.get("rpm") or 0) and _re.match(r"(gemini|gemma)", k))
    return jsonify(ok=True, project=d.get("project", ""), age=int(time.time() - d["ts"]), rows=rows, zero=zero)


@bp.get("/api/userbot/limits")
def api_limits():
    """Расход квот Gemini за текущие сутки Google (по Тихоокеанскому времени) —
    из usage.db, куда оба бота записывают каждый запрос и лимиты из ошибок 429."""
    if (r := admin_only()) is not None:
        return r
    import sqlite3
    from datetime import datetime
    from zoneinfo import ZoneInfo
    db = "/opt/telegram-bot/usage.db"
    if not os.path.exists(db):
        return jsonify(ok=True, day="", rows=[], reset_in=0)
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    day = now.strftime("%Y-%m-%d")
    reset_in = int(86400 - (now.hour * 3600 + now.minute * 60 + now.second))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        use = con.execute("SELECT model, key, ok, quota, err FROM usage WHERE day = ? AND key > 0", (day,)).fetchall()
        lim = {m: v for m, v in con.execute(
            "SELECT model, lim FROM limits WHERE quota_id LIKE '%PerDay%' AND quota_id LIKE '%Requests%'")}
        exh = {(m, k) for m, k in con.execute("SELECT model, key FROM exhausted WHERE until > ?", (time.time(),))}
    finally:
        con.close()
    glim = _google_models()
    keys = sorted({k for _, k, *_ in use} | {k for _, k in exh}) or [1]
    # Google считает квоту на семейство модели, а не на имя: «…-lite» и «…-lite-preview» тратят один запас.
    # Поэтому строка таблицы — семейство, а в ней сумма по всем его именам.
    fams: dict = {}
    for m in sorted({m for m, *_ in use} | set(lim)):
        fams.setdefault(_quota_family(m, glim), []).append(m)
    rows = []
    for fam, names in fams.items():
        per = []
        for k in keys:
            hits = [u for u in use if u[0] in names and u[1] == k]
            per.append({"key": k, "ok": sum(u[2] for u in hits), "quota": sum(u[3] for u in hits),
                        "err": sum(u[4] for u in hits), "exhausted": any((m, k) in exh for m in names)})
        g = _limit_for(_QUOTA_ALIASES.get(names[0], names[0]), glim).get("rpd")
        learned = next((lim[m] for m in names if m in lim), None)
        used_names = [m for m in names if any(u[0] == m for u in use)]
        rows.append({"model": fam, "names": used_names if (len(used_names) > 1 or (used_names and used_names[0] != fam)) else [],
                     "limit": g if g is not None else learned, "from_google": g is not None,
                     "keys": per, "total": sum(x["ok"] for x in per)})
    rows.sort(key=lambda r: -r["total"])
    return jsonify(ok=True, day=day, rows=rows, keys=keys, reset_in=reset_in)
