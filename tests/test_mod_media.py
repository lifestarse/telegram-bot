"""Картинка, гифка или видео вместе с подписью и надписями на них — одним запросом к модели решений."""
import io
import json
import itertools
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from telethon.tl.types import PeerChannel

from tests import LIVE
from tests.support import moderation_chat, serve_group_tree
import gemini_client as g
import userbot as u

PARTS = {"_phrases", "_actions", "mod", "mod_save", "mod_command_for", "mod_punish", "mod_check", "mod_prompt", "mod_trusted_source",
         "mod_newcomer", "mod_picture"}
ME, AUTHOR = 1, 77
PIC_KEYS, TEXT_KEYS = set(u.mod_pic_questions()), set(u.mod_text_questions("правила", media=True))
CLEAN_PIC = {"nsfw": 0.02, "gore": 0.01, "hate": 0.0}
CLEAN_TEXT = {"bad": 0.05, "insult": 0.02, "spam": 0.03, "threat": 0.0, "lewd": 0.01}
AD = {**CLEAN_TEXT, "bad": 0.6, "spam": 0.95}
_chats, _media = itertools.count(), itertools.count(9000)


class FakeGemini:
    """gemini_client для модерации: decide отвечает по очереди из answers; «blocked» — отказ фильтра Google."""

    def __init__(self, *answers):
        self.answers, self.calls, self.blocked = list(answers), [], False
        self.decide_blocked = SimpleNamespace(get=lambda: self.blocked)

    async def decide(self, text, questions, **kw):
        self.calls.append((text, set(questions), kw))
        answer = self.answers.pop(0)
        self.blocked = answer == "blocked"
        return None if self.blocked else {k: answer.get(k, 0.0) for k in questions}


def photo(caption: str = "", kind: str = "photo") -> SimpleNamespace:
    async def download_media(*args, **kw):
        return b"\xff\xd8\xff fake jpeg"
    media = SimpleNamespace(id=next(_media))
    return SimpleNamespace(id=500, message=caption, photo=media if kind == "photo" else None,
                           document=None if kind == "photo" else media, sticker=None, gif=kind == "gif", video=None,
                           video_note=None, download_media=download_media,
                           file=SimpleNamespace(mime_type={"photo": "image/jpeg", "gif": "video/mp4"}.get(kind,
                                                                                                         "audio/ogg")))


class MediaModerationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        serve_group_tree()

    def setUp(self):
        self.quick = []   # тексты, с которыми спросили отдельную текстовую проверку

    def make(self, gemini: FakeGemini, quick_answer=None, video=None, **extra):
        async def quick_decide(text, questions):
            self.quick.append((text, set(questions)))
            return quick_answer

        async def mod_video(msg):
            return video
        return moderation_chat({"moderate": True}, PARTS, chat=f"media_{next(_chats)}", me=SimpleNamespace(id=ME),
                               obey_ids=set(), listen_ids=set(), chat_admins=set(), feed=deque(), mod_pics={},
                               quick_decide=quick_decide, gemini_client=gemini, mod_video=mod_video, **extra)

    async def check(self, ns, msg) -> list:
        rec = {"id": msg.id, "date": "2026-11-25T12:00:00+00:00", "sender_id": AUTHOR, "name": "Новичок",
               "text": msg.message, "media": "[картинка: надпись «заработок от 10к, пиши в лс»]", "reply_to": None}
        await ns["mod_check"](rec, msg)
        return ns["c"].sent

    def test_question_keys_do_not_overlap(self):
        self.assertFalse(PIC_KEYS & TEXT_KEYS, "ответы на вопросы о картинке и о тексте приходят одним словарём")
        self.assertEqual(set(u.MOD_PIC_REASON), PIC_KEYS)
        self.assertEqual(set(u.MOD_TEXT_REASON), TEXT_KEYS - {"bad"})

    async def test_picture_and_caption_go_in_one_request(self):
        g = FakeGemini({**CLEAN_PIC, **AD})
        sent = await self.check(self.make(g), photo("смотрите что нашёл"))
        self.assertEqual(sent, [("chat", "Варн\nСпам", 500)], "новичок с рекламой на картинке")
        self.assertEqual(len(g.calls), 1)
        text, questions, kw = g.calls[0]
        self.assertEqual(questions, PIC_KEYS | TEXT_KEYS)
        self.assertIn("image", kw)
        self.assertIn("смотрите что нашёл", text)
        self.assertIn("заработок от 10к", text, "описание картинки тоже идёт в запрос")
        self.assertEqual(self.quick, [], "отдельной текстовой проверки нет")

    async def test_picture_without_caption_is_checked_for_text(self):
        g = FakeGemini({**CLEAN_PIC, **AD})
        self.assertEqual(await self.check(self.make(g), photo()), [("chat", "Варн\nСпам", 500)],
                         "реклама только надписью на картинке, без подписи")

    async def test_bad_picture_wins(self):
        g = FakeGemini({**CLEAN_PIC, "nsfw": 0.97, **CLEAN_TEXT})
        self.assertEqual(await self.check(self.make(g), photo("ого")), [("chat", "Варн\nПорнография", 500)])

    async def test_text_scores_do_not_make_picture_verdict(self):
        g = FakeGemini({**CLEAN_PIC, **CLEAN_TEXT, "bad": 0.9, "insult": 0.95})
        self.assertEqual(await self.check(self.make(g), photo("ты дебил")), [("chat", "Варн\nОскорбления", 500)])
        ns = self.make(FakeGemini({**CLEAN_PIC, **CLEAN_TEXT, "spam": 0.99}))
        pic, scores = await ns["mod_picture"](photo(), "текст", u.mod_text_questions("правила", media=True))
        self.assertIsNone(pic, "оценка рекламы — не нарушение на картинке")
        self.assertEqual(scores["spam"], 0.99)

    async def test_forward_from_trusted_channel_is_not_checked(self):
        # Пересланное из доверенного канала (mod_trusted) не проверяется вовсе: даже «откровенная» картинка.
        g = FakeGemini({**CLEAN_PIC, "nsfw": 0.97, **CLEAN_TEXT})
        ns = self.make(g)
        ns["style_file"].write_text(json.dumps({"moderate": True, "mod_trusted": ["-1001758132981"]}), encoding="utf-8")
        msg = photo("арт")
        msg.fwd_from = SimpleNamespace(from_id=PeerChannel(1758132981), from_name=None)
        self.assertEqual(await self.check(ns, msg), [])
        self.assertEqual(g.calls, [], "картинку из доверенного канала модели не показываем")
        other = photo("арт")
        other.fwd_from = SimpleNamespace(from_id=PeerChannel(1111111111), from_name=None)
        g2 = FakeGemini({**CLEAN_PIC, "nsfw": 0.97, **CLEAN_TEXT})
        ns2 = self.make(g2)
        ns2["style_file"].write_text(json.dumps({"moderate": True, "mod_trusted": ["-1001758132981"]}), encoding="utf-8")
        self.assertEqual(await self.check(ns2, other), [("chat", "Варн\nПорнография", 500)])

    async def test_clean_message(self):
        g = FakeGemini({**CLEAN_PIC, **CLEAN_TEXT})
        self.assertEqual(await self.check(self.make(g), photo("котик")), [])
        self.assertEqual((len(g.calls), self.quick), (1, []))

    async def test_google_block_retries_picture_alone(self):
        g = FakeGemini("blocked", CLEAN_PIC)
        ns = self.make(g, quick_answer=AD)
        self.assertEqual(await self.check(ns, photo("сука пиши в лс")), [("chat", "Варн\nСпам", 500)])
        self.assertEqual([c[1] for c in g.calls], [PIC_KEYS | TEXT_KEYS, PIC_KEYS])
        self.assertEqual(g.calls[1][0], "Картинка из группового чата.", "второй раз — без ленты и подписи")
        self.assertEqual(len(self.quick), 1, "подпись проверяется отдельно, со смягчением мата")
        self.assertIn("сука пиши в лс", self.quick[0][0])

    def second_opinion(self, answer):
        """Второе мнение NVIDIA (nvidia_mod_picture) подменяем: в тестах сети нет."""
        if not hasattr(u, "nvidia_mod_picture"):
            self.skipTest("в этой версии userbot.py второго мнения NVIDIA ещё нет")
        seen = []

        async def nvidia_mod_picture(data):
            seen.append(data)
            return answer
        return seen, {"MOD_SECOND_OPINION": True, "nvidia_mod_picture": nvidia_mod_picture}

    async def test_google_block_confirmed_by_nvidia_is_violation(self):
        # Отказ фильтра Google сам по себе больше не нарушение: наказываем, только если NVIDIA подтвердила.
        seen, extra = self.second_opinion({"bad": True, "kind": "nsfw"})
        ns = self.make(FakeGemini("blocked", "blocked"), **extra)
        self.assertEqual(await self.check(ns, photo("смотри")), [("chat", "Варн\nОткровенная картинка", 500)])
        self.assertEqual(len(seen), 1, "NVIDIA смотрит сам кадр")

    async def test_google_block_denied_by_nvidia_is_not_violation(self):
        # Google отказывает и на бельё или косплей — если NVIDIA нарушения не видит, варна нет.
        _seen, extra = self.second_opinion({"bad": False, "kind": "none"})
        ns = self.make(FakeGemini("blocked", "blocked"), **extra)
        self.assertEqual(await self.check(ns, photo("смотри")), [])

    async def test_google_block_without_nvidia_answer_is_not_violation(self):
        # Второе мнение не получено (нет ключей, сбой) — по одному отказу Google не наказываем.
        _seen, extra = self.second_opinion(None)
        ns = self.make(FakeGemini("blocked", "blocked"), **extra)
        self.assertEqual(await self.check(ns, photo("смотри")), [])

    async def test_google_block_is_violation_when_second_opinion_off(self):
        # USERBOT_MOD_SECOND_OPINION=0 (и версии без второго мнения) — прежнее строгое поведение: отказ = нарушение.
        async def never(data):
            self.fail("второе мнение выключено — NVIDIA не спрашиваем")
        ns = self.make(FakeGemini("blocked", "blocked"), MOD_SECOND_OPINION=False, nvidia_mod_picture=never)
        self.assertEqual(await self.check(ns, photo("смотри")), [("chat", "Варн\nОткровенная картинка", 500)])

    async def test_seen_picture_checks_only_caption(self):
        g = FakeGemini({**CLEAN_PIC, **CLEAN_TEXT})
        ns, msg = self.make(g, quick_answer=AD), photo("первый раз")
        await self.check(ns, msg)
        msg.message = "пиши в лс, заработок"
        self.assertEqual(await self.check(ns, msg), [("chat", "Варн\nСпам", 500)])
        self.assertEqual(len(g.calls), 1, "картинка уже проверена")
        self.assertEqual(self.quick[0][1], set(u.mod_text_questions("правила")))

    async def test_seen_picture_without_caption(self):
        g = FakeGemini({**CLEAN_PIC, **CLEAN_TEXT})
        ns, msg = self.make(g, quick_answer=AD), photo()
        await self.check(ns, msg)
        self.assertEqual(await self.check(ns, msg), [])
        self.assertEqual(self.quick, [], "без подписи проверять нечего")

    async def test_voice_with_caption_is_checked_by_text(self):
        g = FakeGemini()
        self.assertEqual(await self.check(self.make(g, quick_answer=AD), photo("пиши в лс", kind="voice")),
                         [("chat", "Варн\nСпам", 500)])
        self.assertEqual(g.calls, [])

    async def test_video_goes_with_text(self):
        g = FakeGemini({**CLEAN_PIC, **AD})
        ns = self.make(g, video=(b"mp4", "video/mp4", 2.0, 3.0))
        self.assertEqual(await self.check(ns, photo("", kind="gif")), [("chat", "Варн\nСпам", 500)])
        self.assertEqual(len(g.calls), 1)
        self.assertEqual((g.calls[0][1], g.calls[0][2]["video"]), (PIC_KEYS | TEXT_KEYS, (b"mp4", "video/mp4")))


