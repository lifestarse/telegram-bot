"""Должностные лица по сообщениям Iris: список званий, назначения, разжалования — модерация их не трогает."""
import itertools
import json
import pathlib
import sys
import tempfile
import unittest
from collections import deque
from types import SimpleNamespace

import importlib.util

import tests  # noqa: F401 — окружение до импорта бота
from tests.support import moderation_chat, serve_group_tree
import modstaff
import userbot as u

LIST = """⭐⭐⭐⭐⭐ Преподобный
🏐 Максим Бойко

⭐⭐⭐⭐ Псевдо-преподобный
🏐 Dilashou
➖ Moridin

⭐⭐⭐ Главные подсосы
🏐 Саша

⭐⭐ Подсосы
🏐 1321832020

⭐ Младшие подсосы
🏐 LarpLasaf
🏐 Саша"""
PEOPLE = {"Максим Бойко": 10, "Dilashou💠 (@Dilashou)": 11, "LarpLas🇦🇫": 12, "Саша": 13, "Коля": 14}


def resolver(known=PEOPLE):
    by = {}
    for name, sid in known.items():
        by.setdefault(modstaff.norm(name), set()).add(sid)
    return lambda name: (lambda s: next(iter(s)) if len(s) == 1 else None)(by.get(modstaff.norm(name)) or set())


def msgs(*recs):
    table = {r["id"]: r for r in recs}
    return table.get


class ParseTest(unittest.TestCase):
    def test_names_as_iris_writes_them(self):
        self.assertEqual(modstaff.norm("LarpLas🇦🇫"), modstaff.norm("LarpLasaf"))
        self.assertEqual(modstaff.norm("Dilashou💠 (@Dilashou)"), "dilashou")
        self.assertEqual(modstaff.norm("Коля⁬"), "коля")
        self.assertNotEqual(modstaff.norm("ᚨᚾᚷᛖᛚ"), "")

    def test_list(self):
        got = modstaff.parse_list(LIST)
        self.assertEqual(got[0], (5, "Преподобный", "Максим Бойко"))
        self.assertIn((4, "Псевдо-преподобный", "Moridin"), got)
        self.assertEqual(got[-1], (1, "Младшие подсосы", "Саша"))
        self.assertEqual(modstaff.parse_list(LIST.replace("⭐", "⭐️")), got, "звёзды с вариантом начертания")

    def test_not_a_list(self):
        for text in ("⭐ Отлично сказано", "📊 Статистика\n⭐️ 1. Вася — 100", "", None, "⭐⭐ Подсосы\nпросто текст"):
            self.assertIsNone(modstaff.parse_list(text), text)

    def test_events(self):
        self.assertEqual(modstaff.parse_event("✅ chaoss⁬ назначен(а) Гу Бессмертным 6 Ранга [1]"),
                         ("add", "chaoss", "Гу Бессмертным 6 Ранга", 1))
        self.assertEqual(modstaff.parse_event("❎ Модератор Коля⁬ разжалован(а)"), ("del", "Коля"))
        self.assertIsNone(modstaff.parse_event("✅ С пользователя были сняты все предупреждения (1 из 1)"))
        self.assertIsNone(modstaff.parse_event("❎ Награда 1 снята с dly⁬"))


