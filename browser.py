"""Рендеринг страниц в headless-браузере — для сайтов, живущих на JavaScript.

Обычный HTTP-запрос отдаёт только исходный HTML. У SPA (React, Vue, Angular)
там пусто: контент дорисовывает JS уже в браузере. Здесь мы поднимаем
Chromium, ждём отрисовки и забираем итоговый текст.

Браузер запускается один раз на весь процесс и переиспользуется: холодный
старт Chromium стоит пару секунд, и платить их на каждой странице незачем.

Chromium открывает чужие ссылки, а его песочница от root не работает (--no-sandbox). Поэтому
на сервере он живёт не в процессе бота, а в отдельной временной службе systemd от пользователя
SANDBOX_USER: без доступа к .env, сессиям Telegram и базам, с потолком памяти. Там работает
сервер Playwright (run-server), бот подключается к нему по WebSocket — страницы, поиск, ссылки
и фильтр запросов (_route_guard) работают как прежде. Нет пользователя или systemd — запускаем
как раньше, с предупреждением в логе.
"""
import asyncio
import time
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path

from config import (
    BROWSER_ENGINE,
    BROWSER_MAX_TABS,
    BROWSER_ISOLATED,
    BROWSER_MEMORY_MAX,
    BROWSER_TIMEOUT_SECONDS,
    BROWSER_WAIT_MS,
    CHALLENGE_WAIT_MS,
    DNS_OVER_HTTPS,
)

import lowpriv
import netguard

log = logging.getLogger(__name__)


async def _route_guard(route) -> None:
    """Картинки, шрифты, медиа, реклама — не грузим; внутренние адреса сервера и локальной сети — тоже
    (страница или перенаправление могли бы увести браузер на 127.0.0.1)."""
    request = route.request
    try:
        if (request.resource_type in ("image", "media", "font") or _is_blocked(request.url)
                or not await netguard.aurl_public(request.url)):
            await route.abort()
        else:
            await route.continue_()
    except Exception:  # noqa: BLE001 — страница уже закрыта
        pass


async def _ws_guard(ws) -> None:
    """WebSocket идёт мимо page.route — проверяем его отдельно. Основная защита всё равно в SOCKS-прокси
    (он видит и WebSocket), а эта нужна, если прокси не поднялся."""
    try:
        if not _is_blocked(ws.url) and await netguard.aurl_public(ws.url):
            ws.connect_to_server()
        else:
            await ws.close()
    except Exception:  # noqa: BLE001 — страница уже закрыта
        pass


async def _new_context(browser):
    """Отдельный контекст на страницу: свои куки и хранилище, ничего не течёт между сайтами.

    User-Agent обычный и под движок — многие сайты отдают headless заглушку, а Chrome-овский UA на движке
    Firefox сам по себе признак подделки. Service worker запрещены: их запросы page.route не видит,
    а для чтения текста они не нужны.
    """
    context = await browser.new_context(
        user_agent=_USER_AGENTS.get(BROWSER_ENGINE),
        viewport={"width": 1366, "height": 900},
        locale="ru-RU",
        service_workers="block",
    )
    await context.route_web_socket(lambda _url: True, _ws_guard)
    return context

# Заголовки страниц-заглушек, которые показывают защиты вроде Cloudflare,
# пока проверяют браузер. Настоящий контент появляется через несколько секунд.
# Свежие строки под каждый движок. None — оставить дефолтный UA Playwright
# (он и так совпадает с движком, просто содержит версию сборки Playwright).
_USER_AGENTS = {
    "firefox": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:153.0) Gecko/20100101 Firefox/153.0",
    "chromium": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "webkit": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
}

