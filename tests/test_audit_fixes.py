"""Проверки исправлений из разбора накопившихся ошибок: каскад моделей, обрезка контекста, адреса, OCR."""
import unittest
from types import SimpleNamespace
from unittest import mock

from google.genai import types

import tests  # noqa: F401 — окружение до импорта бота
import gemini_client as g
import netguard


def user(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part(text=text)])


def call(name: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args={"q": "x"}))])


def result(name: str, text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part.from_function_response(name=name, response={"result": text})])


class FitContextTest(unittest.TestCase):
    def test_tool_chain_is_not_cut_from_its_question(self):
        old = [user("старое " + "слово " * 400) if i % 2 == 0 else
               types.Content(role="model", parts=[types.Part(text="ответ " + "слово " * 400)]) for i in range(120)]
        tail = [user("найди страницу"), call("open_url"), result("open_url", "текст " * 3000)]
        kept = g._fit_context(old + tail, "gemma-4-31b-it", g._CONFIG)
        self.assertIs(kept[-1], tail[-1])
        self.assertIn(tail[0], kept, "вопрос, к которому относятся вызовы инструментов, обязан остаться")
        self.assertEqual(kept[0].role, "user")
        self.assertFalse(g._has_tool_part(kept[0]), "история не может начинаться с результата инструмента")

    def test_tool_results_are_counted(self):
        self.assertGreater(g._content_tokens(result("open_url", "слово " * 2000)), 1000)


class PointerTest(unittest.TestCase):
    def test_lists_keep_separate_pointers(self):
        self.assertEqual(g._slot(g.MODELS, "answer"), "answer")
        self.assertEqual(g._slot(g.WEAK_MODELS, "answer"), "answer:lite")
        self.assertEqual(g._slot(g.MODELS + g.WEAK_MODELS, "answer"), "answer:all")
        self.assertEqual(g._slot(g.WEAK_MODELS, "tool"), "tool")

    def test_retry_delay_with_decimals(self):
        self.assertEqual(g._retry_delay("{'retryDelay': '3.5s'}"), 3.5)
        self.assertEqual(g._retry_delay("{'retryDelay': '26s'}"), 26.0)
        self.assertIsNone(g._retry_delay("нет задержки"))


class CascadeTest(unittest.IsolatedAsyncioTestCase):
    async def test_next_stage_does_not_repeat_tools(self):
        """Ступень упала после вызова инструмента — следующая продолжает, а не ставит напоминание второй раз."""
        ran = []
        wants_tool = SimpleNamespace(function_calls=[SimpleNamespace(name="set_reminder", args={})],
                                     candidates=[SimpleNamespace(content=call("set_reminder"))], text="")
        final = SimpleNamespace(function_calls=None, candidates=[], text="готово")
        seen = []

        async def request(models, phase, contents, *a, **kw):
            seen.append((models, len(contents)))
            if models is g.MODELS:
                if len(seen) == 1:
                    return wants_tool, "strong"
                raise RuntimeError("Все модели (answer) недоступны")
            return final, "lite"

        async def run_tools(response):
            ran.append(response.function_calls[0].name)
            return [types.Part.from_function_response(name="set_reminder", response={"result": "ok"})]

        async def tool_phase(history):
            ran.append("tool_phase")
            return [], False

        carry: list = []
        with mock.patch.object(g, "_request", request), mock.patch.object(g, "_run_tools", run_tools), \
                mock.patch.object(g, "_tool_phase", tool_phase):
            with self.assertRaises(RuntimeError):
                await g._ask_gemini([user("напомни завтра")], g.MODELS, carry, last_resort=False)
            self.assertEqual(len(carry), 2, "вызов и его результат остаются следующей ступени")
            text, model = await g._ask_gemini([user("напомни завтра")], g.WEAK_MODELS, carry, last_resort=False)
        self.assertEqual((text, model), ("готово", "lite"))
        self.assertEqual(ran, ["tool_phase", "set_reminder"], "инструмент выполнен один раз")
        self.assertEqual(seen[-1][1], 3, "вторая ступень получила вопрос вместе с уже сделанным")

    def test_done_note_for_fallback(self):
        note = g._done_note([call("set_reminder"), result("set_reminder", "поставлено")])
        self.assertEqual(len(note), 1)
        self.assertIn("set_reminder", note[0].parts[0].text)
        self.assertIn("поставлено", note[0].parts[0].text)
        self.assertEqual(g._done_note([]), [])


class NetGuardTest(unittest.TestCase):
    def test_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1/", "http://10.0.0.5:8080/x", "http://169.254.169.254/latest/meta-data",
                    "http://[::1]/", "http://192.168.1.1", "http://0.0.0.0/"):
            self.assertFalse(netguard.url_public(url), url)

    def test_public_address_is_allowed(self):
        self.assertTrue(netguard.url_public("https://8.8.8.8/"))


class OcrTest(unittest.TestCase):
    def test_similar_lines_of_a_picture_stay_separate(self):
        try:
            import ocr_local
        except ImportError as exc:
            self.skipTest(str(exc))
        lines = ["Вася: 100 очков", "Петя: 120 очков", "Коля: 130 очков"]
        text = ocr_local._clean(lines, count=True)
        for line in lines:
            self.assertIn(line, text)
        self.assertNotIn("×", text)
        self.assertIn("×3", ocr_local._clean(["Поражение"] * 3, count=True))


if __name__ == "__main__":
    unittest.main()
