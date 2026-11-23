"""Таблица расхода по ключам и моделям."""
from . import quotas
from flask import jsonify
import time
from .core import _env_read, _instance, _ordered_keys, bp
from .usage_db import _usage_path


def _day_limit(model: str, learned: dict, google: dict) -> int | None:
    """Суточный лимит на один ключ: настоящий из справочника Google, иначе из ответа «квота исчерпана».
    Догадок по названию модели больше нет: неизвестный лимит лучше честно не показывать."""
    try:
        import sys
        main = quotas
        got = main._limit_for(main._QUOTA_ALIASES.get(model, model), google).get("rpd")
        if got is not None and int(got) > 0:
            return int(got)
    except Exception:  # noqa: BLE001
        pass
    return learned.get(model)


@bp.route("/ext/<token>/api/usage")
def usage(token):
    """Расход ключей Gemini этого экземпляра за текущие сутки Google (сброс в полночь по Тихоокеанскому времени)."""
    name = _instance(token)
    import sqlite3
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo
    env = _env_read(name)
    keys = [v[:6] + "…" + v[-4:] for v in _ordered_keys(env)]  # тот же порядок, что у бота: ключ №1, №2…
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    day = now.strftime("%Y-%m-%d")
    reset_in = int(86400 - (now.hour * 3600 + now.minute * 60 + now.second))
    db = _usage_path(name)
    use, learned, exhausted = [], {}, set()
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            use = con.execute("SELECT model, key, ok, quota, err FROM usage WHERE day = ?", (day,)).fetchall()
            learned = {m: v for m, v in con.execute(
                "SELECT model, lim FROM limits WHERE quota_id LIKE '%PerDay%' AND quota_id LIKE '%Requests%'")}
            exhausted = {(m, k) for m, k in con.execute("SELECT model, key FROM exhausted WHERE until > ?", (time.time(),))}
            con.close()
        except Exception:  # noqa: BLE001
            pass
    main = quotas
    try:
        google = main._google_models()   # один раз на запрос: при сбое Google страница не должна ждать на каждой строке
    except Exception:  # noqa: BLE001
        google = {}

    def family(model: str) -> str:
        # квота у Google общая на семейство модели («…-lite» и «…-lite-preview» тратят один запас)
        try:
            return main._quota_family(model, google)
        except Exception:  # noqa: BLE001
            return model
    n = len(keys)
    per_key = [{"n": i + 1, "mask": keys[i], "ok": 0, "quota": 0, "err": 0} for i in range(n)]
    gone = {"n": 0, "gone": True, "mask": "Удалённые ключи", "ok": 0, "quota": 0, "err": 0}
    rows = {}
    for model, key, ok, quota, err in use:
        fam = family(model)
        r = rows.setdefault(fam, {"model": fam, "names": [], "limit": None, "ok": 0, "quota": 0, "err": 0,
                                  "gone_ok": 0, "gone_quota": 0, "gone_err": 0, "keys": [0] * n, "out": [False] * n})
        if r["limit"] is None:
            r["limit"] = _day_limit(model, learned, google)
        if model != fam and model not in r["names"]:
            r["names"].append(model)
        if 1 <= key <= n:
            # в «X из Y» идёт только расход ключей, которые есть сейчас: запас удалённых уже недоступен
            per_key[key - 1]["ok"] += ok
            per_key[key - 1]["quota"] += quota
            per_key[key - 1]["err"] += err
            r["ok"] += ok
            r["quota"] += quota
            r["err"] += err
            r["keys"][key - 1] += ok
        else:
            gone["ok"] += ok
            gone["quota"] += quota
            gone["err"] += err
            r["gone_ok"] += ok
            r["gone_quota"] += quota
            r["gone_err"] += err
    for model, key in exhausted:
        fam = family(model)
        if fam in rows and 1 <= key <= n:
            rows[fam]["out"][key - 1] = True
    out = sorted(rows.values(), key=lambda r: (-(r["ok"] + r["quota"]), -r["gone_ok"]))
    for r in out:
        r["room"] = r["limit"] * n if r["limit"] and n else None
    shown = per_key + ([gone] if gone["ok"] or gone["quota"] or gone["err"] else [])
    return jsonify({"ok": True, "day": day, "reset_in": reset_in, "keys": shown, "rows": out,
                    "total": sum(k["ok"] for k in shown)})