# Домены рекламы, аналитики и трекеров. Блокируем их сами, в самом браузере:
# флаг --dns-over-https-mode Chromium под Playwright молча игнорирует
# (проверено — doubleclick.net открывался как ни в чём не бывало).
# Польза двойная: страницы грузятся быстрее и в извлечённый текст
# не попадает рекламный мусор.
_BLOCKED_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com",
    "google-analytics.com", "googletagmanager.com", "googletagservices.com",
    "adservice.google.", "adsystem.com", "adnxs.com", "criteo.",
    "outbrain.com", "taboola.com", "scorecardresearch.com", "quantserve.com",
    "moatads.com", "rubiconproject.com", "pubmatic.com", "openx.net",
    "casalemedia.com", "smartadserver.com", "amazon-adsystem.com",
    "facebook.net", "connect.facebook", "fbcdn.net/signals",
    "hotjar.com", "mixpanel.com", "segment.io", "amplitude.com",
    "yandex.ru/metrika", "mc.yandex.ru", "top-fwz1.mail.ru", "an.yandex.ru",
    "vk.com/rtrg", "adriver.ru", "sape.ru", "luckyads", "propellerads",
    "onesignal.com", "pushwoosh.com", "sentry.io", "bugsnag.com",
)


def _is_blocked(url: str) -> bool:
    lowered = url.lower()
    return any(host in lowered for host in _BLOCKED_HOSTS)


_CHALLENGE_MARKERS = (
    "just a moment",
    "один момент",
    "checking your browser",
    "attention required",
    "подождите",
)

_playwright = None
_browser = None
_proxy = None   # SOCKS-прокси netguard: через него браузер ходит в сеть
_lock = asyncio.Lock()
# Сколько страниц открыто одновременно. Каждая вкладка Chromium — сотни мегабайт, и без предела
# пачка сообщений со ссылками открывала их десятками разом. Остальные запросы ждут своей очереди.
_tabs = asyncio.Semaphore(BROWSER_MAX_TABS)
# Простой браузер держал ~300 МБ (Chromium в своей службе + драйвер Playwright в процессе бота), хотя нужен
# от силы несколько раз в час. Теперь после BROWSER_IDLE секунд без страниц он закрывается целиком,
# а при следующем поиске или ссылке поднимается заново (несколько секунд). 0 — не закрывать.
BROWSER_IDLE = int(os.getenv("BROWSER_IDLE", "300"))
_busy = 0                 # сколько страниц открыто прямо сейчас
_last_used = 0.0          # когда закончилась последняя
_reaper: asyncio.Task | None = None


class _use:
    """Учёт занятости браузера вокруг одной операции (страница, поиск, ссылки) — поверх предела вкладок."""

    async def __aenter__(self):
        global _busy
        await _tabs.acquire()
        _busy += 1

    async def __aexit__(self, *exc):
        global _busy, _last_used
        _busy -= 1
        _last_used = time.monotonic()
        _tabs.release()


