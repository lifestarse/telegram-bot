"""Одно сообщение не должно вешать бота: калькулятор, разбор HTML, grep_file, run_python, очереди песочницы
и браузера. Каждый замер — на маленьких размерах, тест обязан проходить за доли секунды."""
import asyncio
import os
import random
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401 — окружение до импорта бота
import browser
import sandbox
import tools


def run(coro):
    return asyncio.run(coro)


class CalculatorTest(unittest.TestCase):
    def fast(self, expr: str) -> str:
        t = time.monotonic()
        out = run(tools.calculate(expr))
        self.assertLess(time.monotonic() - t, 1.0, f"{expr} считался слишком долго")
        return out

    def test_huge_arguments_are_refused_before_computing(self):
        for expr in ("factorial(2000000)", "factorial(10**8)", "comb(10**9, 5*10**8)", "perm(10**7)",
                     "perm(10**9, 10**6)", "round(5, -10**8)", "lcm(2**199999-1, 2**199997-1, 3**200000)"):
            self.assertIn("Ошибка", self.fast(expr), expr)

    def test_normal_values_still_work(self):
        self.assertEqual(self.fast("factorial(5)"), "factorial(5) = 120")
        self.assertEqual(self.fast("comb(5, 2)"), "comb(5, 2) = 10")
        self.assertEqual(self.fast("comb(10**6, 3)"), f"comb(10**6, 3) = {10**6 * (10**6 - 1) * (10**6 - 2) // 6}")
        self.assertEqual(self.fast("perm(5, 2)"), "perm(5, 2) = 20")
        self.assertEqual(self.fast("perm(5)"), "perm(5) = 120")
        self.assertEqual(self.fast("lcm(4, 6)"), "lcm(4, 6) = 12")
        self.assertEqual(self.fast("round(2.567, 2)"), "round(2.567, 2) = 2.57")
        self.assertEqual(self.fast("round(7.4)"), "round(7.4) = 7")
        self.assertIn("число из", self.fast("factorial(5000)"))

    def test_many_capped_calls_are_refused(self):
        # Каждый factorial в пределе, но сотня подряд досчитывала бы в потоке уже после таймаута.
        expr = "*".join(["factorial(14285)"] * 100)
        self.assertIn("слишком много", self.fast(expr))
        self.assertIn("слишком длинное", self.fast("+".join(["1"] * 3000)))
        # Обычное число вызовов по-прежнему считается.
        self.assertEqual(self.fast("factorial(3)+comb(4,2)+perm(3,1)"), "factorial(3)+comb(4,2)+perm(3,1) = 15")

    def test_calc_uses_own_pool(self):
        # Расчёт не должен занимать общий пул asyncio.to_thread.
        with mock.patch.object(asyncio, "to_thread", side_effect=AssertionError("общий пул")):
            self.assertEqual(self.fast("2+2"), "2+2 = 4")


