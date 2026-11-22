"""Подагенты: отдельные вызовы модели под конкретную подзадачу.

Зачем: у подагента в контексте только его задача, а не весь разговор.
Он не отвлекается на постороннее, тратит меньше токенов и может работать
параллельно с другими. Основная модель получает готовую выжимку вместо
десятка промежуточных шагов с инструментами.
"""
import asyncio
import logging

from google.genai import types

import config

log = logging.getLogger(__name__)

AGENT_PROMPT = """Ты — исполнитель одной конкретной задачи. Работаешь автономно
и возвращаешь результат старшей модели, а не человеку.

Правила:
- Выполни ровно то, что поручено, пользуясь инструментами.
- Не задавай уточняющих вопросов: спросить некого, действуй по обстоятельствам.
- В ответе — только результат: факты, цифры, ссылки, цитаты из источников.
- Пиши сжато, без вступлений и вежливых оборотов. Это данные для обработки.
- Если выполнить не удалось, так и напиши: что пробовал и что помешало.
  Выдуманный ответ хуже честного «не вышло»."""


def _agent_tools():
    """Инструменты подагента: все, кроме запуска других подагентов.

    Рекурсия здесь опаснее всего: один неудачный промпт — и вызовы
    размножаются, выжигая суточную квоту за минуты.
    """
    from tools import DECLARATIONS

    return [d for d in DECLARATIONS if d["name"] != "run_agents"]


async def run_one(task: str, index: int = 0) -> str:
    """Выполняет одну подзадачу. Возвращает результат текстом."""
    import gemini_client
    from tools import HANDLERS

    log.info("агент #%s: %s", index + 1, task[:70])

    contents = [types.Content(role="user", parts=[types.Part(text=task)])]
    cfg = types.GenerateContentConfig(
        system_instruction=AGENT_PROMPT,
        tools=[types.Tool(function_declarations=_agent_tools())],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    models = config.MODELS + config.WEAK_MODELS
    for step in range(config.AGENT_MAX_STEPS):
        response = None
        for model in models:
            for key_index, client in enumerate(gemini_client._clients):
                if not gemini_client.key_alive(key_index):
                    continue
                try:
                    response = await client.aio.models.generate_content(
                        model=model, contents=contents, config=cfg
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    gemini_client.note_key_error(key_index, exc)
                    log.debug("агент #%s, %s: %s", index + 1, model, str(exc)[:80])
            if response is not None:
                break

        if response is None:
            return "Модели недоступны — задача не выполнена."

        if not response.function_calls:
            return (response.text or "").strip() or "Пустой ответ."

        log.info(
            "агент #%s, шаг %s: %s",
            index + 1, step + 1, [c.name for c in response.function_calls],
        )
        contents.append(response.candidates[0].content)
        contents.append(
            types.Content(role="user", parts=await gemini_client._run_tools(response))
        )

    return "Не уложился в отведённые шаги. Промежуточный итог: " + (
        (contents[-1].parts[0].text or "")[:500] if contents[-1].parts else "нет данных"
    )


async def run_many(tasks: list[str]) -> list[str]:
    """Выполняет подзадачи параллельно. Порядок результатов сохраняется."""
    tasks = tasks[: config.AGENT_MAX_COUNT]
    log.info("Запускаю %s агентов параллельно", len(tasks))

    async def guarded(task: str, i: int) -> str:
        try:
            return await asyncio.wait_for(
                run_one(task, i), timeout=config.AGENT_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            return f"Не успел за {config.AGENT_TIMEOUT_SECONDS} c."
        except Exception as exc:  # noqa: BLE001 — сбой одного не рушит остальных
            log.warning("агент #%s упал: %s", i + 1, exc)
            return f"Сбой: {type(exc).__name__}."

    return await asyncio.gather(*[guarded(t, i) for i, t in enumerate(tasks)])
