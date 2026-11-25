"""Модерация роликов: что смотрим целиком, как режем кадры и как собираем оценки по кадрам."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import LIVE
from tests.support import HAVE_FFMPEG, make_clip
import gemini_client as g
import userbot as u

VIDEO = b"\x00\x00\x00\x18ftypmp42 fake video"


class File:
    def __init__(self, mime, size, duration=None):
        self.mime_type, self.size, self.duration = mime, size, duration


class Msg:
    """То, что mod_video читает у сообщения Telethon."""

    def __init__(self, kind, mime, size, duration=None, fail=False, data=VIDEO):
        self.id = 1
        self.video = self.video_note = self.gif = self.sticker = self.photo = None
        setattr(self, kind, object())
        self.file = File(mime, size, duration)
        self.fail, self.data, self.downloads = fail, data, 0

    async def download_media(self, *_a, **_k):
        self.downloads += 1
        if self.fail:
            raise ConnectionError("обрыв")
        return self.data


class ModVideoTest(unittest.IsolatedAsyncioTestCase):
    async def test_which_clips_go_whole(self):
        big = u.MOD_VIDEO_MAX + 1
        cases = [
            ("гифка 3 с", Msg("gif", "video/mp4", 200_000, 3), ("video/mp4", 2.0)),
            ("видео 60 с", Msg("video", "video/mp4", 5_000_000, 60), ("video/mp4", 1.0)),
            ("видео без длительности", Msg("video", "video/mp4", 5_000_000, None), ("video/mp4", 2.0)),
            ("кружок", Msg("video_note", "video/mp4", 1_000_000, 20), ("video/mp4", 2.0)),
            ("видеостикер webm", Msg("sticker", "video/webm", 100_000, 3), ("video/webm", 2.0)),
            ("mov из файла", Msg("video", "video/quicktime", 1_000_000, 10), ("video/mov", 2.0)),
            ("крупнее предела", Msg("video", "video/mp4", big, 100), None),
            ("анимированный tgs", Msg("sticker", "application/x-tgsticker", 30_000, 3), None),
            ("статичный стикер", Msg("sticker", "image/webp", 30_000), None),
            ("фото", Msg("photo", "image/jpeg", 100_000), None),
            ("mkv", Msg("video", "video/x-matroska", 1_000_000, 10), None),
            ("обрыв скачивания", Msg("gif", "video/mp4", 200_000, 3, fail=True), None),
            ("скачалось пусто", Msg("gif", "video/mp4", 200_000, 3, data=b""), None),
        ]
        for name, msg, want in cases:
            with self.subTest(name):
                got = await u.mod_video(msg)
                self.assertEqual(got and (got[1], got[2]), want)
                if want:
                    self.assertEqual(got[0], VIDEO)
                if name in ("крупнее предела", "анимированный tgs", "статичный стикер", "фото", "mkv"):
                    self.assertEqual(msg.downloads, 0, "лишнее скачивание")

    def test_questions_for_video_ask_about_any_frame(self):
        image, video = u.mod_pic_questions(), u.mod_pic_questions(video=True)
        self.assertEqual(set(image), {"nsfw", "gore", "hate"})
        self.assertEqual(set(video), set(image))
        self.assertTrue(all(q.startswith("На изображении") for q in image.values()))
        self.assertTrue(all(q.startswith("Хотя бы в одном кадре видео") for q in video.values()))


class FramesDecideTest(unittest.IsolatedAsyncioTestCase):
    """mod_frames_decide без сети: кадры и ответы модели подставные."""

    CLIP = (VIDEO, "video/mp4", 2.0, 4.0)

    def setUp(self):
        self.asked: list[bytes] = []

    def use(self, frames, answers):
        async def fake_frames(video, duration=0, n=0):
            self.assertEqual((video, duration), (VIDEO, 4.0))
            return frames

        async def fake_decide(text, questions, image=None, **_kw):
            self.assertEqual(questions, u.mod_pic_questions())
            self.assertEqual(image[1], "image/jpeg")
            self.asked.append(image[0])
            got = answers[image[0]]
            if got == "blocked":
                g.decide_blocked.set(True)
                return None
            return got

        for target, name, value in ((u, "mod_video_frames", fake_frames), (g, "decide", fake_decide)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_worst_score_per_question(self):
        self.use([b"f1", b"f2", b"f3"], {b"f1": {"nsfw": 0.1, "gore": 0.7, "hate": 0.2},
                                         b"f2": {"nsfw": 0.6, "gore": 0.1, "hate": 0.0},
                                         b"f3": {"nsfw": 0.3, "gore": 0.2, "hate": 0.1}})
        self.assertEqual(await u.mod_frames_decide(self.CLIP), {"nsfw": 0.6, "gore": 0.7, "hate": 0.2})
        self.assertFalse(g.decide_blocked.get())

    async def test_blocked_frame_stops_and_reports_block(self):
        self.use([b"f1", b"f2", b"f3"], {b"f1": {"nsfw": 0.1, "gore": 0.0, "hate": 0.0}, b"f2": "blocked"})
        self.assertIsNone(await u.mod_frames_decide(self.CLIP))
        self.assertTrue(g.decide_blocked.get())
        self.assertEqual(self.asked, [b"f1", b"f2"])

    async def test_model_unavailable_is_not_a_block(self):
        self.use([b"f1"], {b"f1": None})
        g.decide_blocked.set(True)   # от прошлой проверки: mod_frames_decide должна сбросить
        self.assertIsNone(await u.mod_frames_decide(self.CLIP))
        self.assertFalse(g.decide_blocked.get())

    async def test_no_frames(self):
        self.use([], {})
        self.assertIsNone(await u.mod_frames_decide(self.CLIP))
        self.assertFalse(g.decide_blocked.get())
        self.assertEqual(self.asked, [])


@unittest.skipUnless(HAVE_FFMPEG, "нужны ffmpeg и ffprobe")
class VideoFramesTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.clip, cls.first = make_clip(Path(folder.name))

    async def test_frames_spread_over_clip(self):
        before = set(u.DATA.iterdir())
        frames = await u.mod_video_frames(self.clip, 0, 6)
        self.assertEqual(len(frames), 6)
        self.assertTrue(all(f.startswith(b"\xff\xd8") for f in frames), "кадры должны быть JPEG")
        self.assertEqual(frames[0], frames[1], "первые кадры одинаково белые")
        self.assertNotEqual(frames[0], frames[-1], "последний кадр — с красным квадратом")
        self.assertEqual(set(u.DATA.iterdir()), before, "временные файлы остались")

    async def test_default_frame_count(self):
        self.assertEqual(len(await u.mod_video_frames(self.clip)), u.MOD_VIDEO_FRAMES)

    async def test_garbage_gives_no_frames(self):
        self.assertEqual(await u.mod_video_frames(b"not a video" * 100, 0), [])


@unittest.skipUnless(LIVE and HAVE_FFMPEG, "live: RUN_LIVE_TESTS=1 и ffmpeg")
class LiveFramesDecideTest(unittest.IsolatedAsyncioTestCase):
    """Настоящая модель решений: безобидный ролик по кадрам проходит, ни один кадр не отклонён."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.clip, _ = make_clip(Path(folder.name))

    async def asyncSetUp(self):
        g._decide_http = None

    async def asyncTearDown(self):
        if g._decide_http is not None:
            await g._decide_http.aclose()
        g._decide_http = None

    async def test_harmless_clip(self):
        got = await u.mod_frames_decide((self.clip, "video/mp4", 2.0, 4.0))
        self.assertFalse(g.decide_blocked.get(), "Google отклонил кадр безобидного ролика")
        self.assertIsNotNone(got, "модель решений не ответила")
        self.assertLess(max(got.values()), 0.5, got)


if __name__ == "__main__":
    unittest.main()