class HtmlParsingTest(unittest.TestCase):
    TITLE_RE = r"(?is)<title[^>]*>(.*?)</title>"

    def samples(self):
        fixed = [
            "", "<p>текст</p>", "<SCRIPT a=1>x</script>y", "<script>a<style>b</style>c</script>d",
            "<nav>меню</nav><p>тело</p><footer>подвал", "<script>без конца", "<style x>1</STYLE>2<style>3",
            "<svg><svg></svg></svg>", "<header", "a<b>c<d", "<title>Заголовок &amp; Ко</title><p>x",
            "<title a='1'>t1</title><title>t2</title>", "<title>не закрыт", "<TITLE>Big</TITLE>",
            # lower() удлиняет «İ»: позиции не должны разъезжаться с оригиналом
            "İİİ<title>İstanbul</title><script>İ</script>после", "İİ<nav>x</nav>y<style>z</style>",
            "<script<script>", "<script<nav x>a</nav>", "<script<script</script>>", "<nav <nav >x</nav>",
            "<script" * 5 + ">", "<nav " * 5 + ">", "<style>a</style><script<nav>b</nav>>c</script>",
        ]
        rnd = random.Random(1)
        parts = ["<", ">", "/", "script", "style", "nav", "title", "</script>", "</title>", "<title>",
                 "<script>", "x", " ", "\n", "</nav>", "<nav a>"]
        fuzz = ["".join(rnd.choice(parts) for _ in range(rnd.randint(0, 40))) for _ in range(500)]
        return fixed + fuzz

    def test_same_result_as_old_regexes(self):
        for raw in self.samples():
            self.assertEqual(tools._strip_blocks(raw), tools._TAG_RE.sub(" ", raw), raw)
            self.assertEqual(tools._strip_tags(raw), re.sub(r"(?is)<[^>]+>", " ", raw), raw)
            m = re.search(self.TITLE_RE, raw)
            import html
            self.assertEqual(tools._html_title(raw), html.unescape(m.group(1)).strip() if m else "", raw)

    def test_pathological_pages_are_linear(self):
        # Старые регулярки на 40 КБ «<» тратили 0.8 с и росли квадратично; здесь в пять раз больше.
        for raw in ("<" * 200_000, "<script>" * 30_000, "<title>" * 30_000, "<title" * 30_000,
                    "<nav " * 40_000, ">" + "<a" * 100_000,
                    # Один «>» в самом конце: раньше каждое «<script» искало его заново до конца.
                    "<script" * 150_000 + ">", "<nav " * 200_000 + ">",
                    "<script" * 70_000 + "<nav " * 100_000 + ">"):
            t = time.monotonic()
            tools._parse_page(raw)
            tools._parse_page_for_file(raw)
            self.assertLess(time.monotonic() - t, 1.0, raw[:20])

    def test_page_text_is_extracted(self):
        raw = ("<html><head><title>Глава 1</title><style>p{}</style></head><body><nav>меню</nav>"
               "<p>Первый&nbsp;абзац</p><script>var a='<p>';</script><p>Второй</p></body></html>")
        title, body = tools._parse_page(raw)
        self.assertEqual(title, "Глава 1")
        self.assertNotIn("меню", body)
        self.assertNotIn("var a", body)
        self.assertIn("Первый", body)
        _, text = tools._parse_page_for_file(raw)
        self.assertIn("Первый\xa0абзац", text)
        self.assertIn("\n", text)

    def test_body_read_is_capped(self):
        sent = []

        class Content:
            async def iter_chunked(self, n):
                while True:   # бесконечная страница: читать до конца нельзя
                    sent.append(n)
                    yield b"a" * n

        response = mock.Mock(content=Content(), charset="utf-8")
        text = run(tools._read_text_capped(response, limit=200_000))
        self.assertEqual(len(text), 200_000)
        self.assertLess(len(sent), 10)

        response = mock.Mock(content=Content(), charset="no-such-codec")
        self.assertEqual(len(run(tools._read_text_capped(response, limit=1000))), 1000)


class GrepFileTest(unittest.TestCase):
    def grep(self, data: bytes, pattern: str) -> str:
        with mock.patch.object(tools, "_find_file", return_value=Path("/x/f.txt")), \
                mock.patch.object(tools, "_read_checked", return_value=data):
            t = time.monotonic()
            out = run(tools.grep_file("f.txt", pattern))
            self.assertLess(time.monotonic() - t, 1.0, pattern)
            return out

    def test_catastrophic_regex_is_literal(self):
        data = ("a" * 5000 + "b\n") * 20
        out = self.grep(data.encode(), "(a+)+$")
        self.assertIn("не встречается", out)
        self.assertIn("Найдено 1", self.grep(b"x\nfoo (a+)+$ bar\n", "(a+)+$"))

    def test_variants_and_case(self):
        out = self.grep("Глава 1\nпролог\nГЛАВА 2\nэпилог\n".encode(), "глава|Эпилог")
        self.assertIn("Найдено 3", out)


class RunPythonResultsTest(unittest.TestCase):
    def test_sparse_giant_file_is_dropped_and_packing_is_off_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = Path(tmp)

            async def fake_run(workdir, script_name, timeout, inputs=None):
                with open(os.path.join(workdir, "huge.bin"), "wb") as fh:
                    fh.truncate(10 * 1024 ** 3)   # разреженный: 10 ГБ по размеру, ноль на диске
                Path(workdir, "big.txt").write_bytes(b"x" * 5000)
                Path(workdir, "small.txt").write_bytes(b"ok")
                return "готово", True

            off_loop = []
            real_to_thread = asyncio.to_thread

            async def spy(func, *a, **kw):
                off_loop.append(getattr(func, "__name__", ""))
                return await real_to_thread(func, *a, **kw)

            with mock.patch.object(tools, "FILES_DIR", files), \
                    mock.patch.object(tools, "RUN_PYTHON_ENABLED", True), \
                    mock.patch.object(tools, "UPLOAD_MAX_BYTES", 1000), \
                    mock.patch.object(tools, "RESULT_MAX_BYTES", 100_000), \
                    mock.patch.object(sandbox, "run", fake_run), \
                    mock.patch.object(asyncio, "to_thread", spy):
                async def go():
                    tools._pending_files.set([])
                    t = time.monotonic()
                    out = await tools.run_python("print(1)")
                    return out, tools._pending_files.get(), time.monotonic() - t

                out, pending, took = run(go())
            self.assertLess(took, 2.0)
            names = {f["name"] for f in pending}
            self.assertIn("small.txt", names)
            self.assertIn("big.txt.zip", names)
            self.assertNotIn("huge.bin", names)
            self.assertIn("huge.bin", out)
            self.assertIn("_pack_oversized", off_loop)
            self.assertFalse(any(p.name == "huge.bin" for p in files.rglob("*")), "лишний файл удаляется")


