"""Мелкие правки: настройки админки без nan, напоминания (длина, 29 февраля), ответы на служебные запросы юзербота."""
import importlib.util
import pathlib
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import tests  # noqa: F401 — окружение тестов до импорта tools и userbot
import tools
import userbot as u

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_schema():
    # Сама схема от flask не зависит, а пакет botadmin тянет его за собой — грузим файл напрямую.
    spec = importlib.util.spec_from_file_location("settings_schema_for_tests",
                                                  ROOT / "admin/botadmin/settings_schema.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SettingsSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = _load_schema()

    def test_non_finite_numbers_rejected(self):
        for bad in ("nan", "NaN", "inf", "-inf", float("nan"), float("inf")):
            self.assertIsNone(self.s._store("USERBOT_CHANCE", bad), bad)
        self.assertEqual(self.s._store("USERBOT_CHANCE", "40"), "0.4")
        self.assertEqual(self.s._store("USERBOT_CHANCE", "250"), "1", "обычные числа по-прежнему ограничиваются")

    def test_stored_nan_shows_default(self):
        dflt = self.s._SET["USERBOT_CHANCE"][3]
        self.assertEqual(self.s._show("USERBOT_CHANCE", "nan"), dflt)
        self.assertEqual(self.s._show("USERBOT_CHANCE", "inf"), dflt)
        self.assertEqual(self.s._show("USERBOT_CHANCE", "0.05"), 5.0)


class _Now(datetime):
    """datetime с подменённым «сейчас»: 15.12.2026 12:00 по Москве."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 15, 12, 0, tzinfo=tz)


class ReminderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.zone = ZoneInfo("Europe/Moscow")
        p = mock.patch.object(tools, "datetime", _Now)
        p.start()
        self.addCleanup(p.stop)

    def test_leap_day_without_year_goes_to_next_leap_year(self):
        when = tools._parse_when("29.02 10:00", self.zone)
        self.assertEqual((when.year, when.month, when.day, when.hour), (2028, 2, 29, 10))

    def test_short_formats_still_work(self):
        self.assertEqual(tools._parse_when("20.12 09:30", self.zone).replace(tzinfo=None), datetime(2026, 12, 20, 9, 30))
        self.assertEqual(tools._parse_when("18:00", self.zone).replace(tzinfo=None), datetime(2026, 12, 15, 18, 0))
        self.assertEqual(tools._parse_when("2027-01-02 08:00", self.zone).replace(tzinfo=None),
                         datetime(2027, 1, 2, 8, 0))
        self.assertIsNone(tools._parse_when("31.02 10:00", self.zone), "такой даты нет ни в каком году")
        self.assertIsNone(tools._parse_when("завтра", self.zone))

    async def test_too_long_text_is_refused(self):
        token = tools._current_chat.set(42)
        self.addCleanup(tools._current_chat.reset, token)
        add = mock.AsyncMock(return_value=1)
        with mock.patch("storage.add_reminder", add):
            out = await tools.set_reminder("а" * 5000, minutes=10)
            self.assertIn("слишком длинный", out)
            add.assert_not_called()
            # Ровно на пределе — проходит: вместе с «Напоминание: » влезает в одно сообщение Telegram.
            text = "б" * tools._REMINDER_TEXT_MAX
            self.assertEqual(len("Напоминание: " + text), 4096)
            await tools.set_reminder(text, minutes=10)
            add.assert_awaited_once()


class CtlAnswerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = pathlib.Path(tmp.name)

    def test_answer_written_and_request_removed(self):
        req = self.box / "abc.req.json"
        req.write_text("{}", encoding="utf-8")
        u._ctl_answer(req, '{"ok": true}')
        self.assertEqual((self.box / "abc.res.json").read_text(encoding="utf-8"), '{"ok": true}')
        self.assertFalse(req.exists())

    def test_write_error_does_not_raise(self):
        # Раньше ошибка записи роняла весь ctl_loop, и админка до перезапуска считала бота глухим.
        req = self.box / "abc.req.json"
        req.write_text("{}", encoding="utf-8")
        with mock.patch.object(pathlib.Path, "write_text", side_effect=OSError("No space left on device")), \
                self.assertLogs(u.log, "WARNING"):
            u._ctl_answer(req, "{}")
        self.assertFalse(req.exists(), "запрос не должен разбираться заново каждую секунду")
        self.assertEqual(list(self.box.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
