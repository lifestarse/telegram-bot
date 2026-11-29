"""ИИ-помощник админки: что он знает о настройках, чего не видит, и как разбирается ответ. В сеть не ходит."""
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
KEY = "AIzaSECRETSECRETSECRETSECRETSECRET00000"


@unittest.skipUnless(importlib.util.find_spec("flask"), "админка (flask) в этом окружении не установлена")
class SettingsHelperTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "admin"))
        from flask import Flask
        import ext_admin  # noqa: F401 — все разделы подключаются до регистрации
        from botadmin import core, helper
        self.helper = helper
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = pathlib.Path(tmp.name)
        self.env = {"GEMINI_API_KEY_1": KEY, "USERBOT_PHONE": "+79990001122", "TG_API_HASH": "hashhash",
                    "HTTPS_PROXY": "http://proxy.local:1", "USERBOT_CHANCE": "0.4", "USERBOT_GROUP": "-1001"}
        (self.data / "style_lit.json").write_text(json.dumps({"moderate": True, "mod_cmd": "Мут"}), encoding="utf-8")
        (self.data / "rules_lit.json").write_text(json.dumps([{"text": "не материться"}]), encoding="utf-8")
        self.sent = []
        self.reply = {"ok": True, "text": "Ставьте 5%.\nССЫЛКИ: USERBOT_CHANCE, s-chats, USERBOT_NOPE, s-power", "model": "m"}

        def run(name, payload):
            self.sent.append((name, payload))
            return dict(self.reply)
        self.real_run = helper._run
        self.name = "x"
        for k, v in {"_instance": lambda token: self.name, "_data": lambda n: self.data, "_dir": lambda n: self.data,
                     "_env_read": lambda n: dict(self.env), "_running": lambda n: True, "_run": run,
                     "PAGE": ROOT / "admin/ext_admin.html",
                     "_chosen_chats": lambda n, e: [{"id": "-1001", "username": "lit", "title": "Лит\nбитва"}]}.items():
            old = getattr(helper, k)
            setattr(helper, k, v)
            self.addCleanup(setattr, helper, k, old)
        helper._asked.clear()
        helper._busy.clear()
        helper._page_cache.update(mtime=None, data=[])
        app = Flask("t")
        app.register_blueprint(core.bp)
        self.c = app.test_client()

    def ask(self, **body):
        return self.c.post("/ext/t/api/helper", json=body)

    def test_answer_and_links(self):
        d = self.ask(q="как реже?").get_json()
        self.assertEqual(d["answer"], "Ставьте 5%.")
        self.assertEqual([x.get("key") or x["section"] for x in d["links"]], ["USERBOT_CHANCE", "s-chats", "s-power"],
                         "только то, что есть на странице")
        self.name = self.helper.MAIN
        d = self.ask(q="как реже?").get_json()
        self.assertEqual([x.get("key") or x["section"] for x in d["links"]], ["USERBOT_CHANCE"],
                         "у основного бота разделов входа и чатов на странице нет")

    def test_knows_settings_but_not_secrets(self):
        self.ask(q="что у меня?")
        system = self.sent[0][1]["system"]
        self.assertIn("сейчас 40% (обычно 5%)", system)
        for key in self.helper._SET:
            self.assertIn(key, system)
        self.assertIn("команда модерации Мут", system)
        self.assertIn("не материться", system)
        self.assertIn("«Лит битва»", system, "название чата — одной строкой")
        self.assertIn("s-wipe", system)
        self.assertIn("вкладка «Чаты»", system)
        for secret in (KEY, KEY[:10], "+79990001122", "hashhash", "proxy.local"):
            self.assertNotIn(secret, system)
        self.assertLess(len(system), 42000, "влезает в минутный лимит Gemma")

    def test_input_checks(self):
        self.assertEqual(self.c.post("/ext/t/api/helper", data="q=1").status_code, 400)
        self.assertEqual(self.c.post("/ext/t/api/helper", json=["q"]).status_code, 400)
        self.assertEqual(self.ask(q=" ").status_code, 400)
        self.assertEqual(self.ask(q="а" * 1001).status_code, 400)
        self.env.pop("GEMINI_API_KEY_1")
        self.assertIn("ключ", self.ask(q="вопрос").get_json()["error"])
        self.assertEqual(self.sent, [])

    def test_history(self):
        past = [{"role": "model", "text": "хвост"}, {"role": "user", "text": "а" * 5000}, "мусор", {"role": "model", "text": "б"}]
        self.ask(q="ещё", history=past)
        turns = self.sent[0][1]["turns"]
        self.assertEqual([t["role"] for t in turns], ["user", "model", "user"])
        self.assertEqual(len(turns[0]["text"]), 1500)
        self.assertEqual(turns[-1]["text"], "ещё")
        self.ask(q="ещё", history=[{"role": r, "text": "т"} for r in ("user", "model") * 10])
        self.assertEqual(len(self.sent[1][1]["turns"]), 7)

    def test_limits_and_errors(self):
        self.helper._busy.add("x")
        self.assertEqual(self.ask(q="вопрос").status_code, 429)
        self.helper._busy.clear()
        self.reply = {"ok": False, "error": "timeout"}
        r = self.ask(q="вопрос")
        self.assertEqual(r.status_code, 400)
        self.assertIn("вовремя", r.get_json()["error"])
        self.assertFalse(self.helper._busy, "после сбоя не заперто")
        self.reply = {"ok": True, "text": "да"}
        for _ in range(self.helper.PER_HOUR - 1):
            self.assertEqual(self.ask(q="вопрос").status_code, 200)
        self.assertEqual(self.ask(q="вопрос").status_code, 429)

    def test_process_gets_this_bots_env_only(self):
        seen = []

        def fake(cmd, **kw):
            seen.append(kw)
            return SimpleNamespace(stdout=b"noise\n" + json.dumps({"ok": True, "text": "да\u2028да"}).encode() + b"\n", stderr=b"")
        old = subprocess.run
        self.helper.subprocess.run = fake
        self.addCleanup(setattr, self.helper.subprocess, "run", old)
        self.assertEqual(self.real_run("x", {})["text"], "да\u2028да")
        self.assertEqual(seen[0]["env"]["BOT_ENV_FILE"], str(self.data / "env"))
        self.real_run(self.helper.MAIN, {})
        self.assertNotIn("BOT_ENV_FILE", seen[1]["env"])
        self.assertFalse([k for k in seen[0]["env"] if "KEY" in k], "ключи процесс читает сам, в его окружении их нет")

    def test_links_in_any_form(self):
        for tail in ("ССЫЛКИ: USERBOT_CHANCE, s-chats", "ССЫЛКИ:\nUSERBOT_CHANCE, s-chats", "**ССЫЛКИ:**\n- USERBOT_CHANCE\n- s-chats",
                     "`ССЫЛКИ: USERBOT_CHANCE, s-chats`"):
            text, links = self.helper._split_links("Ставьте 5%.\n" + tail, "x")
            self.assertEqual(text, "Ставьте 5%.", tail)
            self.assertEqual(len(links), 2, tail)
        text, links = self.helper._split_links("Ставьте 5%. ССЫЛКИ: USERBOT_CHANCE", "x")
        self.assertEqual((text, len(links)), ("Ставьте 5%.", 1))
        text, _ = self.helper._split_links("ССЫЛКИ: s-chats\nИ ещё: выключите паузу.", "x")
        self.assertEqual(text, "И ещё: выключите паузу.")
        self.assertEqual(self.helper._split_links("Ссылки на каналы бот не шлёт.", "x"), ("Ссылки на каналы бот не шлёт.", []))
        for prose in ("Чтобы бот не слал ссылки: откройте вкладку «Чаты» и снимите «YouTube».",
                      "- Мат: выключен.\n- Ссылки: бот шлёт только YouTube.\n- Паузы: 30."):
            self.assertEqual(self.helper._split_links(prose, "x"), (prose, []))
        for tail in ("ССЫЛКИ:\n1. USERBOT_CHANCE\n2. s-chats", "ССЫЛКИ:\n- USERBOT_CHANCE — Как часто\n- s-chats — Чаты",
                     "«ССЫЛКИ: USERBOT_CHANCE, s-chats»", "[ССЫЛКИ: USERBOT_CHANCE, s-chats]"):
            text, links = self.helper._split_links("Чат Straße.\n" + tail, "x")
            self.assertEqual((text, len(links)), ("Чат Straße.", 2), tail)
        self.assertEqual(self.helper._split_links("Не знаю.\nССЫЛКИ: нет", "x"), ("Не знаю.", []))

    def test_huge_or_strange_answer(self):
        import time
        started = time.time()
        self.helper._split_links("а" + "\n" * 60000 + "б", "x")
        self.helper._split_links("ССЫЛКИ:" + "- \n" * 6000 + "б", "x")
        self.assertLess(time.time() - started, 2)
        self.reply = {"ok": True, "text": "а" * 90000}
        self.assertLess(len(self.ask(q="вопрос").get_json()["answer"]), 6100)

    def test_big_numbers_as_on_page(self):
        self.assertEqual(self.helper._value("USERBOT_DIP_SCALE", "int", "1000000"), "1000000")
        self.assertEqual(self.helper._value("USERBOT_CHANCE", "pct", "0.055"), "5.5%")

    def test_ids_on_page_are_unique(self):
        import re
        html = (ROOT / "admin/ext_admin.html").read_text(encoding="utf-8")
        ids = re.findall(r'\sid="([^"]+)"', html[:html.index("<script>")])
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])

    def test_registered_everywhere(self):
        html = (ROOT / "admin/ext_admin.html").read_text(encoding="utf-8")
        self.assertIn("'joke', 'helper']", html)
        self.assertIn("['help', 'ИИ-помощник', ['s-help']]", html)
        self.assertIn('"helper"', (ROOT / "admin/botadmin/userbot/status.py").read_text(encoding="utf-8"))
        self.assertIn('"helper"', (ROOT / "admin/ext_admin.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
