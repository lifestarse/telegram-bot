"""Сверяет списки моделей бота с тем, что реально доступно ключам Gemini, и пишет models_auto.json.

Модель добавляется, только если: она есть в списке у ключа, умеет отвечать текстом, на бесплатном тарифе
у неё есть суточная квота (лимиты — из файла, который админка получает у Google) И пробный запрос к ней
прошёл. Последнее обязательно: Google держит в списке и в квотах модели, которые на деле отвечают
«больше недоступна» (так было с gemini-2.5-flash). Убирается модель, которой в списке у ключа больше нет.

    .venv/bin/python models_update.py [путь к google_limits.json]
"""
import json
import sys
import time
from pathlib import Path

import config
from google import genai

OUT = Path(__file__).parent / "models_auto.json"
LIMITS = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/ecoflow/google_limits.json")
# Не текстовые чат-модели и псевдонимы: в каскад ответов не годятся.
SKIP = ("tts", "image", "live", "audio", "embedding", "robotics", "computer-use", "transcribe", "customtools",
        "banana", "omni", "latest", "learnlm", "research", "-exp", "lyria", "veo", "imagen", "aqa", "guard")
MAX_PROBES = 6      # пробных запросов за один запуск: каждый тратит запрос из суточной квоты
BAD_DAYS = 7        # модель, не прошедшую пробу, не перепроверяем неделю


def limit_for(model: str, limits: dict) -> dict:
    best = max((k for k in limits if model == k or model.startswith(k + "-")), key=len, default="")
    return limits.get(best, {})


def main() -> None:
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    bad = {m: ts for m, ts in (old.get("bad") or {}).items() if time.time() - ts < BAD_DAYS * 86400}
    try:
        limits = json.loads(LIMITS.read_text(encoding="utf-8")).get("models") or {}
    except (OSError, ValueError):
        limits = {}
    clients = [genai.Client(api_key=k) for k in config.GEMINI_KEYS]
    listed = {}
    for m in clients[0].models.list():
        name = m.name.split("/")[-1]
        listed[name] = "generateContent" in (getattr(m, "supported_actions", None) or [])
    if len(listed) < 10:
        sys.exit("Google отдал подозрительно короткий список моделей — ничего не меняю")
    base = list(config.MODELS) + list(config.WEAK_MODELS)
    drop = [m for m in base if m not in listed]
    notes = []
    strong_add, weak_add = list(old.get("strong_add") or []), list(old.get("weak_add") or [])
    # ранее добавленные, которых у Google больше нет, — убираем
    strong_add = [m for m in strong_add if listed.get(m)]
    weak_add = [m for m in weak_add if listed.get(m)]
    known = set(base) | set(strong_add) | set(weak_add)
    cands = []
    for name, can in sorted(listed.items()):
        if not can or name in known or name in bad or not name.startswith(("gemini-", "gemma-")):
            continue
        if any(x in name for x in SKIP):
            continue
        if not limits:
            continue   # лимиты неизвестны — вслепую не добавляем
        if (limit_for(name, limits).get("rpd") or 0) <= 0:
            continue
        cands.append(name)
    for name in cands[:MAX_PROBES]:
        verdict = "нет ответа"
        for cl in clients[:3]:
            try:
                r = cl.models.generate_content(model=name, contents="Ответь одним словом: привет")
                verdict = "ok" if (r.text or "").strip() else "пустой ответ"
                break
            except Exception as exc:  # noqa: BLE001
                text = str(exc)
                if "RESOURCE_EXHAUSTED" in text or "429" in text:
                    verdict = "ok"      # модель есть, просто на этом ключе кончилась квота
                    break
                verdict = "404" if "404" in text or "NOT_FOUND" in text else text[:60]
                if verdict == "404":
                    break
        if verdict == "ok":
            (weak_add if ("lite" in name or name.startswith("gemma-")) else strong_add).append(name)
            notes.append(f"добавлена {name} ({limit_for(name, limits).get('rpd')} в сутки)")
        else:
            bad[name] = time.time()
            notes.append(f"пропущена {name}: проба не прошла ({verdict})")
    if len(cands) > MAX_PROBES:
        notes.append(f"ещё {len(cands) - MAX_PROBES} кандидатов проверю в следующий раз")
    for m in drop:
        notes.append(f"убрана {m}: у Google её больше нет")
    data = {"ts": time.time(), "strong_add": strong_add, "weak_add": weak_add, "drop": drop, "bad": bad,
            "notes": notes, "listed": len(listed)}
    changed = any(old.get(k) != data[k] for k in ("strong_add", "weak_add", "drop"))
    if changed or not OUT.exists():
        OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        # состав не изменился: обновляем отметку времени и заметки, не трогая время изменения файла,
        # чтобы боты не перечитывали список зря
        st = OUT.stat()
        OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        import os
        os.utime(OUT, (st.st_atime, st.st_mtime))
    print(json.dumps({"changed": changed, "notes": notes, "strong_add": strong_add, "weak_add": weak_add, "drop": drop},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
