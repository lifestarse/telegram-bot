"""Chromium, ffmpeg и Tesseract на чужих данных — не от root: обёртка lowpriv и браузер в отдельной службе."""
import asyncio
import json
import os
import pwd
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import HAVE_FFMPEG, make_clip
import browser
import lowpriv
import ocr_local
import userbot as u


def which_all(name):
    return f"/usr/bin/{name}"


def clear_caches(test):
    lowpriv.account.cache_clear()
    lowpriv.bwrap_ok.cache_clear()
    test.addCleanup(lowpriv.account.cache_clear)
    test.addCleanup(lowpriv.bwrap_ok.cache_clear)


class AccountTest(unittest.TestCase):
    def setUp(self):
        clear_caches(self)

    def test_not_root_needs_no_drop(self):
        with mock.patch.object(os, "geteuid", return_value=1000):
            self.assertIsNone(lowpriv.account())

    def test_missing_user_falls_back_with_warning(self):
        with mock.patch.object(os, "geteuid", return_value=0), \
                mock.patch.object(lowpriv.pwd, "getpwnam", side_effect=KeyError("нет")), \
                self.assertLogs("lowpriv", "WARNING") as logs:
            self.assertIsNone(lowpriv.account())
        self.assertIn("useradd", logs.output[0])

    def test_root_uid_is_refused(self):
        fake = SimpleNamespace(pw_uid=0, pw_gid=0)
        with mock.patch.object(os, "geteuid", return_value=0), \
                mock.patch.object(lowpriv.pwd, "getpwnam", return_value=fake), self.assertLogs("lowpriv", "WARNING"):
            self.assertIsNone(lowpriv.account())

    def test_user_found(self):
        fake = SimpleNamespace(pw_uid=999, pw_gid=998)
        with mock.patch.object(os, "geteuid", return_value=0), \
                mock.patch.object(lowpriv.pwd, "getpwnam", return_value=fake), \
                mock.patch.object(lowpriv.shutil, "which", which_all):
            self.assertEqual(lowpriv.account(), (999, 998))


