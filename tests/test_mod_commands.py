"""Команды модератора, которые выясняет и сохраняет модель: set_moderation, выбор команды, строка наказания."""
import json
import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from google.genai import types

import tests  # noqa: F401 — окружение до импорта бота
from tests.support import serve_group_parts, serve_group_tree
import userbot as u

PARTS = {"_phrases", "_actions", "mod", "mod_save", "mod_command_for", "mod_note", "set_moderation", "mod_punish"}


class FakeClient:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_message(self, entity, text, reply_to=None, parse_mode=None):
        self.sent.append((entity, text, reply_to))
        return SimpleNamespace(id=1000 + len(self.sent))


class ModerationCommandsTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        serve_group_tree()   # разобрать userbot.py заранее, а не внутри цикла событий первого теста

    def chat(self, style: dict) -> dict:
        """Кусок serve_group для чата с такими настройками (они же лежат в его style-файле)."""
        folder = Path(tempfile.mkdtemp(dir=u.DATA))
        style_file = folder / "style_test.json"
        style_file.write_text(json.dumps(style, ensure_ascii=False), encoding="utf-8")
        ns = dict(vars(u))
        ns.update(style=dict(style), style_file=style_file, title="Тестовый чат", by_name="Админ", c=FakeClient(),
                  entity="chat", record_sent=lambda m, text: None, mod_last={}, mod_times=deque(),
                  modlog_file=folder / "modlog.json")
        return serve_group_parts(PARTS, ns)

    def saved(self, ns) -> dict:
        return json.loads(ns["style_file"].read_text(encoding="utf-8"))

    async def learn(self, ns):
        return await ns["set_moderation"](
            commands={"warn": "+варн", "бан": "!бан {причина}\nлишняя строка", "kick": "кик"},
            actions={"spam": "ban", "porn": "бан", "insult": "default", "nope": "ban"})

    async def test_new_chat_uses_general_command(self):
        ns = self.chat({"moderate": True})
        self.assertEqual((ns["mod"]["phrases"], ns["mod"]["actions"]), ({}, {}))
        self.assertIn("ещё не сохранены", ns["mod_note"]())
        self.assertEqual(ns["mod_command_for"]("spam"), "Варн")

    async def test_learned_commands_are_saved(self):
        ns = self.chat({"moderate": True, "other_key": 1})
        reply = await self.learn(ns)
        mod = ns["mod"]
        self.assertTrue(mod["on"], "без enabled включённость не меняется")
        self.assertEqual(mod["phrases"], {"warn": "+варн", "ban": "!бан {причина}"})
        self.assertEqual(mod["actions"], {"spam": "ban", "porn": "ban"})
        self.assertIn("Модерация включена", reply)
        self.assertIn("спам, флуд, реклама — «!бан {причина}»", reply)
        saved = self.saved(ns)
        self.assertEqual((saved["mod_phrases"], saved["mod_actions"]), (mod["phrases"], mod["actions"]))
        self.assertEqual(saved["other_key"], 1, "чужие настройки чата не должны пропасть")

    async def test_default_resets_action(self):
        ns = self.chat({"moderate": True})
        await self.learn(ns)
        await ns["set_moderation"](actions={"spam": "default"})
        self.assertEqual(ns["mod"]["actions"], {"porn": "ban"})
        self.assertEqual(ns["mod_command_for"]("spam"), "+варн")

    async def test_disable_keeps_commands_and_restart_restores(self):
        ns = self.chat({"moderate": True})
        await self.learn(ns)
        self.assertIn("Модерация выключена", await ns["set_moderation"](enabled=False))
        self.assertEqual(ns["mod"]["phrases"]["warn"], "+варн")
        again = self.chat(self.saved(ns))["mod"]
        self.assertEqual((again["on"], again["phrases"], again["actions"]),
                         (False, ns["mod"]["phrases"], ns["mod"]["actions"]))

    async def test_broken_saved_values_are_dropped(self):
        mod = self.chat({"moderate": True, "mod_phrases": {"warn": "  ", "ban": "Бан!", "kick": "Кик"},
                         "mod_actions": {"spam": "kick", "porn": "ban", "nope": "ban"}})["mod"]
        self.assertEqual((mod["phrases"], mod["actions"]), ({"ban": "Бан!"}, {"porn": "ban"}))

    async def test_general_command(self):
        ns = self.chat({"moderate": True, "mod_cmd": "Пред"})
        self.assertEqual(ns["mod_command_for"]("insult"), "Пред")
        await ns["set_moderation"](command="мут")
        self.assertEqual(ns["mod_command_for"]("insult"), "Мут")
        await ns["set_moderation"](commands={"mute": "!мут 1ч"})
        self.assertEqual(ns["mod_command_for"]("insult"), "!мут 1ч", "общая «Мут» берёт выученную фразу мута")
        await ns["set_moderation"](command="расстрел", commands="Варн", actions=["spam"], rules="  ")
        self.assertEqual(ns["mod"]["cmd"], "Мут", "мусор в параметрах ничего не меняет")

    async def test_note_lists_commands(self):
        ns = self.chat({"moderate": True})
        await self.learn(ns)
        note = ns["mod_note"]()
        for part in ("варн — «+варн»", "мут — не выяснена (у Iris «Мут 1 час»)", "бан — «!бан {причина}»",
                     "спам, флуд, реклама — бан"):
            self.assertIn(part, note)

    async def test_punish_writes_learned_command(self):
        ns = self.chat({"moderate": True})
        await self.learn(ns)
        cases = [("Спам", "!бан Спам"), ("Откровенное видео", "!бан Откровенное видео"),
                 ("Оскорбления", "+варн\nОскорбления"), ("Угрозы", "+варн\nУгрозы")]
        for n, (reason, line) in enumerate(cases):
            with self.subTest(reason):
                await ns["mod_punish"]({"id": 100 + n, "sender_id": 7, "name": "Нарушитель"}, reason, 0.95, "текст")
                self.assertEqual(ns["c"].sent[-1], ("chat", line, 100 + n))
        log = json.loads(ns["modlog_file"].read_text())
        self.assertEqual([e["cmd"] for e in log], ["!бан {причина}", "!бан {причина}", "+варн", "+варн"])
        self.assertIn(7, ns["mod_last"])

    async def test_punish_without_learned_commands(self):
        ns = self.chat({"moderate": True})
        await ns["mod_punish"]({"id": 5, "sender_id": 7, "name": "Нарушитель"}, "Спам", 0.9, "реклама")
        self.assertEqual(ns["c"].sent, [("chat", "Варн\nСпам", 5)])

    def test_tool_declaration(self):
        decl = u.CHAT_TOOL_DECL["set_moderation"]
        fd = types.FunctionDeclaration.model_validate(decl)
        types.Tool(function_declarations=[fd])   # SDK принимает объявление целиком
        props = decl["parameters"]["properties"]
        self.assertEqual(decl["parameters"]["required"], [], "enabled необязателен: можно менять только команды")
        self.assertEqual(set(props["commands"]["properties"]), set(u.MOD_ACTIONS))
        self.assertEqual(set(props["actions"]["properties"]), set(u.MOD_KINDS), "виды нарушений разошлись с MOD_KINDS")
        for kind in u.MOD_KINDS:
            self.assertEqual(set(props["actions"]["properties"][kind]["enum"]), set(u.MOD_ACTIONS) | {"default"})

    def test_reasons_map_to_known_kinds(self):
        self.assertLessEqual(set(u.MOD_REASON_KIND.values()), set(u.MOD_KINDS))


if __name__ == "__main__":
    unittest.main()
