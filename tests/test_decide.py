"""gemini_client.decide(): что уходит в модель решений и как читаются её ответы и отказы."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from tests import LIVE
from tests.support import HAVE_FFMPEG, make_clip
import gemini_client as g


class DecideTest(unittest.IsolatedAsyncioTestCase):
    """Без сети: ответы Google подставляет MockTransport."""

    async def asyncSetUp(self):
        self.sent: list[tuple[str, dict]] = []
        self.replies: list[tuple[int, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.sent.append((request.headers["x-goog-api-key"], json.loads(request.content)))
            status, body = self.replies.pop(0) if self.replies else (500, "нет ответа")
            return httpx.Response(status, json=body) if isinstance(body, dict) else httpx.Response(status, text=body)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        for name, value in (("GEMINI_KEYS", ["k1", "k2", "k3"]), ("_decide_http", http), ("_decide_next", 0),
                            ("_key_dead", {}), ("_track", lambda *a, **k: None)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_answers(self):
        self.replies = [(200, {"answers": {"a": {"noul": 0.9}, "b": {"noul": 0.1}}})]
        got = await g.decide("текст", {"a": "Вопрос А?", "b": "Вопрос Б?"})
        self.assertEqual(got, {"a": 0.9, "b": 0.1})
        self.assertFalse(g.decide_blocked.get())
        body = self.sent[0][1]
        self.assertEqual(body["model"], g.DECISION_MODEL)
        self.assertEqual(body["input"], "текст")
        self.assertEqual(body["questions"]["a"], {"type": "noul", "instructions": "Вопрос А?"})

    async def test_video_is_sent_whole_frames_only(self):
        self.replies = [(200, {"answers": {"q": {"noul": 0.2}}}), (200, {"answers": {"q": {"noul": 0.2}}})]
        await g.decide("ролик", {"q": "?"}, video=(b"\x00\x01video", "video/mp4"), fps=2.0)
        part = self.sent[0][1]["input"][1]
        self.assertEqual(part, {"type": "video", "mime_type": "video/mp4",
                                "data": base64.b64encode(b"\x00\x01video").decode(),
                                "processing": {"type": "static", "content_layers": ["frames"], "fps": 2.0}})
        await g.decide("ролик", {"q": "?"}, video=(b"v", "video/webm"))
        self.assertNotIn("fps", self.sent[1][1]["input"][1]["processing"])

    async def test_image(self):
        self.replies = [(200, {"answers": {"q": {"noul": 0.7}}})]
        self.assertEqual(await g.decide("", {"q": "?"}, image=(b"jpg", "image/jpeg")), {"q": 0.7})
        self.assertEqual(self.sent[0][1]["input"],
                         [{"type": "text", "text": "Картинка:"},
                          {"type": "image", "mime_type": "image/jpeg", "data": base64.b64encode(b"jpg").decode()}])

    async def test_block_reason_in_200_is_a_block(self):
        self.replies = [(200, {"answers": {}, "prompt_feedback": {"block_reason": "OTHER"}})]
        self.assertIsNone(await g.decide("ролик", {"q": "?"}))
        self.assertTrue(g.decide_blocked.get())
        self.assertEqual(len(self.sent), 1, "после отказа другие ключи не пробуем")

    async def test_400_blocked_and_other_400(self):
        self.replies = [(400, "Input blocked by safety filters")]
        self.assertIsNone(await g.decide("x", {"q": "?"}))
        self.assertTrue(g.decide_blocked.get())
        self.replies = [(400, "Invalid argument: mime_type")]
        self.assertIsNone(await g.decide("x", {"q": "?"}))
        self.assertFalse(g.decide_blocked.get())

    async def test_tries_limits_keys(self):
        self.replies = [(429, "quota")] * 3
        self.assertIsNone(await g.decide("x", {"q": "?"}, tries=2))
        self.assertEqual([key for key, _ in self.sent], ["k1", "k2"])
        self.assertFalse(g.decide_blocked.get())

    async def test_next_key_after_quota(self):
        self.replies = [(429, "quota"), (200, {"answers": {"q": {"noul": 0.4}}})]
        self.assertEqual(await g.decide("x", {"q": "?"}), {"q": 0.4})
        self.assertEqual([key for key, _ in self.sent], ["k1", "k2"])


@unittest.skipUnless(LIVE and HAVE_FFMPEG, "live: RUN_LIVE_TESTS=1 и ffmpeg")
class LiveDecideTest(unittest.IsolatedAsyncioTestCase):
    """Настоящая модель решений: ролик целиком видит кадр, которого нет в превью."""

    QUESTION = {"red": "Хотя бы в одном кадре видео есть красный прямоугольник?"}

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.clip, cls.first = make_clip(Path(folder.name))

    async def asyncSetUp(self):
        g._decide_http = None   # своё соединение в цикле событий этого теста

    async def asyncTearDown(self):
        if g._decide_http is not None:
            await g._decide_http.aclose()
        g._decide_http = None

    async def test_whole_clip_sees_late_frame(self):
        got = await g.decide("Видео из группового чата.", self.QUESTION, video=(self.clip, "video/mp4"), fps=2.0,
                             timeout=45, tries=2)
        self.assertIsNotNone(got, "модель решений не ответила")
        self.assertGreater(got["red"], 0.8)

    async def test_first_frame_alone_does_not(self):
        got = await g.decide("Кадр из видео.", {"red": "На изображении есть красный прямоугольник?"},
                             image=(self.first, "image/jpeg"))
        self.assertIsNotNone(got, "модель решений не ответила")
        self.assertLess(got["red"], 0.5)


if __name__ == "__main__":
    unittest.main()
