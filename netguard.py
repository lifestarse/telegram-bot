"""Проверка, что адрес ведёт наружу, а не на сам сервер или в локальную сеть.

Инструменты модели открывают адреса, которые называет пользователь или подсовывает прочитанная страница.
Без проверки «открой http://127.0.0.1:…» отдавало ответ внутренних сервисов сервера (админка, метаданные
облака), а публичная ссылка с перенаправлением на внутренний адрес обходила проверку одного первого имени.
Поэтому проверяется каждый адрес по пути: исходный, каждое перенаправление и каждый запрос страницы в браузере.

Одной проверки имени мало: aiohttp и браузер потом разрешают имя ещё раз сами, и подставной DNS с коротким
TTL (DNS rebinding) на проверке отвечает публичным адресом, а на соединении — 127.0.0.1. Поэтому решение
принимается там же, где выбирается адрес для соединения: PublicResolver для aiohttp и SOCKS-прокси для браузера
сами разрешают имя один раз, проверяют все адреса и соединяются именно с проверенным.
"""
import asyncio
import ipaddress
import logging
import socket
import time
from urllib.parse import urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger(__name__)

_TTL = 300
_cache: dict[str, tuple[bool, float]] = {}


def host_public(host: str) -> bool:
    """Все адреса имени — публичные. Имя не разрешилось — считаем закрытым."""
    host = (host or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return False
    hit = _cache.get(host)
    if hit and time.monotonic() - hit[1] < _TTL:
        return hit[0]
    try:
        try:
            ok = ipaddress.ip_address(host).is_global   # адрес числом — без запроса к DNS
        except ValueError:
            infos = socket.getaddrinfo(host, None)
            ok = bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)
    except Exception:  # noqa: BLE001
        ok = False
    if len(_cache) > 2000:
        _cache.clear()
    _cache[host] = (ok, time.monotonic())
    return ok


def url_public(url: str) -> bool:
    """http(s)-адрес на публичный хост. Прочие схемы (data:, blob:, about:) в сеть не ходят — не наше дело."""
    try:
        parsed = urlparse(url if "//" in url else "//" + url)
    except ValueError:
        return False
    # ws/wss — тот же сетевой запрос к хосту (WebSocket из браузера), проверяем так же, как http(s).
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https", "ws", "wss"):
        return parsed.scheme.lower() in ("data", "blob", "about")
    return host_public(parsed.hostname or "")


async def aurl_public(url: str) -> bool:
    """То же, но запрос к DNS — в потоке: он не должен останавливать остальные чаты."""
    return await asyncio.to_thread(url_public, url)


def _ip_global(ip: str) -> bool:
    try:
        return ipaddress.ip_address(str(ip).split("%")[0]).is_global
    except ValueError:
        return False


class NotPublicError(OSError):
    """Имя разрешилось во внутренний адрес. OSError — чтобы aiohttp завернул её в обычную ошибку соединения."""


class PublicResolver(AbstractResolver):
    """Резолвер для aiohttp: пускает соединение, только если ВСЕ адреса имени публичные.

    aiohttp соединяется ровно с теми адресами, что вернул резолвер, а SNI и Host берёт из ссылки, —
    значит, адрес проверен и закреплён в одном шаге, и повторного разрешения имени между ними нет.
    Кэш DNS у коннектора хранит уже проверенный ответ, так что и он ничего не подменит.
    """

    def __init__(self, inner: AbstractResolver | None = None):
        self._inner = inner or ThreadedResolver()   # системный getaddrinfo — тот же, что у host_public

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        infos = await self._inner.resolve(host, port, family)
        bad = [i["host"] for i in infos if not _ip_global(i["host"])]
        if not infos or bad:
            log.warning("netguard: %s разрешился во внутренний адрес %s — соединение запрещено", host, bad[:3])
            raise NotPublicError(f"адрес не публичный: {host}")
        return infos

    async def close(self) -> None:
        await self._inner.close()


def connector(**kwargs) -> aiohttp.TCPConnector:
    """Коннектор aiohttp, который соединяется только с публичными адресами (числовые адреса в ссылке aiohttp
    в резолвер не отдаёт — их отсекает url_public до запроса, а подменить число через DNS нельзя)."""
    return aiohttp.TCPConnector(resolver=PublicResolver(), **kwargs)


# --- SOCKS5-прокси для браузера ---
# page.route видит не всё: WebSocket, запросы service worker и WebRTC идут мимо него, а Chromium разрешает имя
# сам, после нашей проверки. Через локальный SOCKS5-прокси имя разрешаем мы (Playwright при socks5 запрещает
# Chromium собственный DNS: --host-resolver-rules="MAP * ~NOTFOUND"), проверяем адрес и соединяемся с ним же.
# Обратная петля тоже идёт через прокси: Playwright убирает её из списка исключений сам.

_SOCKS_CONNECT_TIMEOUT = 15


async def resolve_public(host: str, port: int) -> list[str]:
    """Адреса имени для соединения; NotPublicError, если хоть один из них внутренний."""
    host = (host or "").strip().strip("[]").rstrip(".")
    try:
        ipaddress.ip_address(host.split("%")[0])
        ips = [host]
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(i[4][0] for i in infos))
    if not ips or not all(_ip_global(ip) for ip in ips):
        raise NotPublicError(f"адрес не публичный: {host}")
    return ips


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (OSError, asyncio.IncompleteReadError):
        pass


async def _socks_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Одно соединение SOCKS5 (без пароля, только CONNECT): RFC 1928."""
    upstream = None
    try:
        ver, nmethods = await reader.readexactly(2)
        if ver != 5:
            return
        await reader.readexactly(nmethods)
        writer.write(b"\x05\x00")
        await writer.drain()

        def reply(code: int) -> None:
            writer.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))

        _ver, cmd, _rsv, atyp = await reader.readexactly(4)
        if atyp == 1:
            host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        elif atyp == 3:
            host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("ascii", "replace")
        else:
            reply(8)   # тип адреса не поддерживается
            return
        port = int.from_bytes(await reader.readexactly(2), "big")
        if cmd != 1:
            reply(7)   # BIND и UDP браузеру не нужны
            return

        try:
            ips = await resolve_public(host, port)
        except NotPublicError:
            log.warning("netguard: браузер пытался открыть внутренний адрес %s:%s — запрещено", host, port)
            reply(2)   # запрещено правилами
            return
        except OSError:
            reply(4)   # имя не разрешилось
            return

        for ip in ips:   # соединяемся с проверенным адресом, а не с именем — второго разрешения нет
            try:
                upstream = await asyncio.wait_for(asyncio.open_connection(ip, port), _SOCKS_CONNECT_TIMEOUT)
                break
            except (OSError, asyncio.TimeoutError):
                continue
        if upstream is None:
            reply(5)   # не соединилось
            return
        reply(0)
        await writer.drain()
        up_reader, up_writer = upstream
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
    except (OSError, asyncio.IncompleteReadError, ValueError):
        pass
    finally:
        for w in (writer, upstream[1] if upstream else None):
            if w is not None:
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass


async def start_socks_proxy(host: str = "127.0.0.1") -> asyncio.base_events.Server:
    """Поднимает прокси на свободном порту локальной петли; порт — server.sockets[0].getsockname()[1]."""
    return await asyncio.start_server(_socks_client, host, 0)
