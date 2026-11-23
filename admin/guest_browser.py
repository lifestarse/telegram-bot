"""Одна вкладка браузера для гостевой админки: Chromium на сервере, которым управляют со страницы.

Запускается отдельной временной службой от непривилегированного пользователя (см. ext_admin.py):
без доступа к файлам ботов, с потолком по памяти и времени. Весь трафик идёт через локальный прокси
Cloudflare WARP — включая «localhost», так что до служб самого сервера из этой вкладки не достучаться.
Сам себя гасит после простоя.

    GB_TOKEN=… GB_PORT=8911 python guest_browser.py
"""
import asyncio
import json
import os
import time
from urllib.parse import quote_plus, urlparse

from aiohttp import web
from playwright.async_api import async_playwright

TOKEN = os.environ["GB_TOKEN"]
PORT = int(os.environ.get("GB_PORT", "8911"))
PROXY = os.environ.get("GB_PROXY", "socks5://127.0.0.1:40000")
IDLE = int(os.environ.get("GB_IDLE", "600"))        # секунд без действий — закрываемся
W, H = 412, 760                                      # вкладка как на телефоне: удобно смотреть с телефона
UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Mobile Safari/537.36")

state = {"page": None, "last": time.time(), "shot": b"", "shot_at": 0.0, "busy": None}


def ok_url(url: str) -> str | None:
    """Только обычные сайты: http(s), не адреса самого сервера и не локальная сеть."""
    url = url.strip()
    if not url:
        return None
    if "://" not in url:
        # «погода киев» — это поиск (Brave: остальные поисковики через Cloudflare показывают проверку или пустую выдачу), «example.com» — адрес
        url = ("https://" + url) if ("." in url and " " not in url) else "https://search.brave.com/search?q=" + quote_plus(url)
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not host:
        return None
    if host in ("localhost",) or host.endswith((".local", ".internal", ".lan")) or host.replace(".", "").isdigit() \
            or ":" in host:
        return None   # имена сервера, голые IPv4/IPv6 — не открываем
    return url


async def route_guard(route):
    p = urlparse(route.request.url)
    host = (p.hostname or "").lower()
    if p.scheme in ("data", "blob", "about"):
        return await route.continue_()
    if p.scheme not in ("http", "https") or host == "localhost" or host.replace(".", "").isdigit() or ":" in host \
            or host.endswith((".local", ".internal", ".lan")):
        return await route.abort()
    await route.continue_()


def auth(handler):
    async def wrapped(request):
        if request.headers.get("X-GB-Token") != TOKEN:
            return web.json_response({"ok": False, "error": "нет доступа"}, status=403)
        state["last"] = time.time()
        try:
            return await handler(request)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": (str(exc).splitlines() or [type(exc).__name__])[0][:160]})
    return wrapped


async def info() -> dict:
    page = state["page"]
    try:
        title = await asyncio.wait_for(page.title(), 3)
    except Exception:  # noqa: BLE001
        title = ""
    return {"ok": True, "url": page.url, "title": title[:120], "w": W, "h": H}


@auth
async def h_state(request):
    return web.json_response(await info())


@auth
async def h_shot(request):
    # не чаще ~3 раз в секунду: снимок экрана — заметная нагрузка на процессор
    if time.time() - state["shot_at"] > 0.3:
        state["shot"] = await state["page"].screenshot(type="jpeg", quality=55, timeout=8000)
        state["shot_at"] = time.time()
    return web.Response(body=state["shot"], content_type="image/jpeg", headers={"Cache-Control": "no-store"})


@auth
async def h_act(request):
    body = await request.json()
    page = state["page"]
    act = body.get("act")
    if act == "goto":
        url = ok_url(str(body.get("url", "")))
        if not url:
            return web.json_response({"ok": False, "error": "Такой адрес открыть нельзя"})
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "Не открылось: " + (str(exc).splitlines() or ["?"])[0][:120]})
    elif act == "click":
        await page.mouse.click(float(body.get("x", 0)), float(body.get("y", 0)))
    elif act == "type":
        await page.keyboard.type(str(body.get("text", ""))[:2000], delay=10)
    elif act == "key":
        key = str(body.get("key", ""))
        if key in ("Enter", "Backspace", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Delete", "Space"):
            await page.keyboard.press(key)
    elif act == "scroll":
        await page.mouse.wheel(0, max(-3000, min(3000, float(body.get("dy", 0)))))
    elif act == "back":
        await page.go_back(wait_until="domcontentloaded", timeout=15000)
    elif act == "forward":
        await page.go_forward(wait_until="domcontentloaded", timeout=15000)
    elif act == "reload":
        await page.reload(wait_until="domcontentloaded", timeout=30000)
    else:
        return web.json_response({"ok": False, "error": "нет такого действия"})
    await asyncio.sleep(0.25)
    state["shot_at"] = 0
    return web.json_response(await info())


@auth
async def h_stop(request):
    asyncio.get_event_loop().call_later(0.3, lambda: os._exit(0))
    return web.json_response({"ok": True})


async def main():
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(
        proxy={"server": PROXY, "bypass": "<-loopback>"},   # через прокси идёт всё, даже localhost
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions",
              "--disable-background-networking", "--no-first-run", "--mute-audio"])
    ctx = await browser.new_context(viewport={"width": W, "height": H}, user_agent=UA, device_scale_factor=1,
                                    is_mobile=True, has_touch=True, locale="ru-RU", accept_downloads=False)
    await ctx.route("**/*", route_guard)
    page = await ctx.new_page()
    state["page"] = page

    async def one_tab(new_page):
        # одна вкладка: ссылку, которая открылась в новой, открываем в этой же
        try:
            await new_page.wait_for_load_state("domcontentloaded", timeout=8000)
            url = new_page.url
        except Exception:  # noqa: BLE001
            url = ""
        await new_page.close()
        if url and ok_url(url):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:  # noqa: BLE001
                pass
    ctx.on("page", lambda p: asyncio.ensure_future(one_tab(p)) if p is not page else None)
    page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
    await page.goto("about:blank")

    app = web.Application(client_max_size=64 * 1024)
    app.router.add_get("/state", h_state)
    app.router.add_get("/shot", h_shot)
    app.router.add_post("/act", h_act)
    app.router.add_post("/stop", h_stop)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    print(json.dumps({"ready": True, "port": PORT}), flush=True)
    while time.time() - state["last"] < IDLE:
        await asyncio.sleep(5)
    os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())
