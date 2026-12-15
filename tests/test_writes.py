"""Общие файлы настроек (.env, style_/rules_*.json) пишутся атомарно, под межпроцессной блокировкой, и битый файл
никогда не затирается пустым значением по умолчанию. В сеть не ходит."""
import importlib.util
import json
import multiprocessing
import os
import pathlib
import stat
import sys
import tempfile
import unittest

import tests  # noqa: F401 — окружение до импорта бота
from tests.support import moderation_chat
import safefile

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _adder(path: str, start: int, n: int) -> None:
    for i in range(start, start + n):
        safefile.update_json(path, lambda d, i=i: d.update({str(i): i}), {})


class SafeFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    def test_write_keeps_mode_and_leaves_no_temp(self):
        f = self.dir / "env"
        f.write_text("A=1\n")
        os.chmod(f, 0o600)
        safefile.write_text(f, "A=2\n")
        self.assertEqual(f.read_text(), "A=2\n")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, "права прежнего файла сохраняются")
        safefile.write_text(self.dir / "new.env", "B=1\n", mode=0o600)
        self.assertEqual(stat.S_IMODE((self.dir / "new.env").stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.name.endswith(".tmp")), [])

    def test_unreadable_file_is_never_overwritten(self):
        f = self.dir / "style_x.json"
        f.write_text('{"obey": [1], "lore": "книга"')   # оборванная запись
        with self.assertRaises(safefile.ReadError):
            safefile.update_json(f, lambda st: st.update(moderate=True), {})
        self.assertEqual(f.read_text(), '{"obey": [1], "lore": "книга"', "битый файл остался как был")
        f.write_text("[1, 2]")
        with self.assertRaises(safefile.ReadError):
            safefile.update_json(f, lambda st: st.update(moderate=True), {})
        self.assertEqual(f.read_text(), "[1, 2]", "не тот тип — тоже не трогаем")

    def test_missing_or_empty_file_starts_from_default(self):
        f = self.dir / "style_y.json"
        safefile.update_json(f, lambda st: st.update(a=1), {})
        self.assertEqual(json.loads(f.read_text()), {"a": 1})
        f.write_text("")
        safefile.update_json(f, lambda st: st.update(b=2), {})
        self.assertEqual(json.loads(f.read_text()), {"b": 2})

    def test_skip_writes_nothing(self):
        f = self.dir / "rules.json"
        f.write_text("[]")
        before = f.stat().st_mtime_ns
        self.assertIs(safefile.update_json(f, lambda r: safefile.SKIP, []), safefile.SKIP)
        self.assertEqual(f.stat().st_mtime_ns, before)

    def test_nested_lock_does_not_deadlock(self):
        f = self.dir / "e"
        f.write_text("")
        with safefile.locked(f):
            with safefile.locked(f):
                safefile.write_text(f, "ok")
        self.assertEqual(f.read_text(), "ok")

    def test_parallel_processes_lose_nothing(self):
        f = self.dir / "style_z.json"
        f.write_text(json.dumps({"obey": [5]}))
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=_adder, args=(str(f), k * 100, 40)) for k in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
            self.assertEqual(p.exitcode, 0)
        got = json.loads(f.read_text())
        self.assertEqual(len(got), 1 + 4 * 40, "ни одна правка не потерялась")
        self.assertEqual(got["obey"], [5])


class UserbotWritesTest(unittest.TestCase):
    def test_mod_save_keeps_other_settings(self):
        ns = moderation_chat({"obey": [7], "lore": "книга", "moderate": False}, {"_phrases", "_actions", "mod", "mod_save"})
        ns["mod"]["on"] = True
        ns["mod_save"]()
        st = json.loads(ns["style_file"].read_text(encoding="utf-8"))
        self.assertTrue(st["moderate"])
        self.assertEqual((st["obey"], st["lore"]), ([7], "книга"))

    def test_mod_save_does_not_wipe_unreadable_style(self):
        ns = moderation_chat({"obey": [7]}, {"_phrases", "_actions", "mod", "mod_save"})
        broken = '{"obey": [7], "lore": "кни'
        ns["style_file"].write_text(broken, encoding="utf-8")
        with self.assertLogs("userbot", "WARNING"):
            ns["mod_save"]()
        self.assertEqual(ns["style_file"].read_text(encoding="utf-8"), broken)

    def test_rule_add_does_not_wipe_unreadable_rules(self):
        import userbot as u
        f = u.DATA / "rules_writes_test.json"
        f.write_text('[{"text": "не мат', encoding="utf-8")
        self.addCleanup(f.unlink, True)
        with self.assertLogs("userbot", "WARNING"):
            self.assertFalse(u.rules_add("writes_test", "новое правило", "кто-то"))
        self.assertEqual(f.read_text(encoding="utf-8"), '[{"text": "не мат')
        f.write_text('[{"text": "старое"}]', encoding="utf-8")
        self.assertTrue(u.rules_add("writes_test", "новое правило", "кто-то"))
        self.assertEqual([r["text"] for r in json.loads(f.read_text(encoding="utf-8"))], ["старое", "новое правило"])


@unittest.skipUnless(importlib.util.find_spec("flask"), "админка (flask) в этом окружении не установлена")
class AdminWritesTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "admin"))
        self.addCleanup(sys.path.remove, str(ROOT / "admin"))
        from flask import Flask
        import ext_admin  # noqa: F401 — все разделы подключаются до регистрации
        from botadmin import core, settings
        self.core, self.settings = core, settings
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.env_file = self.dir / "env"
        self.env_file.write_text("# пояснение\nA=1\nB=2\n")
        os.chmod(self.env_file, 0o600)
        patches = {core: {"_env_file": lambda n: self.env_file},
                   settings: {"_instance": lambda t: "x", "_data": lambda n: self.dir, "_restart_if_running": lambda n: None,
                              "_chosen_chats": lambda n, e: [{"id": "-1001", "username": "lit", "title": "Лит"}]}}
        for mod, items in patches.items():
            for k, v in items.items():
                old = getattr(mod, k)
                setattr(mod, k, v)
                self.addCleanup(setattr, mod, k, old)
        app = Flask("t")
        app.register_blueprint(core.bp)
        self.c = app.test_client()

    def test_env_write_keeps_concurrent_change(self):
        env = self.core._env_read("x")
        self.env_file.write_text(self.env_file.read_text() + "GEMINI_API_KEY_3=new\n")   # другой процесс добавил ключ
        env["A"] = "5"
        env.pop("B")
        self.core._env_write("x", env)
        self.assertEqual(self.env_file.read_text(), "# пояснение\nA=5\nGEMINI_API_KEY_3=new\n")
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)

    def test_unreadable_style_is_not_overwritten(self):
        f = self.dir / "style_lit.json"
        broken = '{"obey": [1], "lore": "к'
        f.write_text(broken)
        r = self.c.post("/ext/t/api/listen", json={"chat": "lit", "id": "123"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(f.read_text(), broken)
        r = self.c.post("/ext/t/api/chat_bot", json={"chat": "lit", "id": "55", "on": True})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(f.read_text(), broken)

    def test_listen_keeps_other_settings(self):
        f = self.dir / "style_lit.json"
        f.write_text(json.dumps({"obey": [1], "lore": "книга"}))
        r = self.c.post("/ext/t/api/listen", json={"chat": "lit", "id": "123"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(json.loads(f.read_text()), {"obey": [1], "lore": "книга", "listen": [123]})


if __name__ == "__main__":
    unittest.main()