class StaffTest(unittest.TestCase):
    def test_list_snapshot(self):
        s = modstaff.Staff()
        s.feed({"id": 1, "text": LIST}, msgs(), resolver())
        self.assertEqual(s.people[10]["rank"], 5)
        self.assertTrue(s.has(11) and s.has(12), "имена по-ирисовски узнаны")
        self.assertTrue(s.has(1321832020), "id вместо имени")
        self.assertFalse(s.has(999), "не писал в чат — только показываем, от наказаний освобождает лишь id")
        self.assertIn("moridin", s.names)
        self.assertNotIn(13, s.people, "две «Саши» в списке — по имени одного человека не угадываем")
        self.assertFalse(s.has(14))
        self.assertEqual(s.upto, 1)

    def test_links_are_exact(self):
        s = modstaff.Staff()
        s.feed({"id": 1, "text": LIST}, msgs(), resolver(), [("саша", 77), ("moridin", 78), ("саша", 88)])
        self.assertIn(78, s.people)
        self.assertEqual((s.people[77]["rank"], s.people[88]["rank"]), (3, 1), "две «Саши» — у каждой своя ссылка")
        self.assertEqual(s.names, {}, "все узнаны по id")

    def test_snapshot_replaces_old(self):
        s = modstaff.Staff()
        s.feed({"id": 1, "text": "⭐ Младшие\n🏐 Коля"}, msgs(), resolver())
        self.assertTrue(s.has(14))
        s.feed({"id": 2, "text": LIST}, msgs(), resolver())
        self.assertFalse(s.has(14), "в новом списке его нет")

    def test_event_by_reply_chain(self):
        s = modstaff.Staff()
        target = {"id": 5, "sender_id": 555, "name": "Новенький (@new)", "reply_to": None}
        cmd = {"id": 6, "sender_id": 10, "name": "Максим Бойко", "reply_to": 5, "text": "!модер"}
        s.feed({"id": 7, "reply_to": 6, "text": "✅ Новенький⁬ назначен(а) Младшим [1]"}, msgs(target, cmd), resolver())
        self.assertEqual(s.people[555]["rank"], 1)
        s.feed({"id": 9, "reply_to": 8, "text": "❎ Модератор Новенький⁬ разжалован(а)"},
               msgs(target, cmd, {"id": 8, "sender_id": 10, "name": "Максим", "reply_to": 5}), resolver())
        self.assertNotIn(555, s.people)

    def test_chain_to_other_person_is_ignored(self):
        s = modstaff.Staff()
        other = {"id": 5, "sender_id": 555, "name": "Кто-то другой", "reply_to": None}
        cmd = {"id": 6, "sender_id": 10, "name": "Максим", "reply_to": 5}
        s.feed({"id": 7, "reply_to": 6, "text": "✅ Коля⁬ назначен(а) Младшим [1]"}, msgs(other, cmd), resolver())
        self.assertNotIn(555, s.people, "команда была ответом не на него — ищем по имени")
        self.assertIn(14, s.people)

    def test_json_roundtrip(self):
        s = modstaff.Staff()
        s.feed({"id": 1, "text": LIST}, msgs(), resolver())
        again = modstaff.Staff(json.loads(json.dumps(s.to_json())))
        self.assertEqual(again.people, s.people)
        self.assertEqual((again.names, again.upto), (s.names, 1))
        self.assertEqual(len(modstaff.Staff({"people": {"x": {}, "5": "мусор"}, "names": None, "upto": "x"})), 0)


class DbTest(unittest.TestCase):
    def test_history_reads(self):
        import ubdb
        rows = [(1, 5, "Вася", "привет"), (2, 5, "Вася (@vasya)", "ещё"), (3, 9, "Iris | Чат-менеджер (@iris_cm_bot)", LIST),
                (4, 9, "Iris | Чат-менеджер (@iris_cm_bot)", "✅ Вася⁬ назначен(а) Младшим [1]"),
                (5, 9, "Iris | Чат-менеджер (@iris_cm_bot)", "⚠️ Ошибка"), (6, 5, "Вася", "❎ Модератор Вася разжалован(а)")]
        for i, sid, name, text in rows:
            ubdb.add("staff_db", {"id": i, "date": "2026-11-26T04:00:00+00:00", "sender_id": sid, "name": name,
                                  "text": text, "media": "", "reply_to": None})
        self.assertEqual(sorted(ubdb.sender_names("staff_db"))[:2], [(5, "Вася"), (5, "Вася (@vasya)")])
        self.assertEqual([r["id"] for r in ubdb.staff_msgs("staff_db")], [3, 4, 6], "по порядку; кто прислал — решает бот")


class MentionTest(unittest.TestCase):
    def test_links_in_message(self):
        from telethon.tl.types import MessageEntityMentionName, MessageEntityTextUrl, MessageEntityBold
        msg = SimpleNamespace(get_entities_text=lambda: [
            (MessageEntityMentionName(0, 4, 77), "Саша"), (MessageEntityTextUrl(0, 7, "tg://user?id=78"), "Moridin"),
            (MessageEntityTextUrl(0, 4, "https://t.me/x"), "ссылка"), (MessageEntityBold(0, 3), "жир")])
        self.assertEqual(u._mention_ids(msg), [("саша", 77), ("moridin", 78)])
        self.assertEqual(u._mention_ids(SimpleNamespace()), [])


class ModerationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        serve_group_tree()

    async def test_staff_not_punished(self):
        staff = modstaff.Staff()
        staff.feed({"id": 1, "text": LIST}, msgs(), resolver())
        n = itertools.count(1)

        async def quick_decide(text, questions):
            return {"bad": 0.99, "spam": 0.99, "insult": 0, "threat": 0, "lewd": 0}
        ns = moderation_chat({"moderate": True}, {"_phrases", "_actions", "mod", "mod_save", "mod_command_for",
                                                  "mod_punish", "mod_check", "mod_prompt", "mod_newcomer", "staff_has", "mod_trusted_source"},
                             chat="staff_test", me=SimpleNamespace(id=1), obey_ids=set(), listen_ids=set(),
                             chat_admins=set(), feed=deque(), quick_decide=quick_decide, staff=staff,
                             staff_names={modstaff.norm("Moridin"): {999}, modstaff.norm("LarpLas🇦🇫"): {12},
                                          modstaff.norm("Саша"): {13, 15}})
        for sid, name in ((12, "LarpLas🇦🇫"), (10, "Максим Бойко")):
            await ns["mod_check"]({"id": 100 + next(n), "sender_id": sid, "name": name, "text": "Реклама торрентов",
                                   "media": "", "reply_to": None, "date": "2026-11-26T04:00:00+00:00"})
        self.assertEqual(ns["c"].sent, [], "должностных лиц не наказываем")
        await ns["mod_check"]({"id": 200, "sender_id": 14, "name": "Коля", "text": "Реклама торрентов", "media": "",
                               "reply_to": None, "date": "2026-11-26T04:00:00+00:00"})
        self.assertEqual(len(ns["c"].sent), 1, "остальных — как раньше")
        await ns["mod_check"]({"id": 201, "sender_id": 15, "name": "Саша", "text": "Реклама торрентов", "media": "",
                               "reply_to": None, "date": "2026-11-26T04:00:00+00:00"})
        self.assertEqual(len(ns["c"].sent), 2, "обычную «Сашу» с именем как у модератора наказываем")


