"""Резервные LLM-провайдеры с OpenAI-совместимым API (SambaNova, NVIDIA).

Вступают в игру, только когда весь каскад Gemini недоступен. Держат полный
function calling, поэтому инструменты продолжают работать и на резерве.
"""
import json
import logging
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

# openai импортируем лениво, в _client(): сам импорт стоит ~16-18 МБ RSS
# (его pydantic-модели), а юзерботы тянут этот модуль через gemini_client,
# но резерв не вызывают никогда (DeepSeek/NVIDIA у них идут через httpx).
# Боту это стоит ~0,7 с на первом обращении к резерву, и только один раз.
if TYPE_CHECKING:
    from openai import AsyncOpenAI

import config
from config import FALLBACK_CONTEXT_TOKENS, FALLBACK_PROVIDERS, FALLBACK_TIMEOUT_SECONDS
from tools import DECLARATIONS, HANDLERS

log = logging.getLogger(__name__)


def _to_openai_schema(node):
    """Gemini пишет типы капсом ("OBJECT"), OpenAI ждёт строчные ("object")."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "type" and isinstance(value, str):
                out[key] = value.lower()
            else:
                out[key] = _to_openai_schema(value)
        return out
    if isinstance(node, list):
        return [_to_openai_schema(item) for item in node]
    return node


_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": d["name"],
            "description": d["description"],
            "parameters": _to_openai_schema(d.get("parameters", {"type": "object", "properties": {}})),
        },
    }
    for d in __import__("tools").request_declarations()   # в режиме «ссылок» — только tool_help и call_tool
]

# Клиенты создаём лениво и переиспользуем: (провайдер, ключ) -> клиент.
_clients: dict[tuple[str, int], "AsyncOpenAI"] = {}

# "провайдер/модель" -> время, до которого не трогаем её после 429.
_cooldown: dict[str, float] = {}
RATE_LIMIT_COOLDOWN = 60.0


def _client(provider: dict, index: int) -> "AsyncOpenAI":
    key = (provider["name"], index)
    if key not in _clients:
        from openai import AsyncOpenAI  # лениво, см. комментарий у импортов

        _clients[key] = AsyncOpenAI(
            base_url=provider["base_url"],
            api_key=provider["keys"][index],
            timeout=FALLBACK_TIMEOUT_SECONDS,
            max_retries=0,  # ретраи ведём сами, перебирая ключи и модели
        )
    return _clients[key]


def _to_messages(history) -> list[dict]:
    """Gemini-история -> messages, с обрезкой под лимит контекста.

    Обрезка обязательна: раньше сюда уходила вся история целиком, и модели
    вроде nemotron тратили по 48 секунд на один вызов инструмента, разбирая
    десятки тысяч токенов переписки.
    """
    messages, total = [], 0
    for content in reversed(history):
        # Части — через пустую строку: вторая часть реплики пользователя — служебная
        # пометка об инструментах, и она не должна сливаться с его словами.
        text = "\n\n".join(part.text for part in (content.parts or []) if part.text)
        if not text.strip():
            continue
        total += config.estimate_tokens(text)
        if total > FALLBACK_CONTEXT_TOKENS and messages:
            break
        messages.append(
            {"role": "assistant" if content.role == "model" else "user", "content": text}
        )

    messages.reverse()
    # Диалог должен начинаться с реплики пользователя.
    while messages and messages[0]["role"] == "assistant":
        messages.pop(0)
    return [{"role": "system", "content": _system_text()}] + messages


def _system_text() -> str:
    """Тот же системный текст, что у Gemini: промпт и, в режиме ссылок, список инструментов. Без списка
    резервная модель видела две безымянные функции и отвечала по памяти или тратила шаг на справку."""
    import tools

    prompt = config.SYSTEM_PROMPT
    if getattr(tools, "TOOLS_MODE", "") == "links":
        try:
            prompt += "\n\n" + tools.catalog_text()
        except Exception as exc:  # noqa: BLE001
            log.warning("Список инструментов для резерва не собран: %s", exc)
    return prompt


async def _run_tool_calls(tool_calls) -> list[dict]:
    """Выполняет инструменты, запрошенные моделью, в OpenAI-формате."""
    results = []
    for call in tool_calls:
        handler = HANDLERS.get(call.function.name)
        if handler is None:
            output = f"Инструмент {call.function.name} не существует."
        else:
            try:
                args = json.loads(call.function.arguments or "{}")
                output = await handler(**args)
            except Exception as exc:  # noqa: BLE001
                log.warning("Инструмент %s упал: %s", call.function.name, exc)
                output = f"Инструмент {call.function.name} завершился ошибкой: {exc}"
        results.append({"role": "tool", "tool_call_id": call.id, "content": str(output)})
        buf = _trace.get()
        if buf is not None:
            try:
                args = json.loads(call.function.arguments or "{}")
            except ValueError:
                args = {}
            buf.append((call.function.name, args, str(output)))
    return results


# Вызовы инструментов резерва за ask(): (имя, аргументы, результат). Из них
# gemini_client делает пометку для истории — как и для вызовов Gemini.
_trace: ContextVar[list | None] = ContextVar("fallback_trace", default=None)


def begin_trace() -> None:
    _trace.set([])


def take_trace() -> list:
    buf = _trace.get() or []
    out = list(buf)
    buf.clear()
    return out


async def _generate(provider: dict, model: str, index: int, history) -> str:
    """Полный диалог с одной моделью, включая цикл инструментов. Ответ с кашей из алфавитов (иероглифы,
    английский посреди русского слова) не возвращается: бросаем ошибку, и очередь берёт следующую модель."""
    text = await _generate_raw(provider, model, index, history)
    import langguard
    context = "\n".join(m.get("content") or "" for m in _to_messages(history)[-4:] if isinstance(m.get("content"), str))
    bad = langguard.problem(text, context[-4000:])
    if bad:
        log.warning("%s/%s: %s — ответ отброшен: %r", provider["name"], model, bad, text[:120])
        raise RuntimeError(f"ответ на смеси языков ({bad})")
    return text


async def _generate_raw(provider: dict, model: str, index: int, history) -> str:
    client = _client(provider, index)
    messages = _to_messages(history)
    if provider["name"] == "nvidia" and messages and messages[0].get("role") == "system":
        import langguard
        messages[0] = {**messages[0], "content": messages[0]["content"] + langguard.NOTE}

    # Шагов меньше, чем у Gemini: у резерва каждый шаг стоит 5-7 секунд,
    # и двенадцать попыток подряд превращаются в полторы минуты ожидания.
    for _ in range(config.FALLBACK_MAX_TOOL_CALLS):
        response = await client.chat.completions.create(
            model=model, messages=messages, tools=_TOOLS
        )
        # Отмечаем модель до выполнения инструментов: model_status должен
        # показывать того, кто их вызвал, а не прошлого отвечавшего.
        try:
            import gemini_client

            gemini_client.remember_model(f"{provider['name']}/{model}")
        except Exception:  # noqa: BLE001 — отметка не критична для ответа
            pass

        message = response.choices[0].message
        if not message.tool_calls:
            return (message.content or "").strip() or "Пустой ответ от модели."

        log.info(
            "%s/%s: инструменты %s",
            provider["name"], model, [c.function.name for c in message.tool_calls],
        )
        messages.append(message.model_dump(exclude_none=True))
        messages.extend(await _run_tool_calls(message.tool_calls))

    # Лимит шагов исчерпан. Просто повторить запрос мало: модель снова
    # попытается вызвать инструмент и вернёт пустоту. Требуем словами.
    messages.append({
        "role": "user",
        "content": (
            "Хватит вызывать инструменты — лимит шагов исчерпан. Ответь СЕЙЧАС "
            "обычным текстом: что удалось выяснить и сделать, а что нет и почему. "
            "Пустой ответ недопустим."
        ),
    })
    final = await client.chat.completions.create(model=model, messages=messages)
    text = (final.choices[0].message.content or "").strip()
    if text:
        return text

    # Даже так пусто — отдаём хотя бы то, что успели узнать из инструментов,
    # чтобы пользователь не получил бессмысленную заглушку.
    collected = [
        m.get("content", "")[:400] for m in messages
        if m.get("role") == "tool" and m.get("content")
    ]
    if collected:
        log.warning("%s: пустой ответ, отдаю результаты инструментов", model)
        return (
            "Не смог собрать связный ответ, но вот что удалось найти:\n\n"
            + "\n\n".join(collected[-3:])
        )
    return (
        "Не получилось выполнить задачу: модель перестала отвечать после "
        "нескольких попыток. Попробуй переформулировать или повторить запрос."
    )


async def ask(history, only: str | None = None, model: str | None = None) -> tuple[str, str]:
    """Перебирает провайдеры -> модели -> ключи. Возвращает (ответ, "провайдер/модель").
    only — имя одного провайдера (очередь моделей из админки зовёт их по одному)."""
    providers = [p for p in FALLBACK_PROVIDERS if only is None or p["name"] == only]
    if not providers:
        raise RuntimeError("Резервные провайдеры не настроены" if only is None else f"Провайдер {only} не настроен")

    last_error: Exception | None = None
    now = time.monotonic()

    only_model = model   # очередь моделей может звать одну конкретную модель провайдера
    for provider in providers:
        for model in provider["models"]:
            if only_model and model != only_model:
                continue
            tag = f"{provider['name']}/{model}"
            # Модель недавно вернула 429 — не тратим на неё время снова.
            # Без этого бот каждый раз перебирал все модели SambaNova,
            # получал rate limit и терял по секунде на каждой.
            if _cooldown.get(tag, 0) > now:
                continue

            for index in range(len(provider["keys"])):
                try:
                    text = await _generate(provider, model, index, history)
                    log.info("Ответ от резерва: %s (ключ #%s)", tag, index + 1)
                    _cooldown.pop(tag, None)
                    return text, tag
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    log.warning("%s ключ #%s: %s", tag, index + 1, str(exc)[:120])
                    if "rate limit" in str(exc).lower() or "429" in str(exc):
                        _cooldown[tag] = time.monotonic() + RATE_LIMIT_COOLDOWN
                        break  # остальные ключи упрутся в тот же лимит

    raise RuntimeError(f"Резервные провайдеры недоступны. Последняя ошибка: {last_error}")


def status() -> str:
    """Строки о резерве для команды /model."""
    if not FALLBACK_PROVIDERS:
        return "  не настроены"
    return "\n".join(
        f"  {p['name']}: {len(p['keys'])} ключ(а), модели: {', '.join(p['models'])}"
        for p in FALLBACK_PROVIDERS
    )
