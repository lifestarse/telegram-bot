"""Доступ и утечки: служебные сообщения, команды владельца, закрытые настройки, пароль 2FA, OWNER_IDS."""
import ast
import asyncio
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import msgctx  # noqa: E402


def load_defs(path: Path, names: set[str], ns: dict) -> dict:
    """Выполняет в ns определения функций (без декораторов) и присваивания с этими именами из файла.

    Сами модули целиком тянут Telegram, Flask и .env — проверяем нужные куски по отдельности.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            found.append(node)
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names):
            found.append(node)
    got = {getattr(n, "name", None) or n.targets[0].id for n in found}
    if got != names:
        raise LookupError(f"{path.name}: не найдено {sorted(names - got)}")
    exec(compile(ast.Module(found, type_ignores=[]), str(path), "exec"), ns)  # noqa: S102
    return ns


def msg(chat_type="supergroup", user_id=1, **kw):
    base = {f: None for f in msgctx.SERVICE_FIELDS}
    base.update(text=None, caption=None, reply_to_message=None)
    base.update(kw)
    return SimpleNamespace(chat=SimpleNamespace(id=-100, type=chat_type),
                           from_user=SimpleNamespace(id=user_id), **base)


class ServiceAndAddressTest(unittest.TestCase):
    def test_service_messages_detected(self):
        self.assertTrue(msgctx.is_service(msg(new_chat_members=[object()])))
        self.assertTrue(msgctx.is_service(msg(pinned_message=object())))
        self.assertTrue(msgctx.is_service(msg(new_chat_title="Новое имя")))
        self.assertFalse(msgctx.is_service(msg(text="привет")))

    def test_new_service_types_detected(self):
        # Новые служебные типы Bot API (подарки, итоги розыгрыша, чек-листы) тоже молча пропускаем.
        for f in ("gift", "unique_gift", "giveaway_winners", "paid_message_price_changed",
                  "checklist_tasks_done", "checklist_tasks_added", "direct_message_price_changed"):
            self.assertIn(f, msgctx.SERVICE_FIELDS)
            self.assertTrue(msgctx.is_service(msg(**{f: object()})), f)
        # Обычный контент в списке служебных оказаться не должен — иначе бот перестанет на него отвечать.
        for f in ("text", "caption", "photo", "document", "voice", "video", "sticker", "poll", "location"):
            self.assertNotIn(f, msgctx.SERVICE_FIELDS)

    def test_addressed(self):
        bot_id = 42
        self.assertTrue(msgctx.addressed_to_bot(msg("private"), bot_id, "lona_bot"))
        self.assertFalse(msgctx.addressed_to_bot(msg(), bot_id, "lona_bot"))
        reply = SimpleNamespace(from_user=SimpleNamespace(id=bot_id))
        self.assertTrue(msgctx.addressed_to_bot(msg(reply_to_message=reply), bot_id, "lona_bot"))
        other = SimpleNamespace(from_user=SimpleNamespace(id=7))
        self.assertFalse(msgctx.addressed_to_bot(msg(reply_to_message=other), bot_id, "lona_bot"))
        self.assertTrue(msgctx.addressed_to_bot(msg(caption="глянь @Lona_Bot"), bot_id, "lona_bot"))
        self.assertFalse(msgctx.addressed_to_bot(msg(caption="глянь @lona"), bot_id, None))


class FakeMessage(SimpleNamespace):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.sent = []

    async def answer(self, text, **_):
        self.sent.append(text)


class BotHandlersTest(unittest.TestCase):
    """Обработчики bot.py на подставном окружении: кто что видит."""

    def setUp(self):
        self.reloaded = []
        gem = SimpleNamespace(status=lambda: "СЕКРЕТНОЕ-СОСТОЯНИЕ",
                              reload_prompt=lambda: self.reloaded.append(1) or 10)

        async def me():
            return SimpleNamespace(username="lona_bot")

        self.ns = load_defs(ROOT / "bot.py", {"_is_owner", "_OWNER_ONLY", "on_model", "on_stats", "on_reload",
                                               "on_other"},
                            {"Message": object, "OWNER_IDS": {1}, "gemini_client": gem, "msgctx": msgctx,
                             "history": {}, "_tokens": lambda c: 0, "HISTORY_MAX_TOKENS": 1000,
                             "storage": SimpleNamespace(stats=lambda: (999, 77)),
                             "bot": SimpleNamespace(id=42, me=me)})

    def run_handler(self, name, user_id, chat_type="private", **kw):
        m = msg(chat_type, user_id, **kw)
        fake = FakeMessage(**vars(m))
        asyncio.run(self.ns[name](fake))
        return fake.sent

    def test_model_and_reload_owner_only(self):
        self.assertNotIn("СЕКРЕТНОЕ", "".join(self.run_handler("on_model", 5)))
        self.assertIn("СЕКРЕТНОЕ", "".join(self.run_handler("on_model", 1)))
        self.run_handler("on_reload", 5)
        self.assertEqual(self.reloaded, [])
        self.run_handler("on_reload", 1)
        self.assertEqual(self.reloaded, [1])

    def test_stats_totals_owner_only(self):
        self.assertNotIn("999", "".join(self.run_handler("on_stats", 5)))
        self.assertIn("999", "".join(self.run_handler("on_stats", 1)))

    def test_empty_owner_ids_closes_everything(self):
        self.ns["OWNER_IDS"] = set()
        self.assertNotIn("СЕКРЕТНОЕ", "".join(self.run_handler("on_model", 1)))

    def test_other_silent_on_service_and_unaddressed_group(self):
        self.assertEqual(self.run_handler("on_other", 5, new_chat_members=[object()]), [])
        self.assertEqual(self.run_handler("on_other", 5, "private", pinned_message=object()), [])
        self.assertEqual(self.run_handler("on_other", 5, "group"), [])
        reply = SimpleNamespace(from_user=SimpleNamespace(id=42))
        self.assertEqual(len(self.run_handler("on_other", 5, "group", reply_to_message=reply)), 1)
        self.assertEqual(len(self.run_handler("on_other", 5, "private")), 1)

    def test_answer_error_hides_exception_text(self):
        tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_text")
        src = ast.get_source_segment((ROOT / "bot.py").read_text(encoding="utf-8"), fn)
        block = src[src.index('log.exception("Не удалось получить ответ")'):][:600]
        self.assertNotIn("str(exc)", block)


class SettingsGuardTest(unittest.TestCase):
    def setUp(self):
        self.ns = load_defs(ROOT / "admin/botadmin/userbot/status.py", {"_settings_owner_ok"}, {"os": os})
        self.addCleanup(os.environ.pop, "BOTADMIN_ALLOW_NO_AUTH", None)
        os.environ.pop("BOTADMIN_ALLOW_NO_AUTH", None)

    def test_no_tokens_fails_closed(self):
        ok = self.ns["_settings_owner_ok"]
        # Хост без токенов сам ставит g.role = "admin" — этого мало.
        self.assertFalse(ok({}, "admin", lambda t: "admin"))
        os.environ["BOTADMIN_ALLOW_NO_AUTH"] = "1"
        self.assertTrue(ok({}, None, lambda t: None))

    def test_with_tokens(self):
        ok = self.ns["_settings_owner_ok"]
        self.assertTrue(ok({"t": "admin"}, "admin", lambda t: None))
        self.assertTrue(ok({"t": "admin"}, None, lambda t: "admin"))
        self.assertFalse(ok({"t": "admin"}, "guest", lambda t: "guest"))


class UserbotApiGuardTest(unittest.TestCase):
    """/api/userbot/* (статус, QR, пароль 2FA): без токенов — отказ, даже если хост выставил g.role='admin'."""

    def setUp(self):
        self.tokens = {}
        self.role = "admin"  # так хост делает при пустом списке токенов
        ns = {
            "os": os,
            "valid_tokens": lambda: self.tokens,
            "jsonify": lambda d: d,
            "admin_only": lambda: None if self.role == "admin" else ({"error": "только для владельца"}, 403),
        }
        self.guard = load_defs(ROOT / "admin/botadmin/userbot/status.py", {"_ub_admin_only"}, ns)["_ub_admin_only"]
        self.addCleanup(os.environ.pop, "BOTADMIN_ALLOW_NO_AUTH", None)
        os.environ.pop("BOTADMIN_ALLOW_NO_AUTH", None)

    def test_no_tokens_fails_closed(self):
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.guard()
        self.assertIsNotNone(r)
        self.assertEqual(r[1], 401)
        os.environ["BOTADMIN_ALLOW_NO_AUTH"] = "1"
        self.assertIsNone(self.guard())

    def test_with_tokens_uses_admin_only(self):
        self.tokens = {"t": "admin"}
        self.assertIsNone(self.guard())
        self.role = "guest"
        self.assertEqual(self.guard()[1], 403)

    def test_all_userbot_api_routes_guarded(self):
        src = (ROOT / "admin/botadmin/userbot/status.py").read_text(encoding="utf-8")
        self.assertNotIn("(r := admin_only())", src)
        self.assertEqual(src.count("(r := _ub_admin_only())"), 4)


class PasswordNotInArgvTest(unittest.TestCase):
    def test_cli_password_reads_stdin(self):
        ns = load_defs(ROOT / "userbot.py", {"_cli_password"}, {"sys": SimpleNamespace(stdin=io.StringIO("секрет\n"))})
        self.assertEqual(ns["_cli_password"]("-"), "секрет")
        self.assertEqual(ns["_cli_password"](None), None)
        self.assertEqual(ns["_cli_password"]("старый"), "старый")

    def test_admin_does_not_put_password_in_args(self):
        for rel in ("admin/botadmin/auth.py", "admin/botadmin/userbot/status.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("[password]", src, rel)
            self.assertNotIn('"password", pw]', src, rel)


class OwnerIdsTest(unittest.TestCase):
    def test_no_hardcoded_owner(self):
        for rel in ("config.py", "userbot_data/qr_login.py"):
            self.assertNotIn("806821821", (ROOT / rel).read_text(encoding="utf-8"), rel)

    def test_empty_owner_ids_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            envf = Path(tmp) / "env"
            envf.write_text("TELEGRAM=x\nGEMINI_API_KEY=x\n", encoding="utf-8")
            env = {"PATH": "/usr/bin:/bin", "BOT_ENV_FILE": str(envf)}
            p = subprocess.run([sys.executable, "-c", "import config; print(sorted(config.OWNER_IDS))"],
                               cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.strip().splitlines()[-1], "[]")
            self.assertIn("OWNER_IDS", p.stderr)
            env["OWNER_IDS"] = "5, 6"
            p = subprocess.run([sys.executable, "-c", "import config; print(sorted(config.OWNER_IDS))"],
                               cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.stdout.strip().splitlines()[-1], "[5, 6]")


if __name__ == "__main__":
    unittest.main()