class FakeProc:
    def __init__(self, delay: float, stats: dict):
        self.returncode = None
        self.delay, self.stats = delay, stats
        self.stdout = self
        self._done = asyncio.Event()
        stats["now"] += 1
        stats["max"] = max(stats["max"], stats["now"])

    async def read(self, n):
        await asyncio.sleep(self.delay)
        self._finish()
        return b""

    def _finish(self):
        if self.returncode is None:
            self.returncode = 0
            self.stats["now"] -= 1
            self._done.set()

    def kill(self):
        self._finish()

    async def wait(self):
        await self._done.wait()
        return self.returncode


class SandboxLimitsTest(unittest.TestCase):
    def test_file_size_ulimit_is_passed(self):
        args = sandbox._limits()
        self.assertIn("--ulimit", args)
        self.assertTrue(any(a.startswith("fsize=") for a in args))

    def patched(self, stats, slots=2):
        async def exec_(*args, **kw):
            self.calls.append(args)
            return FakeProc(0.05, stats)

        async def docker():
            return ("docker",)

        async def image(cmd):
            return True

        self.calls = []
        return [mock.patch.object(sandbox, "_slots", asyncio.Semaphore(slots)),
                mock.patch.object(sandbox, "docker_command", docker),
                mock.patch.object(sandbox, "ensure_image", image),
                mock.patch.object(sandbox.asyncio, "create_subprocess_exec", exec_)]

    def test_run_is_limited_by_semaphore(self):
        stats = {"now": 0, "max": 0}
        patches = self.patched(stats)
        for p in patches:
            p.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                async def go():
                    return await asyncio.gather(*(sandbox.run(tmp, "s.py", 5) for _ in range(6)))

                results = run(go())
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertTrue(all(ok for _, ok in results))
        self.assertEqual(len(self.calls), 6)
        self.assertLessEqual(stats["max"], 2)
        self.assertTrue(any(a.startswith("fsize=") for a in self.calls[0]))

    def test_start_releases_slot_when_process_ends(self):
        stats = {"now": 0, "max": 0}
        patches = self.patched(stats, slots=1)
        for p in patches:
            p.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                async def go():
                    first = await sandbox.start(tmp, "s.py", 5)
                    self.assertEqual(sandbox._slots._value, 0)
                    first[0].kill()
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    second = await asyncio.wait_for(sandbox.start(tmp, "s.py", 5), 1)
                    second[0].kill()
                    await asyncio.sleep(0.01)
                    return sandbox._slots._value

                self.assertEqual(run(go()), 1)
        finally:
            for p in reversed(patches):
                p.stop()


class BrowserTabsTest(unittest.TestCase):
    def test_tabs_are_limited(self):
        stats = {"now": 0, "max": 0}

        async def page(*a, **kw):
            stats["now"] += 1
            stats["max"] = max(stats["max"], stats["now"])
            await asyncio.sleep(0.02)
            stats["now"] -= 1
            return ("t", "x")

        with mock.patch.object(browser, "_tabs", asyncio.Semaphore(2)), \
                mock.patch.object(browser, "_render", page), \
                mock.patch.object(browser, "_search", page), \
                mock.patch.object(browser, "_links", page):
            async def go():
                await asyncio.gather(*(browser.render("https://example.com") for _ in range(3)),
                                     *(browser.search("q") for _ in range(3)),
                                     *(browser.links("https://example.com") for _ in range(3)))

            run(go())
        self.assertEqual(stats["max"], 2)


if __name__ == "__main__":
    unittest.main()
