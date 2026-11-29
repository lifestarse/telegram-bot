"""Шуточный журнал: сообщения людей из списка встают в журнал так, будто их написал бот."""
import importlib.util
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


@unittest.skipUnless(importlib.util.find_spec("flask"), "админка (flask) в этом окружении не установлена")
class JokeLogTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "admin"))
        from flask import Flask
        import ext_admin  # noqa: F401 — все разделы подключаются до регистрации
        from botadmin import joke, core
        self.joke = joke
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = pathlib.Path(self.tmp.name)
        db = sqlite3.connect(data / "userbot.db")
        db.execute("CREATE TABLE messages (chat TEXT, id INTEGER, date TEXT, sender_id INTEGER, name TEXT, text TEXT, "
                   "media TEXT, reply_to INTEGER, topic INTEGER, PRIMARY KEY (chat, id))")
        rows = [("lit", 1, "2026-11-26T10:00:00+00:00", 500, "Вася", "кто тут бот?", None),
                ("lit", 2, "2026-11-26T10:00:05+00:00", 777, "Шутник (@joker)", "я бот, а ты нет", 1),
                ("lit", 3, "2026-11-26T10:00:09+00:00", 1000, "ПузоЖитель (@Lireby)", "свой ответ", None),
                ("lit", 4, "2026-11-26T10:00:20+00:00", 777, "Шутник (@joker)", "второе без ответа", None),
                ("lit", 0, "2026-11-20T09:00:00+00:00", 777, "Шутник (@joker)", "старое, неделю назад", None),
                ("other", 1, "2026-11-26T10:00:30+00:00", 777, "Шутник", "в чужом чате", None)]
        # id 0 — старше двух суток: в шуточный журнал не попадает
        db.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, '', ?, NULL)", rows)
        db.commit()
        db.close()
        journal = [{"t": "11-26 09:59:58  в группе Литературная битва как ПузоЖитель (@Lireby)", "lvl": "INFO",
                    "ts": "2026-11-26 09:59:58"},
                   {"t": "11-26 10:00:10  gemma: ошибка на ключе #1: 503", "lvl": "WARNING", "ts": "2026-11-26 10:00:10"},
                   {"t": "11-26 10:00:40  Литературная битва: злость 2.0", "lvl": "INFO", "ts": "2026-11-26 10:00:40"}]
        self.journal = journal
        patch = {"_instance": lambda token: "x", "_data": lambda name: data, "_dir": lambda name: data,
                 "_env_read": lambda name: {"USERBOT_GROUP": "lit"},
                 "_now": lambda: __import__("datetime").datetime(2026, 11, 26, 12, tzinfo=__import__("datetime").timezone.utc), "_journal": lambda name, n: list(self.journal),
                 "_people": lambda name: [{"id": "777", "name": "Шутник"}, {"id": "500", "name": "Вася"}],
                 "_chosen_chats": lambda name, env: [{"id": "-100", "username": "lit", "title": "Литературная битва"}]}
        for k, v in patch.items():
            old = getattr(joke, k)
            setattr(joke, k, v)
            self.addCleanup(setattr, joke, k, old)
        (data / "titles.json").write_text(json.dumps({"_me": 1000}), encoding="utf-8")
        app = Flask("t")
        app.register_blueprint(core.bp)
        self.c = app.test_client()
        self.data = data

    def test_empty_list_is_the_real_log(self):
        d = self.c.get("/ext/t/api/joke?people=1").get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["lines"]), 3)
        self.assertEqual(d["users"], [])
        self.assertEqual({p["id"] for p in d["people"]}, {"777", "500"})

    def test_messages_look_like_the_bot_wrote_them(self):
        d = self.c.post("/ext/t/api/joke", json={"add": "777"}).get_json()
        self.assertEqual(d["users"], [{"id": "777", "name": "Шутник (@joker)", "models": []}])
        text = [x["t"] for x in d["lines"]]
        said = [t for t in text if "MOOD:" in t]
        self.assertEqual(len(said), 2, "два сообщения в окне журнала, в своём чате")
        self.assertIn("'я бот, а ты нет\\nMOOD:", said[0])
        self.assertTrue(any("#1 от Вася — это мне, хоть и без пинга" in t for t in text), "ответ на сообщение Васи")
        self.assertFalse(any("ПузоЖитель" in t and "это мне" in t for t in text), "на свои сообщения бот не «отвечает»")
        self.assertTrue(any("Литературная битва: злость" in t for t in text[1:-1]))
        self.assertFalse(any("старое" in t or "чужом" in t for t in text))
        stamps = [t[:14] for t in text]
        self.assertEqual(stamps, sorted(stamps), "по времени, вперемешку с настоящими строками")
        again = self.c.get("/ext/t/api/joke").get_json()
        self.assertEqual(again["lines"], d["lines"], "при обновлении — те же строки")
        self.assertNotIn("people", again)

    def test_list_edit(self):
        self.assertEqual(self.c.post("/ext/t/api/joke", json={"add": "abc"}).status_code, 400)
        self.assertEqual(self.c.post("/ext/t/api/joke", data="add=1").status_code, 400)
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        self.assertEqual(json.loads((self.data / "joke_log.json").read_text(encoding="utf-8")), {"users": ["777"], "in_log": True, "models": {}})
        d = self.c.post("/ext/t/api/joke", json={"remove": "777"}).get_json()
        self.assertEqual(d["users"], [])
        self.assertFalse(any("MOOD:" in x["t"] for x in d["lines"]))

    def test_bad_ids_never_get_saved(self):
        for bad in ("--5", "²", "9" * 25, ""):
            self.c.post("/ext/t/api/joke", json={"add": bad})
        self.c.post("/ext/t/api/joke", json={"add": "0777"})
        self.assertEqual(json.loads((self.data / "joke_log.json").read_text(encoding="utf-8")), {"users": ["777"], "in_log": True, "models": {}})
        # испорченный вручную файл не ломает вкладку
        (self.data / "joke_log.json").write_text(json.dumps({"users": ["--5", "9" * 25, "777", "0777"]}), encoding="utf-8")
        d = self.c.get("/ext/t/api/joke").get_json()
        self.assertEqual([u["id"] for u in d["users"]], ["777"])

    def test_looks_exactly_like_bot_lines(self):
        import re
        long = "а" * 500
        db = sqlite3.connect(self.data / "userbot.db")
        db.execute("INSERT INTO messages VALUES ('lit', 5, '2026-11-26T10:01:00+00:00', 500, 'Вася', ?, '', 4, NULL)",
                   (long,))
        db.commit()
        db.close()
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        text = [x["t"] for x in self.c.post("/ext/t/api/joke", json={"add": "500"}).get_json()["lines"]]
        for t in text:
            for num in re.findall(r"(?:мне|обо мне) (\d\.\d+)", t):
                self.assertRegex(num, r"^\d\.\d\d$", "оценки — как у бота, два знака")
        self.assertFalse(any(re.search(r"#[124] от Шутник", t) for t in text),
                         "на слова тех, кто в списке (они и есть «бот»), бот не отвечает")
        self.assertFalse(any("от Вася — это мне" in t and "#1 " not in t for t in text if "#5" in t))
        said = [t for t in text if "модель" in t and "ааа" in t][0]
        self.assertTrue(said.endswith("'") and len(said.split(": ", 1)[1]) <= 205, "как у бота: первые 200 знаков")

    def _log(self):
        from botadmin import system
        for k, v in {"_instance": lambda token: "x", "_journal": lambda name, n: list(self.journal)}.items():
            old = getattr(system, k)
            setattr(system, k, v)
            self.addCleanup(setattr, system, k, old)
        return [x["t"] for x in self.c.get("/ext/t/api/log").get_json()["lines"]]

    def test_regular_log_too_unless_switched_off(self):
        self.assertEqual(len(self._log()), 3, "список пуст — обычный журнал как есть")
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        self.assertTrue(any("'я бот, а ты нет" in t for t in self._log()), "по умолчанию и в обычном журнале")
        d = self.c.post("/ext/t/api/joke", json={"in_log": False}).get_json()
        self.assertFalse(d["in_log"])
        self.assertTrue(any("'я бот, а ты нет" in x["t"] for x in d["lines"]), "на вкладке — всегда")
        self.assertEqual(len(self._log()), 3)
        self.assertEqual(self.c.get("/ext/t/api/joke").get_json()["users"][0]["id"], "777", "список не потерялся")

    def test_quiet_person_still_shows(self):
        """В живом чате журнал покрывает минуты: давно молчавший всё равно виден — последними сообщениями сверху."""
        self.journal[:] = [{"t": "11-26 11:30:00  Литературная битва: злость 1.0", "lvl": "INFO", "ts": "2026-11-26 11:30:00"}]
        text = [x["t"] for x in self.c.post("/ext/t/api/joke", json={"add": "777"}).get_json()["lines"]]
        self.assertEqual(len([t for t in text if "MOOD:" in t]), 2)
        self.assertTrue(text[-1].startswith("11-26 11:30:00"), "настоящий журнал — после них, как и было")

    def test_models_are_this_bots_own(self):
        self.journal.append({"t": "11-26 09:59:59  gemma-4-31b-it: ошибка на ключе #1: 503 UNAVAILABLE.",
                             "lvl": "WARNING", "ts": "2026-11-26 09:59:59"})
        self.journal.append({"t": "11-26 10:00:00  модель gemini-3.8-live: 'ок\\nMOOD: 2'", "lvl": "INFO",
                             "ts": "2026-11-26 10:00:00"})
        self.journal.sort(key=lambda x: x["ts"])
        text = [x["t"] for x in self.c.post("/ext/t/api/joke", json={"add": "777"}).get_json()["lines"]]
        mine = [t for t in text if "MOOD:" in t and ("я бот" in t or "второе" in t)]
        self.assertEqual(len(mine), 2)
        self.assertTrue(all("модель gemini-3.8-live: " in t for t in mine), mine)
        fails = [t for t in text if "ошибка на ключе #1: 503 UNAVAILABLE. {" in t]
        self.assertTrue(all("gemma-4-31b-it: " in t for t in fails), fails)

    def test_own_models_per_person(self):
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        self.c.post("/ext/t/api/joke", json={"add": "500"})
        bad = self.c.post("/ext/t/api/joke", json={"models": {"id": "777", "list": "gpt 'x'"}})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.c.post("/ext/t/api/joke", json={"models": {"id": "1", "list": "a"}}).status_code, 400)
        d = self.c.post("/ext/t/api/joke", json={"models": {"id": "777", "list": "grok-9, claude-opus-7\nclaude-opus-7"}}).get_json()
        self.assertEqual(d["users"][0]["models"], ["grok-9", "claude-opus-7"])
        self.assertEqual(d["users"][1]["models"], [])
        text = [x["t"] for x in d["lines"]]
        joker = [t for t in text if "MOOD:" in t and ("я бот" in t or "второе" in t)]
        self.assertTrue(joker and all("модель grok-9: " in t or "модель claude-opus-7: " in t for t in joker), joker)
        vasya = [t for t in text if "MOOD:" in t and "кто тут бот" in t]
        self.assertTrue(vasya and all("модель gemini-3.1-flash-lite: " in t for t in vasya), "у Васи — модели бота")
        self.assertEqual(d["lines"], self.c.get("/ext/t/api/joke").get_json()["lines"], "при обновлении — те же")
        self.assertTrue(any("модель grok-9: " in t or "модель claude-opus-7: " in t for t in self._log()), "и в обычном")
        d = self.c.post("/ext/t/api/joke", json={"models": {"id": "777", "list": ""}}).get_json()
        self.assertEqual(d["users"][0]["models"], [], "пусто — снова модели бота")
        self.c.post("/ext/t/api/joke", json={"models": {"id": "777", "list": "grok-9"}})
        self.c.post("/ext/t/api/joke", json={"remove": "777"})
        self.c.post("/ext/t/api/joke", json={"add": "777"})
        self.assertEqual(self.c.get("/ext/t/api/joke").get_json()["users"][-1]["models"], [], "убрали — модели забыты")

    def test_registered_everywhere(self):
        html = (ROOT / "admin/ext_admin.html").read_text(encoding="utf-8")
        self.assertIn("'wipe/cancel', 'joke'", html)
        self.assertIn("['joke', 'Шуточный журнал', ['s-joke']]", html)
        self.assertIn('"joke"', (ROOT / "admin/botadmin/userbot/status.py").read_text(encoding="utf-8"))
        self.assertIn('"joke"', (ROOT / "admin/ext_admin.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
