"""Внешние инструменты для бота: MCP-серверы с подгрузкой по требованию.

В запрос к модели уходят только два инструмента — «найти внешний инструмент» и «вызвать его». Сами
описания и схемы десятков внешних инструментов в системный промпт не попадают: модель получает их,
когда ищет под задачу. Список серверов — mcp_servers.json (можно править и выключать в админке LONA).
"""
import asyncio
import json
import logging
import re
import time
from pathlib import Path

import httpx

import overrides

log = logging.getLogger(__name__)

ROOT = Path(__file__).parent
SERVERS_FILE = ROOT / "mcp_servers.json"      # [{"name", "title", "url", "on", "headers"?}]; правка админки — state/mcp_servers.json
CACHE_FILE = ROOT / "mcp_tools_cache.json"    # {"ts", "tools": [{"server", "name", "description", "schema"}]}
CACHE_TTL = 24 * 3600
RESULT_CHARS = 12000
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
_lock = asyncio.Lock()

# Серверы, которые отвечают без входа в аккаунт (проверено 05.12.2026). Остальные из набора Claude
# (почта, календарь, CRM, платежи…) требуют личного входа владельца через OAuth — боту их не передать.
DEFAULT_SERVERS = [
    {"name": "pubmed", "title": "PubMed — медицинские и биологические статьи", "url": "https://pubmed.mcp.claude.com/mcp", "on": True},
    {"name": "biorxiv", "title": "bioRxiv и medRxiv — препринты", "url": "https://hcls.mcp.claude.com/biorxiv/mcp", "on": True},
    {"name": "trials", "title": "ClinicalTrials.gov — клинические испытания", "url": "https://hcls.mcp.claude.com/clinical_trials/mcp", "on": True},
    {"name": "chembl", "title": "ChEMBL — лекарства, соединения, мишени", "url": "https://hcls.mcp.claude.com/chembl/mcp", "on": True},
    {"name": "opentargets", "title": "Open Targets — гены, болезни, мишени", "url": "https://mcp.platform.opentargets.org/mcp", "on": True},
    {"name": "shopify", "title": "Shopify — названия, домены и макеты магазина", "url": "https://setup.shopify.com/mcp", "on": False},
]


# Админка меняет только вкл/выкл: в state/ хранится разница {имя: on} поверх списка из git, а не копия
# всего списка. Иначе после первого же щелчка новые серверы и исправленные адреса из git до бота не доходили бы.
ON_FILE = overrides.STATE_DIR / "mcp_servers_on.json"


def _on_map() -> dict:
    try:
        data = json.loads(ON_FILE.read_text(encoding="utf-8"))
        return {str(k): bool(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _base() -> list[dict]:
    """Список без правок вкл/выкл: из git (или полная копия в state/mcp_servers.json, перенесённая вручную)."""
    try:
        data = json.loads(overrides.path(SERVERS_FILE).read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            return [s for s in data if isinstance(s, dict) and s.get("name") and s.get("url")]
    except (OSError, ValueError):
        pass
    return [dict(s) for s in DEFAULT_SERVERS]


def servers() -> list[dict]:
    on = _on_map()
    return [{**s, "on": on[s["name"]]} if s["name"] in on else s for s in _base()]


def save_servers(items: list[dict]) -> None:
    """Запоминает только вкл/выкл (файл в git не трогаем); совпадает с умолчанием — правку убираем."""
    want = {s.get("name"): bool(s.get("on")) for s in items if isinstance(s, dict)}
    delta = {s["name"]: want[s["name"]] for s in _base() if s["name"] in want and want[s["name"]] != bool(s.get("on"))}
    if delta:
        overrides.write_atomic(ON_FILE, json.dumps(delta, ensure_ascii=False, indent=1))
    else:
        ON_FILE.unlink(missing_ok=True)
    CACHE_FILE.unlink(missing_ok=True)   # состав изменился — список инструментов соберём заново


def _parse(resp: httpx.Response) -> dict:
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                try:
                    return json.loads(line[5:].strip())
                except ValueError:
                    continue
        return {}
    try:
        return resp.json()
    except ValueError:
        return {}


async def _rpc(server: dict, method: str, params: dict | None = None, timeout: float = 60) -> dict:
    """Один вызов сервера: знакомство (initialize) и сам запрос. Возвращает result или бросает RuntimeError."""
    headers = {**_HEADERS, **(server.get("headers") or {})}
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c:
        r = await c.post(server["url"], headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "lona-bot", "version": "1.0"}}})
        if r.status_code != 200:
            raise RuntimeError(f"сервер ответил {r.status_code}" + (" — нужен вход в аккаунт" if r.status_code in (401, 403) else ""))
        sid = r.headers.get("mcp-session-id")
        if sid:
            headers["Mcp-Session-Id"] = sid
        await c.post(server["url"], headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        r = await c.post(server["url"], headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}})
        data = _parse(r)
        if data.get("error"):
            raise RuntimeError(str(data["error"].get("message") or data["error"])[:300])
        if r.status_code != 200 or "result" not in data:
            raise RuntimeError(f"сервер ответил {r.status_code}")
        return data["result"]


