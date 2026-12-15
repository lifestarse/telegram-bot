"""Рендеринг страниц в headless-браузере — для сайтов, живущих на JavaScript.

Обычный HTTP-запрос отдаёт только исходный HTML. У SPA (React, Vue, Angular)
там пусто: контент дорисовывает JS уже в браузере. Здесь мы поднимаем
Chromium, ждём отрисовки и забираем итоговый текст.

Браузер запускается один раз на весь процесс и переиспользуется: холодный
старт Chromium стоит пару секунд, и платить их на каждой странице незачем.
"""
import asyncio
import logging

from config import (
    BROWSER_ENGINE,
    BROWSER_MAX_TABS,
    BROWSER_TIMEOUT_SECONDS,
    BROWSER_WAIT_MS,
    CHALLENGE_WAIT_MS,
    DNS_OVER_HTTPS,
)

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


async def _get_browser():
    """Возвращает живой Chromium, поднимая его при первом обращении."""
    global _playwright, _browser

    # Блокировка нужна, чтобы два одновременных запроса не запустили
    # два браузера: проверка и запуск не атомарны сами по себе.
    async with _lock:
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
        _browser = await engine.launch(**kwargs)
        return _browser


async def render(url: str) -> tuple[str, str]:
    """Открывает страницу в браузере и возвращает (заголовок, видимый текст).

    Бросает исключение, если страница не открылась — вызывающий код решает,
    показывать ли пользователю ошибку или откатиться на обычный HTTP.
    """
    async with _tabs:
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
    async with _tabs:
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
    async with _tabs:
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
    global _browser, _playwright, _proxy
    if _browser is not None:
        await _browser.close()
        _browser = None
    if _playwright is not None:
        await _playwright.stop()
        _playwright = None
    if _proxy is not None:
        _proxy.close()
        _proxy = None
