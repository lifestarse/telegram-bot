"""История для Gemma подрезается под её минутную квоту входных токенов (16k), а не под общий предел."""
import unittest

from google.genai import types

import tests  # noqa: F401 — окружение до импорта бота
import config
import gemini_client as g

GEMMA = "gemma-4-31b-it"
GEMINI = "gemini-3.5-flash"


def history(n: int, words: int = 400) -> list[types.Content]:
    """n реплик по очереди пользователя и модели; последняя — пользователя, если n нечётное."""
    return [types.Content(role="user" if i % 2 == 0 else "model",
                          parts=[types.Part(text=f"реплика {i}: " + "слово " * words)]) for i in range(n)]


def tokens(contents: list[types.Content]) -> int:
    return sum(config.estimate_tokens(p.text or "") for c in contents for p in c.parts or [] if p.text)


class GemmaContextTest(unittest.TestCase):
    def test_overhead_counts_prompt_and_tools(self):
        prompt = "Ты помощник в чате. " * 200
        bare = types.GenerateContentConfig(system_instruction=prompt)
        decl = types.FunctionDeclaration(name="search", description="Поиск в интернете. " * 100)
        with_tools = types.GenerateContentConfig(system_instruction=prompt, tools=[types.Tool(function_declarations=[decl])])
        self.assertEqual(g._overhead_tokens(None), 0)
        self.assertGreaterEqual(g._overhead_tokens(bare), config.estimate_tokens(prompt))
        self.assertGreater(g._overhead_tokens(with_tools), g._overhead_tokens(bare) + 300)

    def test_long_history_fits_gemma_minute_quota(self):
        hist = history(121)
        kept = g._fit_context(hist, GEMMA, g._CONFIG)
        total = g._overhead_tokens(g._CONFIG) + tokens(kept)
        self.assertLessEqual(total, int(g.GEMMA_INPUT_TPM * 0.85),
                             "запрос к Gemma (промпт, инструменты и история) не влезает в минутную квоту")
        self.assertIs(kept[-1], hist[-1], "последнее сообщение должно остаться")
        self.assertEqual(kept[0].role, "user", "история должна начинаться с реплики пользователя")
        self.assertLess(len(kept), len(hist))

    def test_other_models_keep_their_own_limit(self):
        hist = history(121)
        gemma = g._fit_context(hist, GEMMA, g._CONFIG)
        gemini = g._fit_context(hist, GEMINI, g._CONFIG)
        self.assertGreater(len(gemini), len(gemma))
        self.assertLessEqual(tokens(gemini), config.context_limit(GEMINI))

    def test_short_history_is_untouched(self):
        hist = history(5, words=50)
        self.assertEqual(g._fit_context(hist, GEMMA, g._CONFIG), hist)


if __name__ == "__main__":
    unittest.main()
