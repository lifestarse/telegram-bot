"""История в памяти — компактные storage.Msg; в модель уходят настоящие types.Content."""
import os
import unittest
from unittest import mock

from google.genai import types

import tests  # noqa: F401 — окружение до импорта бота
import storage


class CompactHistoryTest(unittest.TestCase):
    def setUp(self):
        db = os.path.join(tests.TMP, f"hist-{self.id()}.db")
        arc = os.path.join(tests.TMP, f"arc-{self.id()}.db")
        patches = [mock.patch.object(storage, "DB_PATH", db),
                   mock.patch.object(storage, "ARCHIVE_DB_PATH", arc)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        storage.init()

    def test_load_all_keeps_notes_and_applies_trim(self):
        storage._append_pair_sync(1, "старый вопрос", "старый ответ", "")
        storage._append_pair_sync(1, "вопрос", "ответ", "пометка инструментов")
        storage._append_pair_sync(2, "другой чат", "ок", "")
        trimmed = []

        def trim(chat):
            trimmed.append(len(chat))
            del chat[:2]  # как trim_history: правит список на месте

        hist = storage.load_all(trim=trim)
        self.assertEqual(sorted(trimmed), [2, 4])
        self.assertEqual([(m.role, [p.text for p in m.parts]) for m in hist[1]],
                         [("user", ["вопрос", "пометка инструментов"]), ("model", ["ответ"])])
        self.assertEqual(hist[2], [])
        self.assertTrue(all(isinstance(m, storage.Msg) for m in hist[1]))

    def test_as_contents_builds_fresh_contents_and_passes_content_through(self):
        ready = types.Content(role="user", parts=[types.Part(text="уже Content")])
        live = [storage.Msg("user", "вопрос", "пометка"), storage.Msg("model", "ответ"), ready]
        out = storage.as_contents(live)
        self.assertTrue(all(isinstance(c, types.Content) for c in out))
        self.assertEqual(out[0], types.Content(role="user", parts=[types.Part(text="вопрос"),
                                                                   types.Part(text="пометка")]))
        self.assertIs(out[2], ready)
        out.append(ready)  # запрос дописывают — живая история не меняется
        self.assertEqual(len(live), 3)


if __name__ == "__main__":
    unittest.main()
