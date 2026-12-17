"""Опытным — строже, а тех, кого бот-модератор наказывать отказался, бот больше не трогает."""
import itertools
import json
import unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401 — окружение до импорта бота
from tests.support import moderation_chat, serve_group_tree
import ubdb
import userbot as u

PARTS = {"_phrases", "_actions", "mod", "mod_save", "mod_command_for", "mod_punish", "mod_check", "mod_prompt", "mod_trusted_source",
         "mod_newcomer", "mod_refused"}
ME, ADMIN, AUTHOR, IRIS = 1, 2, 77, 99
_chats = itertools.count()


def scores(bad=0.9, spam=0.9, insult=0.05, threat=0.02, lewd=0.03) -> dict:
    return {"bad": bad, "spam": spam, "insult": insult, "threat": threat, "lewd": lewd}


class NeedTest(unittest.TestCase):
    def test_threshold_grows_with_messages(self):
        with mock.patch.multiple(u, MOD_SURE=0.85, MOD_VET_FROM=50, MOD_VET_STEP=0.05, MOD_VET_MAX=0.97):
            self.assertEqual(u.mod_need("spam", 0), 0.85)
            self.assertEqual(u.mod_need("spam", 50), 0.85, "до порога — как всем")
            self.assertAlmostEqual(u.mod_need("spam", 500), 0.90)
            self.assertAlmostEqual(u.mod_need("insult", 5000), 0.95)
            self.assertAlmostEqual(u.mod_need("lewd", 10 ** 7), 0.97, msg="не выше потолка")
            for kind in ("threat", "porn", "gore", "hate"):
                self.assertEqual(u.mod_need(kind, 100000), 0.85, kind)

    def test_switched_off(self):
        with mock.patch.multiple(u, MOD_SURE=0.85, MOD_VET_STEP=0):
            self.assertEqual(u.mod_need("spam", 100000), 0.85)
        with mock.patch.multiple(u, MOD_SURE=0.9, MOD_VET_STEP=0.05, MOD_VET_MAX=0.8, MOD_VET_FROM=50):
            self.assertEqual(u.mod_need("spam", 100000), 0.9, "потолок ниже обычного порога порог не снижает")

    def test_verdict(self):
        never = lambda: False  # noqa: E731
        with mock.patch.multiple(u, MOD_SURE=0.85, MOD_VET_FROM=50, MOD_VET_STEP=0.05, MOD_VET_MAX=0.97):
            self.assertEqual(u.mod_text_verdict(scores(), never), ("Спам", 0.9), "без счёта — как раньше")
            self.assertIsNone(u.mod_text_verdict(scores(bad=0.88), never, lambda: 500))
            self.assertEqual(u.mod_text_verdict(scores(bad=0.92, spam=0.8), never, lambda: 500), ("Спам", 0.92))
            self.assertIsNone(u.mod_text_verdict(scores(bad=0.96, spam=0.72), never, lambda: 5000),
                              "у опытного и сам вид нарушения должен быть увереннее")
            self.assertEqual(u.mod_text_verdict(scores(bad=0.86, spam=0.1, threat=0.9), never, lambda: 10 ** 6),
                             ("Угрозы", 0.86), "угрозы — по обычному порогу")
            self.assertEqual(u.mod_text_verdict(scores(bad=0.92, spam=0.1, insult=0.95, threat=0.9), never,
                                                 lambda: 5000), ("Угрозы", 0.92),
                             "оскорбление опытного не дотянуло — угроза в том же сообщении наказывается")
            asked = []
            u.mod_text_verdict(scores(bad=0.9, spam=0.1, threat=0.9), never, lambda: asked.append(1) or 0)
            self.assertEqual(asked, [], "для угроз сообщения не считаем")


class ChatTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        serve_group_tree()

    def setUp(self):
        self.chat = f"vet_{next(_chats)}"
        self.answer = scores()
        patch = mock.patch.multiple(u, MOD_SURE=0.85, MOD_VET_FROM=50, MOD_VET_STEP=0.05, MOD_VET_MAX=0.97)
        patch.start()
        self.addCleanup(patch.stop)

    async def quick_decide(self, text, questions):
        return self.answer

    def make(self, style=None):
        return moderation_chat({"moderate": True, **(style or {})}, PARTS, chat=self.chat, me=SimpleNamespace(id=ME),
                               obey_ids=set(), listen_ids=set(), chat_admins={ADMIN}, feed=deque(),
                               quick_decide=self.quick_decide)

    def history(self, sender: int, n: int) -> None:
        for i in range(1, n + 1):
            ubdb.add(self.chat, {"id": i, "date": "2026-11-25T10:00:00+00:00", "sender_id": sender,
                                 "name": "Старожил", "text": f"сообщение {i}", "media": "", "reply_to": None})

    async def check(self, ns, sender=AUTHOR, mid=1000) -> list:
        rec = {"id": mid, "date": "2026-11-25T12:00:00+00:00", "sender_id": sender, "name": "Старожил",
               "text": "Дорогие друзья, в боте торрент-библиотека для приставки", "media": "", "reply_to": None}
        before = len(ns["c"].sent)
        await ns["mod_check"](rec)
        return ns["c"].sent[before:]

    async def test_veteran_needs_more_certainty(self):
        self.history(AUTHOR, 500)
        self.answer = scores(bad=0.88)
        self.assertEqual(await self.check(self.make()), [], "500 сообщений: нужно 0.90, а модель уверена на 0.88")
        self.answer = scores(bad=0.95, spam=0.95)
        self.assertEqual(await self.check(self.make()), [("chat", "Варн\nСпам", 1000)])

    async def test_newcomer_unchanged(self):
        self.history(AUTHOR, 10)
        self.answer = scores(bad=0.86)
        self.assertEqual(await self.check(self.make()), [("chat", "Варн\nСпам", 1000)])

    async def test_veteran_threat_by_usual_threshold(self):
        self.history(AUTHOR, 500)
        self.answer = scores(bad=0.86, spam=0.1, threat=0.9)
        self.assertEqual(await self.check(self.make()), [("chat", "Варн\nУгрозы", 1000)])

    def refusal(self, reply_to, text="📝 Ранг модератора недостаточен, чтобы дать предупреждение старшему модератору"):
        return {"id": 2000, "sender_id": IRIS, "name": "Iris | Чат-менеджер (@iris_cm_bot)", "text": text,
                "reply_to": reply_to, "media": ""}

    async def test_refused_person_is_remembered(self):
        ns = self.make()
        sent = await self.check(ns)
        self.assertEqual(len(sent), 1)
        ns["mod_refused"](self.refusal(1001))   # FakeClient: первая отправка — id 1001
        self.assertIn(AUTHOR, ns["mod"]["immune"])
        st = json.loads(ns["style_file"].read_text(encoding="utf-8"))
        self.assertEqual(st["mod_immune"], {str(AUTHOR): "Старожил"}, "запомнено на диске")
        self.assertTrue(st["moderate"], "остальные настройки чата не потеряны")
        ns["mod_last"].clear()
        self.assertEqual(await self.check(ns, mid=1002), [], "больше не наказываем")
        again = self.make({"mod_immune": st["mod_immune"]})
        self.assertEqual(await self.check(again, mid=1003), [], "и после перезапуска")

    async def test_refusal_without_reply_does_not_count(self):
        ns = self.make()
        await self.check(ns)
        ns["mod_refused"](self.refusal(None, "📝 Ранг модератора недостаточен, чтобы заглушить старшего модератора"))
        self.assertEqual(ns["mod"]["immune"], {}, "так Iris пишет после своих игр — это не про нашего нарушителя")

    async def test_removed_in_admin_is_not_brought_back(self):
        ns = self.make({"mod_immune": {"55": "Убранный"}})
        st = json.loads(ns["style_file"].read_text(encoding="utf-8"))
        st["mod_immune"] = {}   # админка убрала его, бот ещё не перезапустился
        ns["style_file"].write_text(json.dumps(st), encoding="utf-8")
        await self.check(ns)
        ns["mod_refused"](self.refusal(1001))
        st = json.loads(ns["style_file"].read_text(encoding="utf-8"))
        self.assertEqual(st["mod_immune"], {str(AUTHOR): "Старожил"})

    async def test_other_messages_do_not_count(self):
        ns = self.make()
        await self.check(ns)
        ns["mod_refused"](self.refusal(555))
        ns["mod_refused"](self.refusal(1001, "⚠️ Предупреждение выдано (1/3)"))
        self.assertEqual(ns["mod"]["immune"], {}, "отказ на чужую команду или не отказ")
        ns["mod_refused"](self.refusal(1001, "⚠️ Ошибка Телеграм:\n\n💬 Пользователь является администратором чата и "
                                             "его нельзя заблокировать/ограничить."))
        self.assertIn(AUTHOR, ns["mod"]["immune"], "админ чата — тоже не наказываем")


class AdminTest(unittest.TestCase):
    def test_list_and_remove(self):
        import pathlib
        import sys
        sys.path.insert(0, str(pathlib.Path(u.__file__).resolve().parent / "admin"))
        from botadmin.settings_schema import mod_apply, mod_state
        style = {"mod_immune": {"77": "Старожил", "88": ""}}
        self.assertEqual(mod_state(style)["immune"], [{"id": "77", "name": "Старожил"}, {"id": "88", "name": ""}])
        mod_apply(style, {"mod_immune_remove": "77"})
        self.assertEqual(style["mod_immune"], {"88": ""})
        mod_apply(style, {"mod_rules": "спам"})
        self.assertEqual(style["mod_immune"], {"88": ""}, "сохранение правил список не трогает")
        self.assertEqual(mod_state({})["immune"], [])


if __name__ == "__main__":
    unittest.main()
