"""Настоящие лимиты Google: чтение, кэш и подбор лимита для модели."""
from .core import HERE
import json
import os
import time


_GOOGLE_ADC = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")


_GOOGLE_LIMITS = str(HERE / "google_limits.json")


_GCLOUD = "/opt/google-cloud-sdk/bin/gcloud"


# Какие метрики Google читаем. Чатовые идут в "models": по ним боты строят каскад и минутный ограничитель.
# Классификатор и векторы — в отдельное поле "other", чтобы их появление не меняло поведение ботов.
_QUOTA_KINDS = {"generate_content_free_tier_requests": "r", "generate_content_free_tier_input_token_count": "t",
                "create_decision_free_tier_requests": "r", "create_decision_free_tier_input_token_count": "t",
                "embed_content_free_tier_requests": "r", "embed_content_free_tier_tokens": "t"}


def _google_limits(force: bool = False) -> dict:
    """Лимиты бесплатного тарифа Gemini по моделям — те же, что на странице Rate Limit в
    AI Studio. Берутся у Google (Service Usage API) под аккаунтом, в который вошли через
    админку; результат хранится час, чтобы не дёргать Google на каждое открытие страницы."""
    import subprocess
    import urllib.parse
    import urllib.request
    if not force:
        try:
            with open(_GOOGLE_LIMITS, encoding="utf-8") as f:
                d = json.load(f)
            if time.time() - d.get("ts", 0) < 3600 and "other" in d:
                return d
        except (OSError, ValueError):
            pass
    if not os.path.exists(_GOOGLE_ADC):
        return {"error": "вход в Google не выполнен"}
    tok = subprocess.run([_GCLOUD, "auth", "application-default", "print-access-token"],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    if not tok:
        return {"error": "Google не выдал токен — войди заново"}

    def get(url):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    try:
        projects = [p["projectId"] for p in get("https://cloudresourcemanager.googleapis.com/v1/projects?pageSize=100")
                    .get("projects", []) if p.get("lifecycleState") == "ACTIVE"]
        # Проект AI Studio называется gen-lang-client-…; если таких нет — пробуем все.
        projects = [p for p in projects if p.startswith("gen-lang-client")] or projects
        models: dict = {}
        other: dict = {}
        used = ""
        for proj in projects:
            metrics, page = [], ""
            base = (f"https://serviceusage.googleapis.com/v1beta1/projects/{proj}/services/"
                    "generativelanguage.googleapis.com/consumerQuotaMetrics?pageSize=100&view=FULL")
            try:
                while True:
                    r = get(base + ("&pageToken=" + urllib.parse.quote(page) if page else ""))
                    metrics += r.get("metrics", [])
                    page = r.get("nextPageToken", "")
                    if not page:
                        break
            except Exception:  # noqa: BLE001 — в этом проекте Gemini API не включён
                continue
            for m in metrics:
                kind = m["metric"].rsplit("/", 1)[-1]
                field = _QUOTA_KINDS.get(kind)
                if not field:
                    continue
                target = models if kind.startswith("generate_content") else other
                for lim in m.get("consumerQuotaLimits", []):
                    per = "pd" if "/d/" in lim.get("unit", "") else "pm"
                    for b in lim.get("quotaBuckets", []):
                        name = (b.get("dimensions") or {}).get("model")
                        if name:
                            target.setdefault(name, {})[field + per] = int(b.get("effectiveLimit", "0"))
            if models:
                used = proj
                break
        if not models:   # сбой у Google не должен затирать последний рабочий справочник
            return {"error": "Google не отдал лимиты"}
        d = {"ts": time.time(), "project": used, "models": models, "other": other}
        tmp = _GOOGLE_LIMITS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _GOOGLE_LIMITS)
        return d
    except Exception as exc:  # noqa: BLE001
        return {"error": f"не удалось прочитать лимиты: {str(exc)[:150]}"}


# Псевдонимы моделей: своего запаса у них нет, запросы списываются с модели, на которую они указывают.
# По расходу за 17.11: «3.5-flash-lite» + «flash-lite-latest» вместе упираются в 500 на каждом ключе.
_QUOTA_ALIASES = {"gemini-flash-lite-latest": "gemini-3.5-flash-lite"}


def _google_models() -> dict:
    """Все известные лимиты для показа. Если Google сейчас недоступен — последние полученные."""
    d = _google_limits()
    if d.get("error"):
        try:
            with open(_GOOGLE_LIMITS, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return {}
    return {**(d.get("models") or {}), **(d.get("other") or {})}


def _quota_family(model: str, models: dict) -> str:
    """Семейство, на которое Google списывает запросы к модели (имя из списка лимитов)."""
    model = _QUOTA_ALIASES.get(model, model)
    return max((k for k in models if model == k or model.startswith(k + "-")), key=len, default="") or model


def _limit_for(model: str, models: dict) -> dict:
    """Квота Google записана на семейство («gemini-3.1-flash-lite»), а в запросах — точное
    имя («gemini-3.1-flash-lite-preview»): берём самое длинное имя квоты, с которого начинается модель."""
    best = max((k for k in models if model == k or model.startswith(k + "-")), key=len, default="")
    return models.get(best, {})
