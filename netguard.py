"""Проверка, что адрес ведёт наружу, а не на сам сервер или в локальную сеть.

Инструменты модели открывают адреса, которые называет пользователь или подсовывает прочитанная страница.
Без проверки «открой http://127.0.0.1:…» отдавало ответ внутренних сервисов сервера (админка, метаданные
облака), а публичная ссылка с перенаправлением на внутренний адрес обходила проверку одного первого имени.
Поэтому проверяется каждый адрес по пути: исходный, каждое перенаправление и каждый запрос страницы в браузере.
"""
import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlparse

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
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        return parsed.scheme.lower() in ("data", "blob", "about")
    return host_public(parsed.hostname or "")


async def aurl_public(url: str) -> bool:
    """То же, но запрос к DNS — в потоке: он не должен останавливать остальные чаты."""
    return await asyncio.to_thread(url_public, url)