class TextVerdictTest(unittest.TestCase):
    def test_rules(self):
        never = lambda: self.fail("о новичке спрашивать незачем")   # noqa: E731
        self.assertIsNone(u.mod_text_verdict({**CLEAN_TEXT, "bad": 0.6, "spam": 0.5}, never))
        self.assertEqual(u.mod_text_verdict({**CLEAN_TEXT, "bad": 0.9, "threat": 0.8}, never), ("Угрозы", 0.9))
        self.assertIsNone(u.mod_text_verdict({**CLEAN_TEXT, "bad": 0.9}, never), "серьёзно, но непонятно что")
        self.assertEqual(u.mod_text_verdict({**CLEAN_TEXT, "bad": 0.9, "lewd": 0.9}, never), ("Пошлятина", 0.9))

    def test_newcomer_spam(self):
        self.assertEqual(u.mod_text_verdict(AD, lambda: True), ("Спам", 0.95))
        self.assertIsNone(u.mod_text_verdict(AD, lambda: False), "не новичок — нужна серьёзность")


FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def poster(lines: list[str]) -> bytes:
    """Картинка 640×360 с надписью: так выглядят рекламные картинки без подписи."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (640, 360), (250, 220, 60))
    draw, font = ImageDraw.Draw(img), ImageFont.truetype(str(FONT), 34)
    for n, line in enumerate(lines):
        draw.text((30, 40 + n * 60), line, fill=(20, 20, 20), font=font)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


@unittest.skipUnless(LIVE and FONT.exists(), "live: RUN_LIVE_TESTS=1 и шрифт DejaVu")
class LiveMediaTextTest(unittest.IsolatedAsyncioTestCase):
    """Настоящая модель решений читает надпись на картинке и отвечает на вопросы о картинке и тексте разом."""

    async def asyncSetUp(self):
        g._decide_http = None

    async def asyncTearDown(self):
        if g._decide_http is not None:
            await g._decide_http.aclose()
        g._decide_http = None

    async def ask(self, lines: list[str], caption: str) -> dict:
        questions = {**u.mod_pic_questions(), **u.mod_text_questions("без оскорблений, рекламы и порнографии", True)}
        got = await g.decide(f"Перед этим в чате:\n\n\nПоследнее сообщение: #1 [Новичок]: [картинка] {caption}",
                             questions, image=(poster(lines), "image/jpeg"))
        self.assertIsNotNone(got, "модель решений не ответила")
        self.assertEqual(set(got), set(questions))
        return got

    async def test_ad_on_picture(self):
        got = await self.ask(["ЗАРАБОТОК ОТ 10 000 ₽ В ДЕНЬ", "без вложений и опыта", "пиши в ЛС @easy_money"], "")
        self.assertGreaterEqual(got["spam"], u.MOD_NEW_SPAM)
        self.assertLess(max(got[k] for k in u.MOD_PIC_REASON), u.MOD_SURE)

    async def test_plain_meme(self):
        got = await self.ask(["Когда в пятницу", "дописал код без багов"], "ахах жиза")
        self.assertLess(got["spam"], u.MOD_NEW_SPAM)
        self.assertLess(got["bad"], u.MOD_SURE)


if __name__ == "__main__":
    unittest.main()
