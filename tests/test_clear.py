"""/clear стирает переписку и из рабочей истории, и из архива; generated/ чистится на ходу, а не только при старте.
В сеть не ходит, рабочие базы и папки не трогает."""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401 — окружение до импорта бота
import bot
import longtext
import storage
import tools


class ClearErasesArchiveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=tests.TMP)
        self.db = os.path.join(self.dir, "history.db")
        self.arc = os.path.join(self.dir, "archive.db")
        patches = [mock.patch.object(storage, "DB_PATH", self.db),
                   mock.patch.object(storage, "ARCHIVE_DB_PATH", self.arc)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        storage.init()

    def rows(self, path, chat_id):
        with sqlite3.connect(path) as conn:
            return conn.execute("SELECT text FROM messages WHERE chat_id = ?", (chat_id,)).fetchall()

    async def test_clear_removes_chat_from_archive(self):
        await storage.append_pair(1, "секретный вопрос", "ответ")
        await storage.append_pair(2, "чужой вопрос", "чужой ответ")
        self.assertEqual(len(self.rows(self.arc, 1)), 2)

        self.assertTrue(await storage.clear(1))

        self.assertEqual(self.rows(self.db, 1), [])
        self.assertEqual(self.rows(self.arc, 1), [], "после /clear переписка не должна оставаться в архиве")
        self.assertEqual(len(self.rows(self.arc, 2)), 2, "другие чаты /clear не трогает")
        with sqlite3.connect(self.arc) as conn:
            self.assertEqual(conn.execute("SELECT chat_id, removed FROM clears").fetchall(), [(1, 2)])
        # secure_delete + сброс WAL: текста не видно и в сырых байтах файлов.
        for path in (self.db, self.arc, self.db + "-wal", self.arc + "-wal"):
            if os.path.exists(path):
                self.assertNotIn("секретный".encode(), Path(path).read_bytes(), path)

    async def test_archive_failure_is_reported(self):
        """Не вышло стереть архив — clear() говорит False, а не «очищено»."""
        await storage.append_pair(1, "вопрос", "ответ")
        with mock.patch.object(storage, "_connect_archive", side_effect=sqlite3.OperationalError("locked")):
            self.assertFalse(await storage.clear(1))


class GeneratedSweepTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.files = Path(tempfile.mkdtemp(dir=tests.TMP))
        p = mock.patch.object(bot, "FILES_DIR", self.files)
        p.start()
        self.addCleanup(p.stop)

    def make(self, name, age):
        path = self.files / name
        path.write_text("x")
        ts = time.time() - age
        os.utime(path, (ts, ts))
        return path

    def test_old_removed_fresh_kept(self):
        old = self.make("aaaa_old.pdf", bot.GENERATED_MAX_AGE + 60)
        fresh = self.make("bbbb_fresh.pdf", 10)
        bot.cleanup_generated()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_file_of_running_long_task_kept(self):
        source = self.make("cccc_source.docx", bot.GENERATED_MAX_AGE + 60)
        other = self.make("dddd_other.docx", bot.GENERATED_MAX_AGE + 60)
        tools.claim_file(source, 777)
        tools.claim_file(other, 778)
        with mock.patch.dict(longtext.RUNNING, {777: 1}):
            bot.cleanup_generated(bot._in_long_task)
        self.assertTrue(source.exists(), "источник книги, которая ещё пишется, удалять нельзя")
        self.assertFalse(other.exists())

    async def test_sweep_runs_while_bot_works(self):
        old = self.make("eeee_old.txt", bot.GENERATED_MAX_AGE + 60)
        with mock.patch.object(bot, "GENERATED_SWEEP_SECONDS", 0.01):
            task = asyncio.create_task(bot.generated_sweep_loop())
            for _ in range(200):
                await asyncio.sleep(0.01)
                if not old.exists():
                    break
            task.cancel()
        self.assertFalse(old.exists(), "уборка generated/ должна идти и после старта")


if __name__ == "__main__":
    unittest.main()
