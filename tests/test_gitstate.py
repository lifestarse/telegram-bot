"""Правки из админки LONA лежат в state/, а файлы из git остаются умолчаниями и не «грязнят» рабочую копию."""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import tests  # noqa: F401 — окружение до импорта бота
import config
import gemini_client as g
import mcp_hub
import overrides
import tools

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TmpBot(unittest.TestCase):
    """Папка бота во временной директории: overrides.ROOT и STATE_DIR смотрят туда."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        for name, val in (("ROOT", self.root), ("STATE_DIR", self.state)):
            p = mock.patch.object(overrides, name, val)
            p.start()
            self.addCleanup(p.stop)

    def put(self, rel: str, text: str) -> pathlib.Path:
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        return f


class OverridesTest(TmpBot):
    def test_default_until_override_appears(self):
        f = self.put("prompt.md", "из git")
        self.assertEqual(overrides.path(f), f)
        o = overrides.write(f, "из админки")
        self.assertEqual(o, self.state / "prompt.md")
        self.assertEqual(overrides.path(f), o)
        self.assertEqual(f.read_text(encoding="utf-8"), "из git", "файл из git не трогаем")
        self.assertFalse(list(self.state.glob("*.tmp")), "временный файл после записи не остаётся")

    def test_nested_path_kept(self):
        f = self.put("tool_docs/web_search.md", "x")
        self.assertEqual(overrides.override_path(f), self.state / "tool_docs" / "web_search.md")

    def test_file_outside_bot_dir_goes_by_name(self):
        with tempfile.TemporaryDirectory() as other:
            f = pathlib.Path(other) / "custom_prompt.md"
            self.assertEqual(overrides.override_path(f), self.state / "custom_prompt.md")


class PromptTest(TmpBot):
    def setUp(self):
        super().setUp()
        self.default = self.put("prompt.md", "промпт из git")
        self.sec = self.put("secretary_prompt.md", "секретарь из git")
        for name, val in (("PROMPT_FILE", self.default), ("SECRETARY_PROMPT_FILE", self.sec)):
            p = mock.patch.object(config, name, val)
            p.start()
            self.addCleanup(p.stop)

    def test_load_prompt_prefers_override(self):
        self.assertEqual(config.load_prompt(), "промпт из git")
        overrides.write(self.default, "промпт из админки\n")
        self.assertEqual(config.load_prompt(), "промпт из админки")

    def test_secretary_prompt_prefers_override(self):
        self.assertEqual(config.load_secretary_prompt(), "секретарь из git")
        overrides.write(self.sec, "секретарь из админки")
        self.assertEqual(config.load_secretary_prompt(), "секретарь из админки")

    def test_auto_reload_when_override_created_and_removed(self):
        """Первая правка создаёт state/prompt.md — бот обязан заметить смену файла, даже без смены mtime."""
        st = self.default.stat()
        with mock.patch.object(g, "_prompt_mtime", [0.0]), mock.patch.object(g, "reload_prompt") as reload, \
                mock.patch.object(g.tools, "TOOLS_MODE", "native"):
            g._prompt_fresh()
            reload.assert_not_called()
            o = overrides.write(self.default, "новый")
            os.utime(o, ns=(st.st_atime_ns, st.st_mtime_ns))   # тот же mtime, но другой файл
            g._prompt_fresh()
            self.assertEqual(reload.call_count, 1)
            g._prompt_fresh()
            self.assertEqual(reload.call_count, 1, "без изменений не перечитываем")
            o.unlink()
            g._prompt_fresh()
            self.assertEqual(reload.call_count, 2, "правку убрали — вернулись к умолчанию из git")


class ChainTest(TmpBot):
    def test_chain_reads_override(self):
        default = self.put("lona_providers.json", json.dumps({"chain": [{"id": "gemini:lite", "on": True}]}))
        with mock.patch.object(g, "CHAIN_FILE", default), \
                mock.patch.object(g, "_chain_state", {"mtime": -1.0, "ids": None}):
            self.assertEqual(g.chain_ids(), ["gemini:lite"])
            overrides.write(default, json.dumps({"chain": [{"id": "gemini:strong", "on": True}]}))
            self.assertEqual(g.chain_ids(), ["gemini:strong"])
            self.assertIn("gemini:lite", default.read_text(encoding="utf-8"), "файл из git не тронут")


class ToolDocsTest(TmpBot):
    def setUp(self):
        super().setUp()
        self.docs = self.root / "tool_docs"
        self.auto = self.state / "tool_docs_auto"
        decls = [{"name": "alpha", "description": "Альфа."}, {"name": "beta", "description": "Бета."}]
        for name, val in (("TOOL_DOCS_DIR", self.docs), ("TOOL_DOCS_AUTO", self.auto), ("DECLARATIONS", decls)):
            p = mock.patch.object(tools, name, val)
            p.start()
            self.addCleanup(p.stop)

    def test_order_override_git_auto_declaration(self):
        self.assertIn("Бета.", tools.tool_doc("beta"), "без файлов — из объявления")
        self.put("tool_docs/alpha.md", "альфа из git")
        tools.write_tool_docs()
        self.assertFalse((self.auto / "alpha.md").exists(), "для инструмента с файлом в git копию не делаем")
        self.assertTrue((self.auto / "beta.md").exists())
        self.assertEqual(sorted(p.name for p in self.docs.iterdir()), ["alpha.md"], "в tool_docs/ бот не пишет")
        self.assertEqual(tools.tool_doc("alpha"), "альфа из git")
        self.assertIn("Бета.", tools.tool_doc("beta"))
        overrides.write(self.docs / "alpha.md", "альфа из админки")
        overrides.write(self.docs / "beta.md", "бета из админки")
        self.assertEqual(tools.tool_doc("alpha"), "альфа из админки")
        self.assertEqual(tools.tool_doc("beta"), "бета из админки")

    def test_auto_copy_dropped_when_doc_arrives_from_git(self):
        tools.write_tool_docs()
        self.assertTrue((self.auto / "alpha.md").exists())
        self.put("tool_docs/alpha.md", "альфа из git")
        tools.write_tool_docs()
        self.assertFalse((self.auto / "alpha.md").exists())
        self.assertEqual(tools.tool_doc("alpha"), "альфа из git")


class McpServersTest(TmpBot):
    def test_save_goes_to_state(self):
        default = self.put("mcp_servers.json", json.dumps([{"name": "a", "url": "https://a", "on": True}]))
        cache = self.root / "mcp_tools_cache.json"
        with mock.patch.object(mcp_hub, "SERVERS_FILE", default), mock.patch.object(mcp_hub, "CACHE_FILE", cache):
            self.assertTrue(mcp_hub.servers()[0]["on"])
            mcp_hub.save_servers([{"name": "a", "url": "https://a", "on": False}])
            self.assertFalse(mcp_hub.servers()[0]["on"])
            self.assertTrue(json.loads(default.read_text(encoding="utf-8"))[0]["on"], "файл из git не тронут")


@unittest.skipUnless(importlib.util.find_spec("flask"), "админка (flask) в этом окружении не установлена")
class AdminTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "admin"))
        self.addCleanup(sys.path.remove, str(ROOT / "admin"))
        from flask import Flask
        from botadmin.userbot import host, lona
        self.lona = lona
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bot = pathlib.Path(tmp.name)
        self.bot, self.state = bot, bot / "state"
        (bot / "tool_docs").mkdir()
        (bot / "prompt.md").write_text("П" * 60 + "\n", encoding="utf-8")
        (bot / "tool_docs" / "web_search.md").write_text("инструкция из git", encoding="utf-8")
        (bot / "lona_providers.json").write_text(json.dumps({"chain": []}), encoding="utf-8")
        (bot / "mcp_servers.json").write_text(json.dumps([{"name": "a", "title": "A", "on": True}]), encoding="utf-8")
        patch = {"BOT_DIR": bot, "STATE": self.state, "CHAIN": bot / "lona_providers.json",
                 "TOOL_DOCS": bot / "tool_docs", "TOOL_DOCS_AUTO": self.state / "tool_docs_auto",
                 "MCP_SERVERS": bot / "mcp_servers.json", "MCP_CACHE": bot / "mcp_tools_cache.json",
                 "_env_read": lambda name: {"GEMINI_API_KEY": "k"}}
        for k, v in patch.items():
            p = mock.patch.object(lona, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(host._host, {"admin_only": lambda: None})
        p.start()
        self.addCleanup(p.stop)
        app = Flask("t")
        app.register_blueprint(host.bp)
        self.c = app.test_client()
        self.before = {f: f.read_bytes() for f in bot.rglob("*") if f.is_file()}

    def tracked_untouched(self):
        for f, data in self.before.items():
            self.assertEqual(f.read_bytes(), data, f"админка переписала файл из git: {f.name}")

    def test_prompt_saved_to_state_and_reset_to_default(self):
        text = "Новый промпт " * 10
        d = self.c.post("/api/lona/prompt?name=main", json={"text": text}).get_json()
        self.assertTrue(d["ok"], d)
        self.assertEqual((self.state / "prompt.md").read_text(encoding="utf-8"), text.strip() + "\n")
        self.tracked_untouched()
        d = self.c.get("/api/lona/prompt?name=main").get_json()
        self.assertEqual(d["text"].strip(), text.strip())
        self.assertTrue(d["custom"])
        # вернули текст как в git — правка исчезает, бот снова получает обновления из git
        self.c.post("/api/lona/prompt?name=main", json={"text": "П" * 60})
        self.assertFalse((self.state / "prompt.md").exists())
        self.assertFalse(self.c.get("/api/lona/prompt?name=main").get_json()["custom"])

    def test_tool_doc_saved_to_state(self):
        d = self.c.get("/api/lona/prompt?name=tool:web_search").get_json()
        self.assertEqual(d["text"], "инструкция из git")
        self.assertIn("web_search", d["tools"])
        text = "Своя инструкция поиска " * 5
        self.assertTrue(self.c.post("/api/lona/prompt?name=tool:web_search", json={"text": text}).get_json()["ok"])
        self.assertEqual((self.state / "tool_docs" / "web_search.md").read_text(encoding="utf-8").strip(), text.strip())
        self.tracked_untouched()

    def test_auto_tool_doc_is_listed_and_editable(self):
        (self.state / "tool_docs_auto").mkdir(parents=True)
        (self.state / "tool_docs_auto" / "new_tool.md").write_text("из объявления", encoding="utf-8")
        d = self.c.get("/api/lona/prompt?name=tool:new_tool").get_json()
        self.assertEqual(d["text"], "из объявления")
        self.assertIn("new_tool", d["tools"])
        self.assertTrue(self.c.post("/api/lona/prompt?name=tool:new_tool", json={"text": "x" * 60}).get_json()["ok"])
        self.assertTrue((self.state / "tool_docs" / "new_tool.md").exists())

    def test_providers_and_mcp_saved_to_state(self):
        d = self.c.post("/api/lona/providers", json={"chain": [{"id": "gemini:lite", "on": True}]}).get_json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(json.loads((self.state / "lona_providers.json").read_text(encoding="utf-8"))["chain"],
                         [{"id": "gemini:lite", "on": True}])
        self.assertTrue(self.c.get("/api/lona/providers").get_json()["custom"])
        self.assertTrue(self.c.post("/api/lona/mcp", json={"name": "a", "on": False}).get_json()["ok"])
        self.assertFalse(json.loads((self.state / "mcp_servers.json").read_text(encoding="utf-8"))[0]["on"])
        self.assertFalse(self.c.get("/api/lona/mcp").get_json()["servers"][0]["on"])
        self.tracked_untouched()


class RepoTest(unittest.TestCase):
    def test_state_is_ignored(self):
        self.assertIn("state/", (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())


if __name__ == "__main__":
    unittest.main()