async def _reap_idle() -> None:
    """Закрывает браузер, когда им давно не пользовались."""
    global _reaper
    try:
        while True:
            await asyncio.sleep(30)
            if _browser is None and _playwright is None and not _server_unit:
                return   # закрывать нечего; задача поднимется заново вместе с браузером
            if _busy or time.monotonic() - _last_used < BROWSER_IDLE:
                continue
            async with _lock:
                if _busy or time.monotonic() - _last_used < BROWSER_IDLE:
                    continue
                log.info("Браузер простаивал %d мин — закрываю, чтобы не держать память",
                         int((time.monotonic() - _last_used) // 60))
                try:
                    await _close_all()
                except Exception as exc:  # noqa: BLE001
                    log.warning("Браузер не закрылся: %s", exc)
            return
    finally:
        _reaper = None


async def _proxy_settings() -> dict | None:
    """Поднимает прокси один раз на процесс. Не поднялся — браузер работает как раньше, без закрепления адреса."""
    global _proxy
    if _proxy is None:
        try:
            _proxy = await netguard.start_socks_proxy()
        except Exception as exc:  # noqa: BLE001
            log.warning("SOCKS-прокси netguard не поднялся (%s): браузер пойдёт напрямую, "
                        "и защита от DNS rebinding держится только на проверке имени", exc)
            return None
    port = _proxy.sockets[0].getsockname()[1]
    return {"server": f"socks5://127.0.0.1:{port}"}
_server_unit: str | None = None       # служба с сервером Playwright, если браузер вынесен из процесса бота
_server_endpoint: str | None = None
SERVER_START_SECONDS = 25             # сколько ждём, пока служба поднимется и запустит браузер
# Где лежит секретный путь сервера до запуска службы. Не /tmp: у службы бота он свой (PrivateTmp),
# а systemd, который передаёт файл службе браузера (LoadCredential), видит только общий.
SECRET_DIR = Path(os.getenv("BROWSER_SECRET_DIR", "/run"))
# Запуск run-server так, чтобы секретный путь не попал в командную строку: /proc/<pid>/cmdline читает
# любой процесс на сервере. Путь берём из учётных данных службы (их видит только её пользователь).
# Без «$» и «%»: systemd подставил бы туда переменные.
_SERVER_JS = ('const fs=require("fs");'
              'const p=fs.readFileSync(process.env.CREDENTIALS_DIRECTORY+"/wspath","utf8").trim();'
              'process.argv.push("--path",p);require(process.argv[1]);')


def _own_unit() -> str | None:
    """Служба, в которой работает сам бот (по /proc/self/cgroup): браузер привязываем к ней (BindsTo),
    чтобы после падения или остановки бота он не остался висеть в памяти."""
    try:
        last = Path("/proc/self/cgroup").read_text().strip().splitlines()[-1].rsplit("/", 1)[-1]
    except (OSError, IndexError):
        return None
    return last if last.endswith(".service") else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _secret_file(unit: str) -> Path:
    return SECRET_DIR / f"{unit}.wspath"


def _write_secret(unit: str, path: str) -> Path:
    """Секретный путь — в файл root с правами 0600: его прочтёт systemd и отдаст службе (LoadCredential)."""
    f = _secret_file(unit)
    f.unlink(missing_ok=True)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(path)
    return f


def _server_argv(unit: str, port: int, secret: Path) -> list[str]:
    """systemd-run для сервера Playwright — так же, как гостевой браузер админки (admin/botadmin/browser.py):
    файлы ботов скрыты (/opt и домашние папки подменены пустыми), видны только драйвер Playwright
    и сами браузеры, только для чтения."""
    import playwright
    driver = Path(playwright.__file__).parent / "driver"
    browsers = os.getenv("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache" / "ms-playwright")
    argv = [
        "systemd-run", f"--unit={unit}", "--collect", "-q",
        "-p", f"User={lowpriv.SANDBOX_USER}", "-p", "PrivateTmp=yes", "-p", "ProtectSystem=strict",
        "-p", "ProtectHome=tmpfs", "-p", "NoNewPrivileges=yes", "-p", "PrivateDevices=yes",
        "-p", "ProtectKernelTunables=yes", "-p", "ProtectKernelModules=yes", "-p", "ProtectControlGroups=yes",
        "-p", "RestrictSUIDSGID=yes", "-p", "TemporaryFileSystem=/opt:ro",
        "-p", f"BindReadOnlyPaths={driver}:/opt/pwdriver", "-p", f"BindReadOnlyPaths={browsers}:/opt/pw",
        "-p", "TimeoutStopSec=5",   # сервер Playwright не выходит по SIGTERM сам — без этого служба висела бы ещё 90 с
        "-p", f"MemoryMax={BROWSER_MEMORY_MAX}", "-p", "CPUQuota=150%", "-p", "TasksMax=512",
        "-E", "PLAYWRIGHT_BROWSERS_PATH=/opt/pw", "-E", "HOME=/tmp",
        "-p", f"LoadCredential=wspath:{secret}",
    ]
    own = _own_unit()
    if own:
        argv += ["-p", f"BindsTo={own}", "-p", f"After={own}"]
    # --unsafe — чтобы сервер принял наши ключи запуска Chromium (args); подключиться может лишь тот,
    # кто знает случайный путь (его нет ни в командной строке, ни в окружении — см. _SERVER_JS),
    # а запущенное всё равно остаётся внутри этой же службы.
    # Через /usr/bin/env: systemd проверяет путь к программе ещё до монтирования, а /opt/pwdriver появляется
    # только внутри службы — прямой путь к node он отвергал («Failed to find executable»).
    return argv + ["/usr/bin/env", "/opt/pwdriver/node", "-e", _SERVER_JS, "/opt/pwdriver/package/cli.js", "run-server",
                   "--host", "127.0.0.1", "--port", str(port), "--unsafe"]


def _unit_active(unit: str | None) -> bool:
    if not unit:
        return False
    try:
        return subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True,
                              timeout=10).stdout.strip() == "active"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _stop_unit(unit: str | None) -> None:
    if unit:
        try:
            subprocess.run(["systemctl", "stop", unit], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            _secret_file(unit).unlink(missing_ok=True)
        except OSError:
            pass


def _isolation_ready() -> bool:
    """Можно ли вынести браузер в отдельную службу. Нет — работаем как раньше и говорим об этом в логе."""
    if not BROWSER_ISOLATED:
        return False
    if lowpriv.account() is None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            log.warning("Браузер запускается от root: нет пользователя %s (см. SANDBOX_USER)", lowpriv.SANDBOX_USER)
        return False
    if not shutil.which("systemd-run"):
        log.warning("Браузер запускается от root: нет systemd-run")
        return False
    return True


async def _connect_isolated(engine, launch_options: dict):
    """Подключается к браузеру в отдельной службе, при необходимости поднимая её. None — не вышло."""
    global _server_unit, _server_endpoint
    if not await asyncio.to_thread(_unit_active, _server_unit):
        await asyncio.to_thread(_stop_unit, _server_unit)
        unit = f"lona-browser-{os.getpid()}-{secrets.token_hex(3)}"   # своё имя на каждый запуск: прежняя служба после остановки ещё может числиться в systemd
        port, path = _free_port(), "/" + secrets.token_urlsafe(24)
        await asyncio.to_thread(subprocess.run, ["systemctl", "reset-failed", unit], capture_output=True, timeout=10)
        try:
            secret = _write_secret(unit, path)
            p = await asyncio.to_thread(subprocess.run, _server_argv(unit, port, secret), capture_output=True,
                                        text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("Служба браузера не запустилась: %s", exc)
            return None
        if p.returncode != 0:
            log.warning("Служба браузера не запустилась: %s", (p.stderr or "").strip()[-200:])
            await asyncio.to_thread(_stop_unit, unit)   # и секретный файл заодно
            return None
        _server_unit, _server_endpoint = unit, f"ws://127.0.0.1:{port}{path}"
        log.info("Браузер вынесен в службу %s (пользователь %s)", unit, lowpriv.SANDBOX_USER)
    headers = {"x-playwright-launch-options": json.dumps(launch_options)}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SERVER_START_SECONDS
    while True:
        # Каждой попытке — только остаток общего срока: иначе зависшая попытка и повтор держали бы _lock
        # (а с ним все страницы и поиски) вдвое дольше.
        left = max(1.0, deadline - loop.time())
        try:
            return await engine.connect(_server_endpoint, headers=headers, timeout=left * 1000)
        except Exception as exc:  # noqa: BLE001 — служба ещё поднимается
            if loop.time() > deadline or not await asyncio.to_thread(_unit_active, _server_unit):
                log.warning("Не подключился к браузеру в службе %s: %s", _server_unit, str(exc)[:150])
                await asyncio.to_thread(_stop_unit, _server_unit)
                _server_unit = _server_endpoint = None
                return None
            await asyncio.sleep(0.5)


async def _get_browser():
    """Возвращает живой Chromium, поднимая его при первом обращении."""
    global _playwright, _browser

    # Блокировка нужна, чтобы два одновременных запроса не запустили
    # два браузера: проверка и запуск не атомарны сами по себе.
    global _reaper, _last_used
    async with _lock:
        _last_used = time.monotonic()
        if BROWSER_IDLE > 0 and _reaper is None:
            _reaper = asyncio.create_task(_reap_idle())
        if _browser is not None and _browser.is_connected():
            return _browser

        from playwright.async_api import async_playwright  # импорт здесь: тяжёлый

        if _playwright is None:
            _playwright = await async_playwright().start()

        engine = getattr(_playwright, BROWSER_ENGINE, None)
        if engine is None:
            log.warning("Неизвестный движок %s, беру chromium", BROWSER_ENGINE)
            engine = _playwright.chromium

        log.info("Запускаю headless %s", BROWSER_ENGINE)
        # Аргументы у движков разные: ключи отключения автоматизации есть
        # только у Chromium, Firefox их не понимает и падает при запуске.
        kwargs = {}
        if BROWSER_ENGINE == "chromium":
            args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
            if DNS_OVER_HTTPS:
                # Фильтрующий DNS только для браузера: реклама и трекеры
                # не резолвятся, страницы грузятся быстрее и чище.
                args += [
                    "--dns-over-https-mode=secure",
                    f"--dns-over-https-templates={DNS_OVER_HTTPS}",
                ]
                log.info("DNS с фильтрацией: %s", DNS_OVER_HTTPS)
            kwargs["args"] = args
        # Всё сетевое браузера — через прокси netguard: он сам разрешает имя, проверяет адрес и соединяется
        # с ним же. Так закрыты и DNS rebinding, и WebSocket/service worker, которых page.route не видит.
        proxy = await _proxy_settings()
        if proxy:
            kwargs["proxy"] = proxy
            if BROWSER_ENGINE == "chromium":
                # WebRTC шлёт UDP мимо прокси — пусть идёт только через него (по TCP) или не идёт вовсе.
                kwargs["args"] = kwargs.get("args", []) + ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
        _browser = None
        isolated = _isolation_ready()
        if isolated:
            _browser = await _connect_isolated(engine, {**kwargs, "headless": True})
        if _browser is None:
            if isolated:
                log.warning("Браузер запускается прямо в процессе бота (от root) — служба не поднялась")
            _browser = await engine.launch(**kwargs)
        return _browser


async def render(url: str) -> tuple[str, str]:
    """Открывает страницу в браузере и возвращает (заголовок, видимый текст).

    Бросает исключение, если страница не открылась — вызывающий код решает,
    показывать ли пользователю ошибку или откатиться на обычный HTTP.
    """
    async with _use():
        return await _render(url)


async def _render(url: str) -> tuple[str, str]:
    browser = await _get_browser()

    # Отдельный контекст на страницу: свои куки и хранилище, ничего не течёт
    # между сайтами. User-Agent обычный — многие сайты отдают headless заглушку.
    # User-Agent должен соответствовать движку: Chrome-овский UA на движке
    # Firefox — сам по себе признак подделки, сайты это проверяют.
    context = await _new_context(browser)
    try:
        page = await context.new_page()

        # Картинки, шрифты и медиа не нужны — нам важен только текст,
        # а без них страница грузится заметно быстрее.
        await page.route("**/*", _route_guard)

        await page.goto(url, timeout=BROWSER_TIMEOUT_SECONDS * 1000, wait_until="domcontentloaded")
        # Даём JS дорисовать содержимое. networkidle надёжнее, но на сайтах
        # с постоянными запросами (аналитика, сокеты) он не наступает никогда.
        try:
            await page.wait_for_load_state("networkidle", timeout=BROWSER_WAIT_MS)
        except Exception:  # noqa: BLE001 — таймаут ожидания это норма
            await page.wait_for_timeout(500)

        # Cloudflare и подобные сначала отдают страницу-заглушку и подставляют
        # настоящий контент через несколько секунд. Если видим её — ждём,
        # иначе вернули бы «Один момент…» вместо содержимого.
        title = await page.title()
        if any(marker in title.lower() for marker in _CHALLENGE_MARKERS):
            log.info("Похоже на проверку браузера, жду прохождения: %s", title)
            try:
                await page.wait_for_function(   # тот же список, что в _CHALLENGE_MARKERS («подождите» тут не было)
                    "(marks) => !marks.some(m => document.title.toLowerCase().includes(m))",
                    arg=list(_CHALLENGE_MARKERS), timeout=CHALLENGE_WAIT_MS,
                )
                await page.wait_for_timeout(1000)
                title = await page.title()
            except Exception:  # noqa: BLE001 — не прошли проверку, отдадим что есть
                log.warning("Проверка браузера не пройдена за %s мс", CHALLENGE_WAIT_MS)

        text = await page.evaluate(
            """() => {
                document.querySelectorAll(
                    'script, style, noscript, svg, header, footer, nav, aside'
                ).forEach(el => el.remove());
                const main = document.querySelector('article, main, [role=main]');
                return (main || document.body).innerText;
            }"""
        )
        return title, text
    finally:
        await context.close()


# Поисковики, которые отдают выдачу настоящему браузеру. Порядок — по итогам
# замеров: Startpage проксирует Google и работает стабильно, остальные держим
# резервом. Google напрямую упирается в страницу согласия, Bing и DuckDuckGo
# отдают пустой DOM без своих скриптов, Mojeek показывает капчу.
_SEARCH_ENGINES = [
    (
        "startpage",
        "https://www.startpage.com/sp/search?query={q}",
        "a.result-link, a.w-gl__result-title, .result-title a",
    ),
    ("brave", "https://search.brave.com/search?q={q}", "a.result-header, #results a[href^=http]"),
    # Запасные: Startpage периодически отваливается с ERR_CONNECTION_REFUSED,
    # и без длинной цепочки бот остаётся с пустой выдачей — а модель тогда
    # честно отвечает «не нашёл», хотя искать было просто негде.
    ("duckduckgo", "https://html.duckduckgo.com/html/?q={q}", "a.result__a"),
    ("ecosia", "https://www.ecosia.org/search?q={q}", "a.result__link, article a[href^=http]"),
    ("yahoo", "https://search.yahoo.com/search?p={q}", "h3 a[href^=http], .algo a[href^=http]"),
    # Marginalia — независимый индекс, находит старые и небольшие сайты,
    # которых нет у крупных движков. Выдача маленькая, зато своя.
    ("marginalia", "https://search.marginalia.nu/search?query={q}", "a[href^=http]"),
    ("mojeek", "https://www.mojeek.com/search?q={q}", "a.ob[href^=http], h2 a[href^=http]"),
]

# Проверено на месте и НЕ добавлено: Yandex и SearX требуют пройти проверку
# браузера, Bing рисует выдачу скриптом и отдаёт только служебные ссылки,
# Baidu и Qwant не отдают ничего, Presearch зацикливает переадресацию.

# Меньше этого числа ссылок — выдача считается скудной, пробуем следующий
# движок. Иначе один полурабочий поисковик подменяет собой все остальные.
_MIN_GOOD_RESULTS = 4

# Собираем ссылку, заголовок и описание каждого результата.
_EXTRACT_JS = """(sel) => {
    const bad = /startpage|brave\\.com|ecosia\\.org|google\\.com\\/|bing\\.com\\//i;
    const seen = new Set(), out = [];
    document.querySelectorAll(sel).forEach(a => {
        const href = a.href;
        if (!href || bad.test(href) || seen.has(href)) return;
        seen.add(href);
        // Описание ищем в ближайшем родительском блоке результата.
        const box = a.closest('div, li, article') || a.parentElement;
        let body = '';
        if (box) {
            body = (box.innerText || '').replace(a.innerText || '', '').trim()
                    .split('\\n').filter(s => s.length > 40)[0] || '';
        }
        out.push({
            href,
            title: (a.innerText || '').trim().slice(0, 160),
            body: body.slice(0, 300),
        });
    });
    return out;
}"""


async def search(query: str, limit: int = 10) -> list[dict]:
    """Ищет через настоящий браузер и возвращает результаты выдачи.

    Нужен потому, что библиотечный поиск (ddgs) регулярно упирается в лимиты
    и не индексирует сайты на JavaScript. Браузер видят как живого человека,
    поэтому выдача приходит полная.
    """
    async with _use():
        return await _search(query, limit)


async def _search(query: str, limit: int) -> list[dict]:
    from urllib.parse import quote

    browser = await _get_browser()
    best: list[dict] = []  # лучшая скудная выдача на случай, если все слабы

    for name, template, selector in _SEARCH_ENGINES:
        context = await _new_context(browser)
        try:
            page = await context.new_page()
            await page.goto(
                template.format(q=quote(query)),
                timeout=BROWSER_TIMEOUT_SECONDS * 1000,
                wait_until="domcontentloaded",
            )
            await page.wait_for_timeout(2000)

            results = await page.evaluate(_EXTRACT_JS, selector)
            results = [r for r in results if len(r.get("title", "")) > 3][:limit]

            if len(results) >= _MIN_GOOD_RESULTS:
                log.info("Поиск через браузер (%s): %s результатов", name, len(results))
                return results

            # Скудная выдача — запоминаем и пробуем следующий движок.
            # Отдадим её только если остальные вообще ничего не дадут.
            if results and len(results) > len(best):
                best = results
            log.warning("Поиск через браузер (%s): %s результатов, мало", name, len(results))
        except Exception as exc:  # noqa: BLE001
            log.warning("Поиск через браузер (%s) не удался: %s", name, str(exc)[:100])
        finally:
            await context.close()

    # Все движки слабы — отдаём лучшее из скудного, это лучше пустоты:
    # иначе модель решит, что искомого не существует.
    if best:
        log.warning("Все движки дали мало, отдаю %s результатов", len(best))
    return best


_LINKS_JS = """(needle) => {
    const out = [], seen = new Set();
    document.querySelectorAll('a[href]').forEach(a => {
        const href = a.href, text = (a.innerText || a.title || '').trim();
        if (!href || href.startsWith('javascript:') || seen.has(href)) return;
        if (needle && !(href + ' ' + text).toLowerCase().includes(needle)) return;
        seen.add(href);
        out.push({href, text: text.slice(0, 120)});
    });
    return out;
}"""


async def links(url: str, contains: str = "", limit: int = 200) -> list[dict]:
    """Собирает ссылки со страницы — например из оглавления книги.

    Нужен, чтобы не угадывать адреса: у многих сайтов в ссылке зашиты
    том, идентификатор или slug, которые по номеру главы не вычислить.
    """
    async with _use():
        return await _links(url, contains, limit)


async def _links(url: str, contains: str, limit: int) -> list[dict]:
    browser = await _get_browser()
    context = await _new_context(browser)
    try:
        page = await context.new_page()
        # Реклама и трекеры не нужны и здесь: без них оглавление
        # с сотнями ссылок грузится заметно быстрее.
        await page.route("**/*", _route_guard)
        await page.goto(url, timeout=BROWSER_TIMEOUT_SECONDS * 1000, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=BROWSER_WAIT_MS)
        except Exception:  # noqa: BLE001
            await page.wait_for_timeout(1000)

        # Списки глав часто догружаются при прокрутке — проматываем страницу.
        for _ in range(3):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(700)

        found = await page.evaluate(_LINKS_JS, (contains or "").lower())
        return found[:limit]
    finally:
        await context.close()


async def shutdown() -> None:
    """Закрывает браузер при остановке бота."""
    if _reaper is not None:
        _reaper.cancel()
    await _close_all()


async def _close_all() -> None:
    """Закрывает браузер, драйвер Playwright, прокси и службу браузера — всё, что держит память."""
    global _browser, _playwright, _proxy, _server_unit, _server_endpoint
    if _browser is not None:
        await _browser.close()
        _browser = None
    if _playwright is not None:
        await _playwright.stop()
        _playwright = None
    if _proxy is not None:
        _proxy.close()
        _proxy = None
    if _server_unit:
        await asyncio.to_thread(_stop_unit, _server_unit)
        _server_unit = _server_endpoint = None
