"""Защита от SSRF через DNS rebinding: адрес проверяется там же, где выбирается для соединения.

В сеть тесты не ходят: «подставной DNS» — поддельный резолвер, а сервер-мишень и эхо-сервер слушают 127.0.0.1.
"""
import asyncio
import socket
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

import tests  # noqa: F401 — окружение до импорта бота
import netguard
import tools


class FakeResolver(aiohttp.abc.AbstractResolver):
    """DNS, который на любое имя отвечает заданными адресами — как сервер злоумышленника при rebinding."""

    def __init__(self, *ips):
        self.ips = ips

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": ip, "port": port, "family": socket.AF_INET6 if ":" in ip else socket.AF_INET,
                 "proto": 0, "flags": socket.AI_NUMERICHOST} for ip in self.ips]

    async def close(self):
        pass


class PublicResolverTest(unittest.IsolatedAsyncioTestCase):
    async def test_internal_address_is_refused(self):
        for ips in (("127.0.0.1",), ("10.1.2.3",), ("169.254.169.254",), ("::1",), ("93.184.216.34", "127.0.0.1")):
            with self.subTest(ips=ips), self.assertRaises(netguard.NotPublicError):
                await netguard.PublicResolver(FakeResolver(*ips)).resolve("evil.test", 80)

    async def test_public_address_passes_unchanged(self):
        infos = await netguard.PublicResolver(FakeResolver("93.184.216.34")).resolve("example.com", 443)
        self.assertEqual([i["host"] for i in infos], ["93.184.216.34"])
        self.assertEqual(infos[0]["hostname"], "example.com")   # имя остаётся — по нему SNI и Host

    def test_default_connector_uses_guarded_resolver(self):
        async def check():
            conn = netguard.connector()
            try:
                self.assertIsInstance(conn._resolver, netguard.PublicResolver)
            finally:
                await conn.close()
        asyncio.run(check())


class RebindingFetchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # «Внутренний сервис» на петле — то, до чего хочет дотянуться атакующий.
        async def secret(_request):
            return web.Response(text="секрет")
        app = web.Application()
        app.router.add_get("/", secret)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_name_checked_public_but_resolving_to_loopback_is_refused(self):
        # Проверка имени ответила «публичный» (первый ответ DNS), а при соединении имя разрешилось в 127.0.0.1.
        conn = aiohttp.TCPConnector(resolver=netguard.PublicResolver(FakeResolver("127.0.0.1")))
        with mock.patch.object(netguard, "host_public", return_value=True):
            async with aiohttp.ClientSession(connector=conn) as session:
                with self.assertRaises(tools.PrivateAddress):
                    await tools._fetch(session, f"http://rebind.test:{self.port}/")

    async def test_without_guard_the_same_trick_reaches_the_service(self):
        # Контроль: тот же трюк без резолвера netguard действительно доходит до «секрета».
        conn = aiohttp.TCPConnector(resolver=FakeResolver("127.0.0.1"))
        with mock.patch.object(netguard, "host_public", return_value=True):
            async with aiohttp.ClientSession(connector=conn) as session:
                async with await tools._fetch(session, f"http://rebind.test:{self.port}/") as response:
                    self.assertEqual(await response.text(), "секрет")


async def _socks_connect(port: int, atyp: int, addr: bytes, dport: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    assert await reader.readexactly(2) == b"\x05\x00"
    writer.write(bytes([5, 1, 0, atyp]) + addr + dport.to_bytes(2, "big"))
    await writer.drain()
    head = await reader.readexactly(10)
    return reader, writer, head[1]


class SocksProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.proxy = await netguard.start_socks_proxy()
        self.port = self.proxy.sockets[0].getsockname()[1]

        async def echo(r, w):
            w.write(await r.read(100))
            await w.drain()
            w.close()
        self.echo = await asyncio.start_server(echo, "127.0.0.1", 0)
        self.echo_port = self.echo.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.proxy.close()
        self.echo.close()

    async def test_loopback_by_name_and_by_number_is_refused(self):
        for atyp, addr in ((3, bytes([9]) + b"localhost"), (1, socket.inet_aton("127.0.0.1")),
                           (4, socket.inet_pton(socket.AF_INET6, "::1"))):
            with self.subTest(atyp=atyp):
                _r, w, code = await _socks_connect(self.port, atyp, addr, self.echo_port)
                w.close()
                self.assertEqual(code, 2)   # «запрещено правилами»

    async def test_allowed_address_is_piped_to_the_checked_ip(self):
        # Петлю на время теста считаем «публичной», чтобы проверить саму передачу данных без выхода в сеть.
        with mock.patch.object(netguard, "_ip_global", return_value=True):
            r, w, code = await _socks_connect(self.port, 1, socket.inet_aton("127.0.0.1"), self.echo_port)
            self.assertEqual(code, 0)
            w.write(b"ping")
            await w.drain()
            self.assertEqual(await r.read(100), b"ping")
            w.close()

    async def test_name_is_resolved_by_proxy_not_by_browser(self):
        # Имя, которое «DNS» отдаёт внутренним адресом, прокси не пускает, хотя по имени оно выглядит внешним.
        async def fake_getaddrinfo(host, port, **_kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.10", port))]
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "getaddrinfo", fake_getaddrinfo):
            _r, w, code = await _socks_connect(self.port, 3, bytes([11]) + b"rebind.test", 80)
            w.close()
        self.assertEqual(code, 2)


class UrlSchemeTest(unittest.TestCase):
    def test_websocket_urls_are_checked_like_http(self):
        self.assertFalse(netguard.url_public("ws://127.0.0.1:9000/socket"))
        self.assertFalse(netguard.url_public("wss://10.0.0.1/"))
        self.assertTrue(netguard.url_public("wss://8.8.8.8/"))


if __name__ == "__main__":
    unittest.main()
