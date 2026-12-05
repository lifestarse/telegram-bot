"""Очередь моделей для ответов в чате: какие провайдеры включены и в каком порядке (providers.json)."""
from .core import _data, _env_read, _err, _instance, _json_file, bp
from flask import jsonify, request
import json


# Модели NVIDIA, проверенные на живой ленте (03.12.2026): отвечают по-русски и в образе.
NV_MODELS = [
    ("thinkingmachines/inkling-2-small", "inkling-2-small — быстрая (3–5 с)"),
    ("nvidia/nemotron-3-ultra-550b-a55b", "nemotron-3-ultra — точнее, медленнее (4–12 с)"),
    ("nvidia/nemotron-3.5-super-vl-120b-a12b", "nemotron-3.5-super — медленная (около 12 с)"),
    ("minimaxai/minimax-m3.1-flash", "minimax-m3.1-flash — бывает очень медленной"),
    ("nvidia/nemotron-3.5-bolt-e4b", "nemotron-3.5-bolt — мгновенная, но отвечает отписками"),
]
PROVIDERS = {"nvidia": "NVIDIA (бесплатно)", "deepseek": "DeepSeek (платно)", "gemini": "Gemini (бесплатно, суточные лимиты)"}


def _known(env: dict) -> dict:
    ds = env.get("USERBOT_DEEPSEEK_MODEL", "deepseek-flash")
    out = {f"nvidia:{m}": title for m, title in NV_MODELS}
    out[f"deepseek:{ds}"] = f"{ds} — быстрая (1–2 с), около $0.002 за ответ"
    out["gemini:strong"] = "сильные модели — около 20 ответов в сутки на ключ"
    out["gemini:lite"] = "облегчённые модели (flash-lite) — около 500 в сутки на ключ"
    return out


def _default(env: dict) -> list:
    ds = env.get("USERBOT_DEEPSEEK_MODEL", "deepseek-flash")
    nv_on = env.get("USERBOT_NVIDIA_CHAT", "0") == "1"
    nv = [m.strip() for m in env.get("USERBOT_NVIDIA_MODELS", "thinkingmachines/inkling-2-small,"
                                     "nvidia/nemotron-3-ultra-550b-a55b").split(",") if m.strip()]
    return ([{"id": f"nvidia:{m}", "on": nv_on} for m in nv]
            + [{"id": f"deepseek:{ds}", "on": bool(env.get("DEEPSEEK_API_KEY")) and env.get("USERBOT_DEEPSEEK", "1") == "1"},
               {"id": "gemini:strong", "on": env.get("USERBOT_STRONG_FIRST", "1") == "1"},
               {"id": "gemini:lite", "on": True}])


@bp.route("/ext/<token>/api/providers", methods=["GET", "POST"])
def providers(token):
    name = _instance(token)
    env = _env_read(name)
    known = _known(env)
    f = _data(name) / "providers.json"
    ready = {"nvidia": any(k.startswith("NVIDIA_API_KEY") and v for k, v in env.items()),
             "deepseek": bool(env.get("DEEPSEEK_API_KEY")),
             "gemini": any(k.startswith("GEMINI_API_KEY") and v for k, v in env.items())}
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        chain, seen = [], set()
        for x in body.get("chain") or []:
            eid = str((x or {}).get("id", ""))
            if eid in known and eid not in seen:
                seen.add(eid)
                chain.append({"id": eid, "on": bool(x.get("on"))})
        off = [p for p in body.get("off") or [] if p in PROVIDERS]
        live = [x for x in chain if x["on"] and x["id"].split(":")[0] not in off and ready[x["id"].split(":")[0]]]
        if not live:
            return _err("Нужна хотя бы одна включённая модель, для которой есть ключ, — иначе боту нечем отвечать")
        f.write_text(json.dumps({"chain": chain, "off": off}, ensure_ascii=False, indent=1), encoding="utf-8")
        return jsonify({"ok": True})
    saved = _json_file(f, None)
    custom = isinstance(saved, dict) and isinstance(saved.get("chain"), list)
    chain = [x for x in (saved["chain"] if custom else _default(env)) if isinstance(x, dict) and x.get("id") in known]
    have = {x["id"] for x in chain}
    chain += [{"id": eid, "on": False} for eid in known if eid not in have]   # остальные известные — в конец, выключенными
    off = [p for p in (saved.get("off") or [] if custom else []) if p in PROVIDERS]
    return jsonify({"ok": True, "custom": custom, "off": off,
                    "providers": [{"id": p, "title": t, "ready": ready[p]} for p, t in PROVIDERS.items()],
                    "chain": [{"id": x["id"], "on": bool(x.get("on")), "provider": x["id"].split(":")[0],
                               "title": known[x["id"]]} for x in chain]})
