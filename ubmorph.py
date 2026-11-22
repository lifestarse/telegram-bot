"""Начальные формы слов для поиска: «души», «душам», «душой» → «душа»; «шёл» → «идти».

Работает локально (библиотека pymorphy3), без запросов к моделям. Если библиотеки нет,
поиск остаётся рабочим — просто без словоформ.
"""
import re

try:
    import pymorphy3
    _morph = pymorphy3.MorphAnalyzer()
except Exception:  # noqa: BLE001 — библиотека не установлена
    _morph = None

_cache: dict[str, str] = {}
_WORD = re.compile(r"[^\W_]+")
_CYR = re.compile(r"[а-я]")


def norm(text: str) -> str:
    """Единый вид для индекса и запроса: нижний регистр, «ё» как «е»."""
    return (text or "").lower().replace("ё", "е")


def tokens(text: str) -> list[str]:
    return _WORD.findall(norm(text))


def lemma(word: str) -> str:
    """Начальная форма слова (для нерусских и неизвестных слов — само слово)."""
    w = norm(word)
    if _morph is None or len(w) < 3 or not _CYR.search(w):
        return w
    hit = _cache.get(w)
    if hit is None:
        try:
            hit = norm(_morph.parse(w)[0].normal_form)
        except Exception:  # noqa: BLE001
            hit = w
        if len(_cache) > 400_000:
            _cache.clear()
        _cache[w] = hit
    return hit


def index_text(text: str) -> str:
    """Что кладём в указатель: сами слова и их начальные формы (без повторов)."""
    seen: dict[str, None] = {}
    for w in tokens(text):
        seen[w] = None
        seen[lemma(w)] = None
    return " ".join(seen)