async def all_tools(force: bool = False) -> list[dict]:
    """Все инструменты включённых серверов. Список хранится сутки: серверы опрашиваем редко."""
    async with _lock:
        if not force:
            try:
                cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                if time.time() - cache.get("ts", 0) < CACHE_TTL:
                    return cache["tools"]
            except (OSError, ValueError, KeyError):
                pass
        active = [s for s in servers() if s.get("on")]

        async def one(s: dict) -> list[dict]:
            try:
                res = await _rpc(s, "tools/list", timeout=25)
                return [{"server": s["name"], "name": t["name"], "description": (t.get("description") or "").strip(),
                         "schema": t.get("inputSchema") or {}} for t in res.get("tools") or []]
            except Exception as exc:  # noqa: BLE001
                log.warning("MCP %s: список инструментов не получен: %s", s["name"], str(exc)[:120])
                return []
        found = [t for part in await asyncio.gather(*(one(s) for s in active)) for t in part]
        if found:
            try:
                CACHE_FILE.write_text(json.dumps({"ts": time.time(), "tools": found}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        log.info("MCP: внешних инструментов %s с %s серверов", len(found), len(active))
        return found


def _words(text: str) -> set[str]:
    return {w[:6] for w in re.findall(r"[^\W\d_]{3,}", (text or "").lower())}


async def search(query: str, limit: int = 6) -> str:
    """Внешние инструменты под задачу: имя, описание и параметры. Пустой запрос — что вообще подключено."""
    tools = await all_tools()
    titles = {s["name"]: s.get("title", s["name"]) for s in servers()}
    if not tools:
        return "Внешние инструменты сейчас недоступны."
    if not (query or "").strip():
        by: dict = {}
        for t in tools:
            by.setdefault(t["server"], []).append(t["name"])
        return ("Подключённые внешние источники (ищи инструмент словами задачи, по-английски точнее):\n"
                + "\n".join(f"- {titles.get(s, s)}: {', '.join(n)}" for s, n in by.items()))
    q = _words(query)
    scored = []
    for t in tools:
        text = f"{t['name'].replace('_', ' ')} {t['description']} {titles.get(t['server'], '')}"
        score = len(q & _words(text)) + 2 * len(q & _words(t["name"].replace("_", " ") + " " + t["server"]))
        if score:
            scored.append((score, t))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return ("По этим словам внешних инструментов не нашлось. Попробуй английские слова задачи (article, trial, drug, "
                "gene, preprint) или вызови поиск с пустым запросом — покажу всё подключённое.")
    out = []
    for _, t in scored[:max(1, min(int(limit or 6), 10))]:
        out.append(f"### {t['server']}.{t['name']}\n{t['description'][:1800]}\nПараметры (JSON Schema): "
                   + json.dumps(t["schema"], ensure_ascii=False)[:2500])
    return ("Найденные внешние инструменты. Вызывай через ext_tool_call(tool=\"сервер.имя\", arguments={...}):\n\n"
            + "\n\n".join(out))


async def call(tool: str, arguments: dict | None = None) -> str:
    server_name, _, name = (tool or "").partition(".")
    server = next((s for s in servers() if s["name"] == server_name and s.get("on")), None)
    if not server or not name:
        return "Такого внешнего инструмента нет. Имя должно быть вида «сервер.инструмент» — найди его через ext_tools_search."
    known = {t["name"] for t in await all_tools() if t["server"] == server_name}
    if known and name not in known:
        return f"У «{server_name}» нет инструмента «{name}». Есть: {', '.join(sorted(known))}."
    try:
        res = await _rpc(server, "tools/call", {"name": name, "arguments": arguments or {}})
    except Exception as exc:  # noqa: BLE001
        return f"Внешний инструмент {tool} не ответил: {str(exc)[:300] or type(exc).__name__}"
    parts = []
    for item in res.get("content") or []:
        if item.get("type") == "text":
            parts.append(item.get("text") or "")
        elif item.get("type") in ("resource", "image"):
            parts.append(f"[{item.get('type')}]")
    text = "\n".join(parts).strip() or json.dumps(res.get("structuredContent") or {}, ensure_ascii=False)
    if res.get("isError"):
        return f"Внешний инструмент {tool} вернул ошибку: {text[:1500]}"
    log.info("MCP %s: %s символов", tool, len(text))
    return text[:RESULT_CHARS] + ("\n[…ответ обрезан]" if len(text) > RESULT_CHARS else "")
