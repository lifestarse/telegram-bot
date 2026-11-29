"""ИИ-помощник админки: один вопрос к Gemini отдельным коротким процессом.

Запускает его админка (admin/botadmin/helper.py) со своим BOT_ENV_FILE: ключи, прокси и учёт расхода — того бота, из
чьей админки спросили. На вход (stdin) — JSON {"system": текст, "turns": [{"role": "user"|"model", "text": …}]},
на выход (stdout) — одна строка JSON {"ok": true, "text": …, "model": …} или {"ok": false, "error": …}.
Аккаунт Telegram не трогает и ничего не меняет.
"""
import asyncio
import json
import sys
import time

TIMEOUT = 60       # секунд на все попытки: страница ждёт ответа, а Cloudflare обрывает запрос на сотой секунде
ONE_TIMEOUT = 20   # и на одну модель: зависшая не должна съедать всё время


async def answer(req: dict) -> dict:
    import gemini_client
    from google.genai import types
    turns = [types.Content(role="model" if t.get("role") == "model" else "user",
                           parts=[types.Part(text=str(t.get("text") or ""))]) for t in req.get("turns") or []]
    # Только облегчённые модели: у сильных 20 запросов в сутки, они нужны самому боту.
    gemini_client.apply_auto_models(force=True)
    end = time.monotonic() + TIMEOUT
    error: Exception = RuntimeError("нет моделей")
    for model in list(gemini_client.WEAK_MODELS):
        left = end - time.monotonic()
        if left < 2:
            break
        # Gemma уровень LOW отклоняет (400), ей подходит только HIGH
        level = "HIGH" if "gemma" in model else "LOW"
        cfg = types.GenerateContentConfig(system_instruction=str(req.get("system") or ""), temperature=0.3,
                                          max_output_tokens=4096,
                                          thinking_config=types.ThinkingConfig(thinking_level=level))
        try:
            response, used = await asyncio.wait_for(
                gemini_client._request([model], "secretary", turns, cfg=cfg), min(left, ONE_TIMEOUT))
        except (asyncio.TimeoutError, TimeoutError):
            error = TimeoutError()
            continue
        except Exception as exc:  # noqa: BLE001 — исчерпана или недоступна: пробуем следующую
            error = exc
            continue
        text = (response.text or "").strip()
        if text:
            return {"ok": True, "text": text, "model": used}
        error = ValueError("empty")
    raise error


def main() -> None:
    try:
        req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        out = asyncio.run(answer(req))
    except (asyncio.TimeoutError, TimeoutError):
        out = {"ok": False, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001 — текст ошибки наружу не отдаём: Google пишет в нём и сам ключ
        out = {"ok": False, "error": "empty" if str(exc) == "empty" else "failed", "kind": type(exc).__name__}
    print(json.dumps(out))   # ASCII: в ответе бывают знаки, которые похожи на перевод строки


if __name__ == "__main__":
    main()
