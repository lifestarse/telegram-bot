"""Новичку (первые сообщения в чате) за рекламу хватает оценки рекламы, без вопроса о серьёзности нарушения."""
import itertools
import unittest
from collections import deque
from types import SimpleNamespace

import tests  # noqa: F401 — окружение до импорта бота
from tests.support import moderation_chat, serve_group_tree
import gemini_client as g
import ubdb
import userbot as u

PARTS = {"_phrases", "_actions", "mod", "mod_save", "mod_command_for", "mod_punish", "mod_check", "mod_prompt", "mod_trusted_source",
         "mod_newcomer"}
ME, ADMIN, AUTHOR = 1, 2, 77
AD = "Подкину от10к за помощь пиши в лс"
_chats = itertools.count()


def scores(bad=0.6, spam=0.94, insult=0.05, threat=0.02, lewd=0.03) -> dict:
    """Оценки быстрой модели. По умолчанию — как у типичной рекламы: реклама уверенно, серьёзность ниже 0.85."""
    return {"bad": bad, "spam": spam, "insult": insult, "threat": threat, "lewd": lewd}


class NewcomerSpamTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        serve_group_tree()

    def setUp(self):
        self.chat = f"newcomer_{next(_chats)}"
        self.answer = scores()
        self.asked = 0

    async def quick_decide(self, text, questions):
        self.asked += 1
        return self.answer

    def make(self, moderate=True, **extra):
        return moderation_chat({"moderate": moderate}, PARTS, chat=self.chat, me=SimpleNamespace(id=ME),
                               obey_ids=set(), listen_ids=set(), chat_admins={ADMIN}, feed=deque(),
                               quick_decide=self.quick_decide, **extra)

    def history(self, sender: int, n: int) -> None:
        """n прошлых сообщений автора в базе юзербота (id 1..n)."""
        for i in range(1, n + 1):
            ubdb.add(self.chat, {"id": i, "date": "2026-11-25T10:00:00+00:00", "sender_id": sender,
                                 "name": "Кто-то", "text": f"сообщение {i}", "media": "", "reply_to": None})

    async def check(self, ns, sender=AUTHOR, text=AD) -> list:
        rec = {"id": 500, "date": "2026-11-25T12:00:00+00:00", "sender_id": sender, "name": "Новичок",
               "text": text, "media": "", "reply_to": None}
        await ns["mod_check"](rec)
        return ns["c"].sent

    async def test_first_three_messages_are_punished(self):
        for before in (0, 1, 2):
            with self.subTest(прошлых=before):
                self.setUp()
                self.history(AUTHOR, before)
                self.assertEqual(await self.check(self.make()), [("chat", "Варн\nСпам", 500)])

    async def test_fourth_message_needs_seriousness(self):
        self.history(AUTHOR, 3)
        self.assertEqual(await self.check(self.make()), [], "не новичок: серьёзность 0.6 < 0.85 — не наказываем")
        self.answer = scores(bad=0.9)
        self.assertEqual(await self.check(self.make()), [("chat", "Варн\nСпам", 500)], "обычное правило работает")

    async def test_other_people_messages_do_not_count(self):
        self.history(ADMIN + 100, 50)
        self.assertEqual(len(await self.check(self.make())), 1)

    async def test_weak_spam_score_is_not_enough(self):
        self.answer = scores(spam=0.75)
        self.assertEqual(await self.check(self.make()), [])

    async def test_only_spam_skips_seriousness(self):
        self.answer = scores(spam=0.1, insult=0.95)
        self.assertEqual(await self.check(self.make()), [], "оскорбление новичка — по обычному правилу")

    async def test_learned_spam_command(self):
        ns = self.make()
        ns["mod"]["phrases"]["mute"], ns["mod"]["actions"]["spam"] = "мут навсегда", "mute"
        self.assertEqual(await self.check(ns), [("chat", "мут навсегда\nСпам", 500)])

    async def test_switches(self):
        self.assertEqual(await self.check(self.make(MOD_NEW_MSGS=0)), [], "USERBOT_MOD_NEW_MSGS=0 выключает правило")
        self.assertEqual(await self.check(self.make(moderate=False)), [], "модерация выключена")
        self.assertEqual(self.asked, 1, "при выключенной модерации модель не спрашиваем")
        self.assertEqual(await self.check(self.make(), sender=ADMIN), [], "админов не трогаем")

    async def test_model_unavailable_is_retried(self):
        self.answer = None
        g.decide_blocked.set(False)
        with self.assertRaises(u.ModRetry):
            await self.check(self.make())


if __name__ == "__main__":
    unittest.main()