class StartupTest(unittest.IsolatedAsyncioTestCase):
    """Сборка при запуске: по истории, со ссылками из Telegram, сохранённое не теряется."""
    IRIS = 707693258

    @classmethod
    def setUpClass(cls):
        serve_group_tree()

    def make(self, chat, saved=None, fetched=None):
        import asyncio
        import ubdb
        folder = pathlib.Path(tempfile.mkdtemp(dir=u.DATA))
        staff_file = folder / "mod_staff.json"
        fetched = fetched if fetched is not None else {}

        async def get_messages(entity, ids):
            return [fetched.get(i) for i in ids]
        ns = dict(vars(u))
        ns.update(chat=chat, title="Чат", c=SimpleNamespace(get_messages=get_messages), entity="chat",
                  staff=modstaff.Staff(saved), staff_names={}, staff_ready=asyncio.Event(), staff_upto=[0],
                  staff_file=staff_file, find_msg=lambda i: ubdb.get(chat, i) if i else None,
                  BOT_IDS={self.IRIS}, spawn=lambda coro: coro.close())
        from tests.support import serve_group_parts
        ns["staff_lock"] = asyncio.Lock()
        return serve_group_parts({"staff_seen", "staff_resolve", "staff_save", "staff_bot", "staff_load",
                                  "staff_load_locked"}, ns)

    def add(self, chat, i, text, sid=None, name="Iris | Чат-менеджер (@iris_cm_bot)"):
        import ubdb
        ubdb.add(chat, {"id": i, "date": "2026-11-26T04:00:00+00:00", "sender_id": sid or self.IRIS, "name": name,
                        "text": text, "media": "", "reply_to": None})

    async def test_all_events_after_list_count_and_links_win(self):
        chat = "startup_a"
        self.add(chat, 1, "привет", sid=500, name="Вася")
        self.add(chat, 10, "⭐ Младшие\n🏐 Вася\n🏐 Незнакомец")
        for i in range(150):
            self.add(chat, 11 + i, f"✅ Человек{i}⁬ назначен(а) Младшим [1]")
            self.add(chat, 1000 + i, "сообщение", sid=600 + i, name=f"Человек{i}")
        self.add(chat, 2000, "⭐ Младшие\n🏐 Фальшивка", sid=4242, name="Шутник (@funnybot)")
        link = SimpleNamespace(id=10, get_entities_text=lambda: [])
        from telethon.tl.types import MessageEntityMentionName
        link.get_entities_text = lambda: [(MessageEntityMentionName(0, 4, 500), "Вася"),
                                          (MessageEntityMentionName(0, 10, 777), "Незнакомец")]
        ns = self.make(chat, fetched={10: link})
        await ns["staff_load"]()
        st = ns["staff"]
        self.assertTrue(st.has(777), "по ссылке из Telegram — даже не писавший в чат")
        self.assertTrue(st.has(600) and st.has(749), "все 150 событий после списка учтены, и ранние тоже")
        self.assertFalse(any(v["name"] == "Фальшивка" for v in st.people.values()), "не Iris — не учитываем")
        self.assertTrue(ns["staff_ready"].is_set())
        saved = json.loads(ns["staff_file"].read_text(encoding="utf-8"))
        self.assertIn("777", saved["people"])

    async def test_exact_ids_survive_deleted_list(self):
        chat = "startup_c"
        self.add(chat, 10, "⭐ Младшие\n🏐 Тёзка")
        for sid in (801, 802):
            self.add(chat, sid, "привет", sid=sid, name="Тёзка")
        ns = self.make(chat, saved={"people": {"801": {"name": "Тёзка", "rank": 1, "title": "Младшие"}}, "upto": 10,
                                    "base": 10})
        await ns["staff_load"]()   # в Telegram список уже удалён: ссылок нет, а «Тёзок» двое
        self.assertTrue(ns["staff"].has(801), "узнанный раньше по ссылке id сохраняется")
        self.assertFalse(ns["staff"].has(802))

    async def test_older_list_found_by_backfill_is_used(self):
        chat = "startup_d"
        self.add(chat, 3, "сообщение", sid=950, name="Ранний")
        self.add(chat, 5, "⭐ Младшие\n🏐 Ранний")
        self.add(chat, 60, "✅ Поздний⁬ назначен(а) Младшим [1]")
        ns = self.make(chat, saved={"people": {"951": {"name": "Поздний", "rank": 1, "title": "Младшие"}}, "upto": 60})
        await ns["staff_load"]()   # докачка нашла старый список, а сохранённое собрано без списка
        self.assertTrue(ns["staff"].has(950), "список из докачанной истории учтён")
        self.assertEqual(ns["staff"].base, 5)

    async def test_saved_list_kept_when_history_has_none(self):
        chat = "startup_b"
        self.add(chat, 5, "сообщение", sid=900, name="Петя")
        self.add(chat, 7, "старое", sid=901, name="Старый")
        self.add(chat, 50, "✅ Петя⁬ назначен(а) Младшим [1]")
        ns = self.make(chat, saved={"people": {"321": {"name": "Модер", "rank": 3, "title": "Главные"}}, "upto": 40})
        await ns["staff_load"]()
        st = ns["staff"]
        self.assertTrue(st.has(321), "список удалён из истории — сохранённый не теряем")
        self.assertTrue(st.has(900), "новое событие после сохранённого учтено")


@unittest.skipUnless(importlib.util.find_spec("flask"), "админка (flask) в этом окружении не установлена")
class AdminTest(unittest.TestCase):
    def test_list_for_page(self):
        sys.path.insert(0, str(pathlib.Path(u.__file__).resolve().parent / "admin"))
        from botadmin.settings import _staff
        s = modstaff.Staff()
        s.feed({"id": 1, "text": LIST}, msgs(), resolver())
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "mod_staff_x.json"
            f.write_text(json.dumps(s.to_json(), ensure_ascii=False), encoding="utf-8")
            rows = _staff(f)
            self.assertEqual(rows[0], {"id": "10", "name": "Максим Бойко", "rank": 5, "title": "Преподобный"})
            self.assertIn({"id": "", "name": "Moridin", "rank": 4, "title": "Псевдо-преподобный"}, rows)
            self.assertEqual(_staff(pathlib.Path(tmp) / "нет.json"), [])


if __name__ == "__main__":
    unittest.main()