class CmdTest(unittest.TestCase):
    def setUp(self):
        clear_caches(self)

    def test_drop_and_limits(self):
        with mock.patch.object(lowpriv, "account", return_value=(999, 998)), \
                mock.patch.object(lowpriv, "bwrap_ok", return_value=False), \
                mock.patch.object(lowpriv.shutil, "which", which_all):
            argv = lowpriv.cmd(["ffmpeg", "-i", "x"], cpu=30, mem_mb=512, fsize_mb=8)
        self.assertEqual(argv[0], "prlimit")
        self.assertIn("--cpu=30", argv)
        self.assertIn(f"--as={512 << 20}", argv)
        self.assertIn(f"--fsize={8 << 20}", argv)
        s = argv.index("setpriv")
        self.assertGreater(s, argv.index("--cpu=30"), "лимиты ставятся до смены пользователя")
        self.assertIn("--reuid=999", argv)
        self.assertIn("--regid=998", argv)
        self.assertIn("--clear-groups", argv)
        self.assertIn("--no-new-privs", argv)
        self.assertIn("--nproc=1024", argv)
        self.assertEqual(argv[-3:], ["ffmpeg", "-i", "x"])
        e = argv.index("env")
        self.assertGreater(e, s, "окружение чистится уже после смены пользователя")
        self.assertEqual(argv[e + 1:e + 5], ["-i", "-C", "/", "--"])

    def test_bwrap_mode(self):
        with mock.patch.object(lowpriv, "account", return_value=(999, 998)), \
                mock.patch.object(lowpriv, "bwrap_ok", return_value=True), \
                mock.patch.object(lowpriv.shutil, "which", which_all):
            argv = lowpriv.cmd(["ffmpeg", "-i", "/tmp/media_x/src"], wd="/tmp/media_x", env={"OMP_THREAD_LIMIT": "1"})
        self.assertEqual(argv[0], "prlimit")
        b, s = argv.index("bwrap"), argv.index("setpriv")
        self.assertLess(b, s, "bwrap от root, setpriv уже внутри")
        for flag in ("--unshare-pid", "--unshare-net", "--die-with-parent", "--clearenv", "--new-session"):
            self.assertIn(flag, argv)
        i = argv.index("--bind")
        self.assertEqual(argv[i + 1:i + 3], ["/tmp/media_x", "/tmp/media_x"])
        self.assertNotIn("/opt", argv[b:s], "файлы ботов внутрь не пробрасываются")
        envs = {argv[j + 1]: argv[j + 2] for j in range(b, s) if argv[j] == "--setenv"}
        self.assertEqual(envs["OMP_THREAD_LIMIT"], "1")
        self.assertEqual(envs["HOME"], "/tmp/media_x")
        self.assertEqual(argv[-3:], ["ffmpeg", "-i", "/tmp/media_x/src"])

    def test_child_env_drops_secrets(self):
        with mock.patch.dict(os.environ, {"TG_API_HASH": "s3cr3t", "GEMINI_API_KEY": "k", "TESSDATA_PREFIX": "/t"}):
            env = lowpriv.child_env("/tmp/w", {"OMP_THREAD_LIMIT": "1"})
        self.assertNotIn("TG_API_HASH", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(env["TESSDATA_PREFIX"], "/t")
        self.assertEqual(env["HOME"], "/tmp/w")
        self.assertIn("/usr/bin", env["PATH"])

    def test_fallback_keeps_limits(self):
        with mock.patch.object(lowpriv, "account", return_value=None), \
                mock.patch.object(lowpriv.shutil, "which", which_all):
            argv = lowpriv.cmd(["tesseract", "stdin", "stdout"])
        self.assertEqual(argv[0], "prlimit")
        self.assertNotIn("setpriv", argv)
        self.assertNotIn("--nproc=1024", argv)
        self.assertIn("env", argv, "и без пользователя ключи из .env программе не достаются")
        self.assertEqual(argv[-3:], ["tesseract", "stdin", "stdout"])

    def test_nothing_available_runs_as_before(self):
        with mock.patch.object(lowpriv, "account", return_value=None), \
                mock.patch.object(lowpriv.shutil, "which", return_value=None):
            self.assertEqual(lowpriv.cmd(["ffprobe", "x"]), ["ffprobe", "x"])


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_workdir_belongs_to_sandbox_user(self):
        with mock.patch.object(lowpriv, "account", return_value=(999, 998)), \
                mock.patch.object(lowpriv.os, "chown") as chown:
            with lowpriv.workdir() as d:
                self.assertTrue(d.is_dir())
                chown.assert_called_once_with(str(d), 999, 998)
        self.assertFalse(d.exists(), "рабочая папка должна удаляться")

    def test_stage_bytes_and_path(self):
        src = self.dir / "in.bin"
        src.write_bytes(b"abc")
        self.assertEqual(lowpriv.stage(src, self.dir, "a").read_bytes(), b"abc")
        staged = lowpriv.stage(b"xyz", self.dir, "b")
        self.assertEqual(staged.read_bytes(), b"xyz")
        self.assertEqual(staged.stat().st_mode & 0o777, 0o644, "программа без прав должна его прочитать")

    def test_stage_does_not_follow_planted_link(self):
        secret = self.dir / "secret"
        secret.write_bytes(b"keep")
        (self.dir / "clip").symlink_to(secret)
        with self.assertRaises(OSError):
            lowpriv.stage(b"evil", self.dir, "clip")
        self.assertEqual(secret.read_bytes(), b"keep")

    def test_read_out_refuses_links(self):
        secret = self.dir / "secret"
        secret.write_bytes(b"TOKEN=1")
        (self.dir / "f0.jpg").symlink_to(secret)
        self.assertIsNone(lowpriv.read_out(self.dir / "f0.jpg"))
        self.assertIsNone(lowpriv.read_out(self.dir / "missing.jpg"))
        self.assertIsNone(lowpriv.read_out(self.dir), "папка — не результат")
        (self.dir / "ok.jpg").write_bytes(b"\xff\xd8")
        self.assertEqual(lowpriv.read_out(self.dir / "ok.jpg"), b"\xff\xd8")
        self.assertFalse(lowpriv.collect(self.dir / "f0.jpg", self.dir / "out.jpg"))
        self.assertFalse((self.dir / "out.jpg").exists())


class CallSitesTest(unittest.TestCase):
    """Чужие данные идут в ffmpeg/ffprobe/Tesseract только через lowpriv.cmd."""

    def test_tesseract_goes_through_wrapper(self):
        seen = []

        def fake_run(argv, **kw):
            seen.append(argv)
            return SimpleNamespace(stdout=b"", returncode=0)

        with mock.patch.object(ocr_local.lowpriv, "cmd", side_effect=lambda a, **k: ["WRAP"] + a), \
                mock.patch.object(ocr_local.subprocess, "run", fake_run):
            ocr_local._tesseract(b"png")
        self.assertEqual(seen[0][0], "WRAP")
        self.assertIn("tesseract", seen[0])

    def test_no_bare_media_calls_left(self):
        """В userbot.py и ocr_local.py не осталось вызовов ffmpeg/ffprobe/tesseract мимо обёртки."""
        import re
        root = Path(__file__).resolve().parent.parent
        for name in ("userbot.py", "ocr_local.py"):
            text = (root / name).read_text(encoding="utf-8")
            for m in re.finditer(r"subprocess\.run,?\s*\(?\s*\[\s*\"(ffmpeg|ffprobe|nice|tesseract)\"", text):
                self.fail(f"{name}: прямой вызов {m.group(1)} без lowpriv.cmd")
            for m in re.finditer(r"subprocess\.run\(\s*\[\s*\"(ffmpeg|ffprobe|nice|tesseract)\"", text):
                self.fail(f"{name}: прямой вызов {m.group(1)} без lowpriv.cmd")


@unittest.skipUnless(HAVE_FFMPEG and hasattr(os, "geteuid") and os.geteuid() == 0 and shutil.which("setpriv"),
                     "нужны root, setpriv и ffmpeg")
class RealDropTest(unittest.IsolatedAsyncioTestCase):
    """По-настоящему от nobody: кадры режутся, а файлов бота программа не видит."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.clip, _first = make_clip(Path(folder.name))
        nobody = pwd.getpwnam("nobody")
        cls.patch = mock.patch.object(lowpriv, "account", return_value=(nobody.pw_uid, nobody.pw_gid))

    def setUp(self):
        clear_caches(self)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def run_wrapped(self, argv, **kw):
        import subprocess
        return subprocess.run(lowpriv.cmd(argv, **kw), capture_output=True, timeout=20)

    def test_secrets_from_env_do_not_reach_child(self):
        """Ключи из .env лежат в os.environ бота — программе на чужих данных их не видно (и в запасном режиме)."""
        for bw in (True, False):
            with self.subTest(bwrap=bw), mock.patch.dict(os.environ, {"FAKE_SECRET_TOKEN": "s3cr3t"}), \
                    mock.patch.object(lowpriv, "bwrap_ok", return_value=bw and lowpriv.bwrap_ok()):
                p = self.run_wrapped(["env"])
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNotIn(b"s3cr3t", p.stdout)
                self.assertIn(b"PATH=", p.stdout)

    def test_bwrap_hides_world_readable_files(self):
        """Файлы, которые читаются всеми (как сессия userbot_data/account.session 0644), в песочнице не видны."""
        if not lowpriv.bwrap_ok():
            self.skipTest("bwrap не работает")
        with tempfile.TemporaryDirectory(dir="/var/tmp") as d:
            os.chmod(d, 0o755)
            session = Path(d) / "account.session"
            session.write_bytes(b"SESSION")
            os.chmod(session, 0o644)
            self.assertNotEqual(self.run_wrapped(["cat", str(session)]).returncode, 0)
        p = self.run_wrapped(["sh", "-c", "ls /opt; ls /root; id -u"])
        self.assertNotIn(b"telegram-bot", p.stdout)
        self.assertIn(str(pwd.getpwnam("nobody").pw_uid).encode(), p.stdout)

    def test_workdir_visible_and_writable(self):
        if not lowpriv.bwrap_ok():
            self.skipTest("bwrap не работает")
        with lowpriv.workdir() as d:
            src = lowpriv.stage(b"abc", d, "in")
            p = self.run_wrapped(["sh", "-c", f"cat {src} > {d}/out"], wd=d)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(lowpriv.read_out(d / "out"), b"abc")
            other = Path(tempfile.mkdtemp())   # чужая рабочая папка рядом — не видна
            self.addCleanup(shutil.rmtree, other, True)
            self.assertNotEqual(self.run_wrapped(["ls", str(other)], wd=d).returncode, 0)

    def _leftovers(self, marker: str) -> list[str]:
        import subprocess
        ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout.splitlines()
        return [line for line in ps if line.strip() == f"sleep {marker}"]

    def test_background_children_die_with_program(self):
        """Отделившийся (setsid) процесс не переживает ни выход программы, ни таймаут."""
        import subprocess
        import time
        if not lowpriv.bwrap_ok():
            self.skipTest("bwrap не работает")
        self.run_wrapped(["sh", "-c", "setsid sleep 4311 & (sleep 4312 &); echo ok"])
        with self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run(lowpriv.cmd(["sh", "-c", "setsid sleep 4313 & sleep 4314"]), timeout=1)
        time.sleep(0.5)
        for marker in ("4311", "4312", "4313", "4314"):
            self.assertEqual(self._leftovers(marker), [], marker)

    async def test_frames_as_nobody(self):
        frames = await u.mod_video_frames(self.clip, 0, 3)
        self.assertEqual(len(frames), 3)
        self.assertTrue(all(f.startswith(b"\xff\xd8") for f in frames))

    async def test_file_in_closed_folder_is_staged(self):
        """Ролик лежит в закрытой папке бота (как userbot_data) — ffmpeg от nobody всё равно режет кадр."""
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o700)
            clip = Path(d) / "ocr_1_2.mp4"
            clip.write_bytes(self.clip)
            os.chmod(clip, 0o600)
            frame = await u._mid_frame(str(clip))
            self.assertTrue(frame and frame.startswith(b"\xff\xd8"))
            self.assertIsInstance(await asyncio.to_thread(ocr_local.video_text_sync, str(clip)), str)

    def test_cannot_read_bot_files(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:   # как .env: файл root с правами 0600
            secret = Path(d) / ".env"
            secret.write_text("TELEGRAM=secret")
            os.chmod(secret, 0o600)
            os.chmod(d, 0o755)
            p = subprocess.run(lowpriv.cmd(["cat", str(secret)]), capture_output=True, timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, b"", "непривилегированный процесс не должен читать файлы бота")


class FakeEngine:
    def __init__(self, connect_fails=0):
        self.launched, self.connected, self.connect_fails = [], [], connect_fails
        self.timeouts = []

    async def launch(self, **kw):
        self.launched.append(kw)
        return SimpleNamespace(is_connected=lambda: True, kind="local")

    async def connect(self, endpoint, headers=None, timeout=None):
        self.timeouts.append(timeout)
        if self.connect_fails:
            self.connect_fails -= 1
            raise ConnectionError("ECONNREFUSED")
        self.connected.append((endpoint, headers))
        return SimpleNamespace(is_connected=lambda: True, kind="remote")


class BrowserTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = FakeEngine()
        self.runs = []
        browser._browser = None
        browser._server_unit = browser._server_endpoint = None
        browser._playwright = SimpleNamespace(chromium=self.engine)
        self.addCleanup(setattr, browser, "_playwright", None)
        self.addCleanup(setattr, browser, "_browser", None)
        self.addCleanup(setattr, browser, "_server_unit", None)
        self.addCleanup(setattr, browser, "_server_endpoint", None)
        self.active = False
        secrets_dir = tempfile.TemporaryDirectory()
        self.addCleanup(secrets_dir.cleanup)
        patches = [mock.patch.object(browser, "BROWSER_ENGINE", "chromium"),
                   mock.patch.object(browser, "SECRET_DIR", Path(secrets_dir.name)),
                   mock.patch.object(browser.subprocess, "run", self.fake_run),
                   mock.patch.object(browser, "SERVER_START_SECONDS", 2)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, argv, **kw):
        self.runs.append(argv)
        if argv[0] == "systemd-run":
            self.active = self.systemd_ok
            return SimpleNamespace(returncode=0 if self.systemd_ok else 1, stdout="", stderr="Failed")
        if argv[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=0, stdout="active\n" if self.active else "inactive\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    systemd_ok = True

    def isolation(self, account=(999, 998), systemd="/usr/bin/systemd-run"):
        return [mock.patch.object(browser.lowpriv, "account", return_value=account),
                mock.patch.object(browser.shutil, "which", return_value=systemd)]

    async def get(self, patches):
        for p in patches:
            p.start()
        try:
            return await browser._get_browser()
        finally:
            for p in patches:
                p.stop()

    async def test_isolated_service(self):
        b = await self.get(self.isolation())
        self.assertEqual(b.kind, "remote")
        self.assertEqual(self.engine.launched, [], "в процессе бота Chromium не запускается")
        run = next(a for a in self.runs if a[0] == "systemd-run")
        self.assertIn(f"User={browser.lowpriv.SANDBOX_USER}", run)
        self.assertIn(f"MemoryMax={browser.BROWSER_MEMORY_MAX}", run)
        self.assertIn("ProtectHome=tmpfs", run)
        self.assertIn("TemporaryFileSystem=/opt:ro", run)
        self.assertIn("run-server", run)
        self.assertEqual(run[run.index("--host") + 1], "127.0.0.1")
        endpoint, headers = self.engine.connected[0]
        self.assertNotIn("--path", run)
        cred = next(a for a in run if a.startswith("LoadCredential=wspath:"))
        secret = Path(cred.split(":", 1)[1])
        path = secret.read_text()
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertTrue(endpoint.endswith(path) and len(path) > 20, "случайный путь — как пароль")
        self.assertFalse(any(path in a for a in run), "секретного пути нет в командной строке (/proc/*/cmdline)")
        self.assertNotIn("$", run[run.index("-e") + 1], "systemd подставил бы переменные")
        opts = json.loads(headers["x-playwright-launch-options"])
        self.assertIn("--disable-blink-features=AutomationControlled", opts["args"])
        self.assertTrue(opts["headless"])

    async def test_waits_for_service(self):
        self.engine.connect_fails = 2
        b = await self.get(self.isolation())
        self.assertEqual(b.kind, "remote")
        limit = browser.SERVER_START_SECONDS * 1000
        self.assertTrue(all(t <= limit for t in self.engine.timeouts), "попытка не дольше общего срока")
        self.assertLess(self.engine.timeouts[-1], self.engine.timeouts[0], "каждой — только остаток срока")

    async def test_reuses_running_service(self):
        await self.get(self.isolation())
        browser._browser = None   # браузер упал, служба жива
        await self.get(self.isolation())
        self.assertEqual(sum(a[0] == "systemd-run" for a in self.runs), 1)
        self.assertEqual(len(self.engine.connected), 2)

    async def test_no_user_falls_back(self):
        b = await self.get(self.isolation(account=None))
        self.assertEqual(b.kind, "local")
        self.assertFalse(any(a[0] == "systemd-run" for a in self.runs))
        self.assertIn("--no-sandbox", self.engine.launched[0]["args"])

    async def test_systemd_failure_falls_back(self):
        self.systemd_ok = False
        with self.assertLogs("browser", "WARNING"):
            b = await self.get(self.isolation())
        self.assertEqual(b.kind, "local")
        self.assertEqual(len(self.engine.launched), 1)

    async def test_disabled_by_setting(self):
        with mock.patch.object(browser, "BROWSER_ISOLATED", False):
            b = await self.get(self.isolation())
        self.assertEqual(b.kind, "local")

    async def test_shutdown_stops_service(self):
        await self.get(self.isolation())
        unit = browser._server_unit
        browser._browser = SimpleNamespace(close=mock.AsyncMock())
        browser._playwright = SimpleNamespace(stop=mock.AsyncMock())
        secret = browser._secret_file(unit)
        self.assertTrue(secret.exists())
        await browser.shutdown()
        self.assertIn(["systemctl", "stop", unit], self.runs)
        self.assertIsNone(browser._server_unit)
        self.assertFalse(secret.exists(), "секретный путь не остаётся на диске")


if __name__ == "__main__":
    unittest.main()
