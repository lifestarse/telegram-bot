"""Админка основного бота (LONA, @gemenidickbot): кто писал, переписка, состояние и журнал."""
from flask import jsonify, request, send_file
from pathlib import Path
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.request

from .host import BASE_DIR, admin_only, bp

BOT_DIR = Path("/opt/telegram-bot")
ARCHIVE = BOT_DIR / "archive.db"          # вся переписка бота: chat_id, role (user / model / note), text, ts
NAMES = BOT_DIR / "lona_names.json"       # {chat_id: {"title", "kind", "ts"}} — имена чатов из Telegram, на сутки
UI = os.path.join(BASE_DIR, "lona_ui.html")
SERVICE = "telegram-bot"
BUSINESS = 10 ** 15                        # чаты, где бот отвечает от имени владельца: 10^15 + id собеседника
_AUTHOR = re.compile(r"^\[([^\]\n]{1,80})\]:")


def _token() -> str:
    for line in (BOT_DIR / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("TELEGRAM="):
            return line.split("=", 1)[1].strip()
    return ""


def _db() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{ARCHIVE}?mode=ro", uri=True, timeout=5)


def _names() -> dict:
    try:
        d = json.loads(NAMES.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _known_name(uid: int) -> str:
    """Имя человека по базам юзерботов: там он подписан так, как его видно в чатах."""
    for db in [BOT_DIR / "userbot_data" / "userbot.db", *sorted(BOT_DIR.glob("instances/*/data/userbot.db"))]:
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3) as c:
                row = c.execute("SELECT name FROM messages WHERE sender_id = ? AND name != '' ORDER BY date DESC LIMIT 1",
                                (uid,)).fetchone()
            if row and row[0]:
                return str(row[0])[:80]
        except sqlite3.Error:
            continue
    return ""


def _resolve(ids: list[int], names: dict) -> dict:
    """Имена чатов у Telegram (getChat). Не больше 12 запросов за раз; не вышло — остаётся номер."""
    token, changed, now = _token(), False, time.time()
    for cid in ids[:12]:
        key = str(cid)
        if key in names and now - names[key].get("ts", 0) < 86400:
            continue
        ask = cid - BUSINESS if cid >= BUSINESS else cid
        rec = {"title": "", "kind": "бизнес-чат" if cid >= BUSINESS else "группа" if cid < 0 else "личка", "ts": now}
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getChat?chat_id={ask}", timeout=6) as r:
                c = (json.load(r) or {}).get("result") or {}
            who = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("title") or ""
            rec["title"] = (who + (f" (@{c['username']})" if c.get("username") else "")).strip()
        except Exception:  # noqa: BLE001 — человек мог не писать боту напрямую: имени тогда не узнать
            pass
        if not rec["title"] and ask > 0:
            rec["title"] = _known_name(ask)   # боту напрямую не писал — берём имя из переписок юзерботов
        names[key] = rec
        changed = True
    if changed:
        try:
            NAMES.write_text(json.dumps(names, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
    return names


@bp.get("/lona")
def lona_page():
    return send_file(UI, max_age=0)


@bp.get("/api/lona/overview")
def lona_overview():
    if (r := admin_only()) is not None:
        return r
    try:
        days = max(1, min(365, int(request.args.get("days", 30))))
    except ValueError:
        days = 30
    now = time.time()
    with _db() as c:
        rows = c.execute(
            "SELECT chat_id, SUM(role = 'user'), SUM(role = 'model'), MAX(ts), "
            "SUM(role = 'user' AND ts > ?), SUM(role = 'user' AND ts > ?) "
            "FROM messages WHERE ts > ? GROUP BY chat_id ORDER BY MAX(ts) DESC LIMIT 200",
            (now - 86400, now - 7 * 86400, now - days * 86400)).fetchall()
        chats = []
        for cid, users, models, last, d1, d7 in rows:
            lastmsg = c.execute("SELECT role, text FROM messages WHERE chat_id = ? AND role IN ('user', 'model') "
                                "ORDER BY id DESC LIMIT 1", (cid,)).fetchone() or ("", "")
            authors: dict = {}
            if cid < 0:   # в группах автор стоит в начале текста: «[Имя (@ник)]: …»
                for (text,) in c.execute("SELECT text FROM messages WHERE chat_id = ? AND role = 'user' AND ts > ?",
                                         (cid, now - days * 86400)):
                    m = _AUTHOR.match(text or "")
                    if m:
                        authors[m.group(1)] = authors.get(m.group(1), 0) + 1
            chats.append({"id": cid, "user": users or 0, "model": models or 0, "last": last, "day": d1 or 0, "week": d7 or 0,
                          "last_role": lastmsg[0], "last_text": (lastmsg[1] or "")[:160],
                          "authors": sorted(authors.items(), key=lambda x: -x[1])[:12]})
        months = c.execute("SELECT strftime('%Y-%m', ts, 'unixepoch'), SUM(role = 'user'), COUNT(DISTINCT chat_id) "
                           "FROM messages GROUP BY 1 ORDER BY 1 DESC LIMIT 6").fetchall()
        total = c.execute("SELECT COUNT(DISTINCT chat_id), COUNT(*) FROM messages").fetchone()
    names = _resolve([x["id"] for x in chats], _names())
    for x in chats:
        n = names.get(str(x["id"])) or {}
        x["kind"] = n.get("kind") or ("бизнес-чат" if x["id"] >= BUSINESS else "группа" if x["id"] < 0 else "личка")
        x["title"] = n.get("title") or ""
    active = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True).stdout.strip()
    since = subprocess.run(["systemctl", "show", SERVICE, "-p", "ActiveEnterTimestamp", "--value"],
                           capture_output=True, text=True).stdout.strip()
    return jsonify({"ok": True, "running": active == "active", "since": since, "days": days, "chats": chats,
                    "months": [{"month": m, "user": u or 0, "chats": n} for m, u, n in months],
                    "total_chats": total[0], "total_messages": total[1]})


@bp.get("/api/lona/chat")
def lona_chat():
    if (r := admin_only()) is not None:
        return r
    try:
        cid = int(request.args.get("id", ""))
        limit = max(1, min(300, int(request.args.get("limit", 80))))
        before = int(request.args.get("before", 0))
    except ValueError:
        return jsonify({"ok": False, "error": "нужен номер чата"}), 400
    with _db() as c:
        rows = c.execute("SELECT id, role, text, ts FROM messages WHERE chat_id = ? AND role IN ('user', 'model') "
                         + ("AND id < ? " if before else "") + "ORDER BY id DESC LIMIT ?",
                         (cid, before, limit) if before else (cid, limit)).fetchall()
    return jsonify({"ok": True, "messages": [{"id": i, "role": role, "text": (text or "")[:6000], "ts": ts}
                                             for i, role, text, ts in reversed(rows)], "more": len(rows) == limit})


@bp.get("/api/lona/log")
def lona_log():
    if (r := admin_only()) is not None:
        return r
    out = subprocess.run(["journalctl", "-u", SERVICE, "-n", "400", "--no-pager", "-o", "cat"],
                         capture_output=True, text=True, timeout=20).stdout
    keep = [ln for ln in out.splitlines() if "HTTP Request" not in ln and "is handled" not in ln and "getUpdates" not in ln]
    return jsonify({"ok": True, "lines": [ln[:400] for ln in keep[-120:]]})


@bp.post("/api/lona/restart")
def lona_restart():
    if (r := admin_only()) is not None:
        return r
    p = subprocess.run(["systemctl", "restart", SERVICE], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        return jsonify({"ok": False, "error": (p.stderr or "не перезапустился")[:200]})
    return jsonify({"ok": True})


# ---------- очередь моделей, промпты и настройки основного бота ----------
from ..core import MAIN, _env_read, _env_write   # noqa: E402

# Промпты, очередь моделей, MCP-серверы и инструкции инструментов в git — это умолчания. Правки отсюда
# пишутся в STATE (state/ в .gitignore) с тем же относительным путём, а бот берёт копию, если она есть
# (overrides.py в папке бота). Раньше админка переписывала сами файлы из git, рабочая копия становилась
# «грязной», и deploy/deploy.sh отказывался выкатывать.
STATE = BOT_DIR / "state"


def _effective(default: Path) -> Path:
    """Файл, который сейчас читает бот: правка из state/, если есть, иначе умолчание из git."""
    o = STATE / default.relative_to(BOT_DIR)
    return o if o.exists() else default


def _write_atomic(target: Path, text: str) -> None:
    """Через временный файл с уникальным именем: бот перечитывает промпт по mtime и не должен застать его
    недописанным, а два сохранения сразу (две вкладки, бот и админка) не должны делить один .tmp."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)   # mkstemp даёт 0600, а читают правку процессы бота
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _save(default: Path, text: str) -> None:
    """Пишет правку файла из git в state/ (тот же относительный путь)."""
    _write_atomic(STATE / default.relative_to(BOT_DIR), text)


CHAIN = BOT_DIR / "lona_providers.json"
CHAIN_TITLES = {
    "gemini:strong": ("Gemini: сильные", "около 20 ответов в сутки на ключ", "GEMINI_API_KEY"),
    "gemini:lite": ("Gemini: облегчённые", "flash-lite, около 500 в сутки на ключ", "GEMINI_API_KEY"),
    "fallback:nvidia": ("NVIDIA", "бесплатно; nemotron, inkling, minimax — с инструментами", "NVIDIA_API_KEY"),
    "fallback:deepseek": ("DeepSeek", "платно, около $0.002 за ответ; быстрая, с инструментами", "DEEPSEEK_API_KEY"),
    "fallback:sambanova": ("SambaNova", "бесплатно; MiniMax, GLM, Gemma", "SAMBANOVA_API_KEY"),
}
CHAIN_DEFAULT = ["gemini:strong", "gemini:lite", "fallback:sambanova", "fallback:nvidia", "fallback:deepseek"]
TOOL_DOCS = BOT_DIR / "tool_docs"         # полные инструкции инструментов: бот читает их через tool_help
TOOL_DOCS_AUTO = STATE / "tool_docs_auto"  # инструкции, которых нет в git: их раскладывает сам бот (tools.write_tool_docs)
PROMPTS = {"main": ("prompt.md", "Системный промпт бота"), "secretary": ("secretary_prompt.md", "Промпт секретаря")}
# (ключ env, подпись, вид, по умолчанию, наименьшее, наибольшее | варианты)
SETTINGS = [
    ("THINKING_LEVEL", "Глубина размышления сильных моделей", "select", "HIGH", ["LOW", "HIGH"], None),
    ("HISTORY_MAX_TOKENS", "Сколько диалога помнит, токенов", "int", 50000, 5000, 200000),
    ("MAX_TOOL_CALLS", "Сколько шагов с инструментами на один ответ", "int", 12, 1, 30),
    ("RUN_PYTHON", "Запуск кода в песочнице (1 — да, 0 — нет)", "select", "1", ["1", "0"], None),
    ("RUN_PYTHON_TIMEOUT", "Потолок на выполнение кода, секунд", "int", 30, 5, 300),
    ("ANTISPAM_BURST", "Антиспам: сообщений подряд за короткое окно", "int", 5, 1, 50),
    ("ANTISPAM_HOURLY", "Антиспам: сообщений в час от одного человека", "int", 40, 1, 1000),
    ("SECRETARY_DELAY", "Секретарь: через сколько секунд отвечает за вас", "int", 120, 0, 3600),
    ("TIMEZONE", "Часовой пояс для напоминаний и дат", "text", "Europe/Moscow", None, None),
]


def _has_key(env: dict, prefix: str) -> bool:
    return any(k.startswith(prefix) and v for k, v in env.items())


MODELS_SNAPSHOT = BOT_DIR / "lona_models.json"   # какие модели сейчас знает бот (он сам обновляет этот файл)
PROVIDER_INFO = {   # провайдер -> (название, пояснение, ключ в .env)
    "nvidia": ("NVIDIA", "бесплатно", "NVIDIA_API_KEY"),
    "deepseek": ("DeepSeek", "платно, около $0.002 за ответ", "DEEPSEEK_API_KEY"),
    "sambanova": ("SambaNova", "бесплатно", "SAMBANOVA_API_KEY"),
}
NO_KEY_MODELS = {"deepseek": ["deepseek-flash"]}   # показать строку и без ключа: видно, что провайдер есть


def _chain_known(env: dict) -> dict:
    """Все модели по одной: id -> (название, пояснение, есть ли ключ). Порядок — как у бота по умолчанию."""
    try:
        snap = json.loads(MODELS_SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        snap = {}
    gem = _has_key(env, "GEMINI_API_KEY")
    known = {}
    for m in snap.get("strong") or []:
        known[f"gemini:{m}"] = (f"Gemini: {m}", "сильная, около 20 ответов в сутки на ключ", gem)
    for m in snap.get("lite") or []:
        known[f"gemini:{m}"] = (f"Gemini: {m}", "облегчённая, около 500 в сутки на ключ", gem)
    fb = dict(snap.get("fallback") or {})
    for prov, models in NO_KEY_MODELS.items():
        fb.setdefault(prov, models)
    for prov, models in fb.items():
        title, note, key = PROVIDER_INFO.get(prov, (prov, "", prov.upper() + "_API_KEY"))
        for m in models:
            known[f"fallback:{prov}/{m}"] = (f"{title}: {m.split('/')[-1]}", note, _has_key(env, key))
    return known


def _chain_expand(eid: str, known: dict) -> list:
    """Старые записи называли группу целиком («сильные Gemini», провайдер) — раскрываем в отдельные модели."""
    if eid in ("gemini:strong", "gemini:lite"):
        word = "сильная" if eid.endswith("strong") else "облегчённая"
        return [k for k, v in known.items() if k.startswith("gemini:") and v[1].startswith(word)]
    if eid.startswith("fallback:") and "/" not in eid:
        return [k for k in known if k.startswith(eid + "/")]
    return [eid]


@bp.route("/api/lona/providers", methods=["GET", "POST"])
def lona_providers():
    if (r := admin_only()) is not None:
        return r
    env = _env_read(MAIN)
    known = _chain_known(env)
    o = STATE / CHAIN.relative_to(BOT_DIR)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("reset"):
            # «Как в git»: правку убираем, и бот снова берёт очередь из файла в git (вместе с её обновлениями)
            o.unlink(missing_ok=True)
            return jsonify({"ok": True})
        chain, seen = [], set()
        for x in body.get("chain") or []:
            eid = str((x or {}).get("id", ""))
            if eid in known and eid not in seen:
                seen.add(eid)
                chain.append({"id": eid, "on": bool(x.get("on"))})
        if not any(x["on"] and known[x["id"]][2] for x in chain):
            return jsonify({"ok": False, "error": "Нужна хотя бы одна включённая модель с ключом — иначе боту нечем отвечать"})
        if _chain_view(chain, known)[0] == _chain_view(_chain_saved(CHAIN), known)[0]:
            # Очередь совпала с той, что в git, — правку не держим: тогда изменения очереди в git доходят до бота
            o.unlink(missing_ok=True)
        else:
            _save(CHAIN, json.dumps({"chain": chain}, ensure_ascii=False, indent=1))
        return jsonify({"ok": True})
    chain, custom = _chain_view(_chain_saved(_effective(CHAIN)), known)
    return jsonify({"ok": True, "custom": custom, "edited": o.exists(), "chain": [
        {"id": x["id"], "on": x["on"], "name": known[x["id"]][0], "title": known[x["id"]][1], "ready": known[x["id"]][2]}
        for x in chain]})


def _chain_saved(f: Path):
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("chain")
    except (OSError, ValueError, AttributeError):
        return None


def _chain_view(saved, known: dict) -> tuple:
    """Очередь по моделям, как её увидит бот: (список {id, on}, задана ли она файлом)."""
    custom = isinstance(saved, list)
    chain, have = [], set()
    for x in (saved if custom else [{"id": eid, "on": known[eid][2]} for eid in known]):
        if not isinstance(x, dict):
            continue
        for eid in _chain_expand(str(x.get("id", "")), known):
            if eid in known and eid not in have:
                have.add(eid)
                chain.append({"id": eid, "on": bool(x.get("on"))})
    # новая модель, которой в сохранённой очереди ещё нет: Gemini — в конец включённой (как у бота), прочие — выключенными
    chain += [{"id": eid, "on": eid.startswith("gemini:")} for eid in known if eid not in have]
    return chain, custom


@bp.route("/api/lona/prompt", methods=["GET", "POST"])
def lona_prompt():
    if (r := admin_only()) is not None:
        return r
    name = request.args.get("name", "main")
    tool = name[5:] if name.startswith("tool:") and re.fullmatch(r"[a-z_]{2,40}", name[5:]) else ""
    if tool and any((d / f"{tool}.md").exists() for d in (TOOL_DOCS, STATE / "tool_docs", TOOL_DOCS_AUTO)):
        # Умолчание — файл из git, а для инструмента без него — копия, которую разложил бот
        f = TOOL_DOCS / f"{tool}.md"
        base = f if f.exists() else TOOL_DOCS_AUTO / f.name
        title = f"Инструкция инструмента {tool}"   # полная инструкция (tool_help)
    elif name in PROMPTS:
        f = base = BOT_DIR / PROMPTS[name][0]
        title = PROMPTS[name][1]
    else:
        return jsonify({"ok": False, "error": "нет такого текста"}), 404
    cur = _effective(f)
    if cur == f:
        cur = base
    o = STATE / f.relative_to(BOT_DIR)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("reset"):
            # «Как в git»: прежний текст остаётся в .bak-admin, а бот снова читает умолчание
            if o.exists():
                _write_atomic(o.with_name(o.name + ".bak-admin"), o.read_text(encoding="utf-8"))
                o.unlink()
            return jsonify({"ok": True})
        text = str(body.get("text", "")).replace("\r\n", "\n").strip()
        if len(text) < 50:
            return jsonify({"ok": False, "error": "Промпт слишком короткий — похоже на ошибку, не сохраняю"})
        if len(text) > 40000:
            return jsonify({"ok": False, "error": "Промпт длиннее 40 000 знаков"})
        if cur.exists():   # прежняя версия остаётся рядом с правкой: откатить можно вручную
            _write_atomic(o.with_name(o.name + ".bak-admin"), cur.read_text(encoding="utf-8"))
        if base.exists() and base.read_text(encoding="utf-8").strip() == text:
            # Вернули текст как в умолчании — правку убираем: тогда новые версии из git снова доходят до бота
            o.unlink(missing_ok=True)
        else:
            _save(f, text + "\n")
        return jsonify({"ok": True, "size": len(text)})
    tools = {x.stem for d in (TOOL_DOCS, STATE / "tool_docs", TOOL_DOCS_AUTO) for x in d.glob("*.md")}
    return jsonify({"ok": True, "title": title, "text": cur.read_text(encoding="utf-8") if cur.exists() else "",
                    "custom": cur != base, "tools": sorted(tools)})


@bp.route("/api/lona/settings", methods=["GET", "POST"])
def lona_settings():
    if (r := admin_only()) is not None:
        return r
    env = _env_read(MAIN)
    if request.method == "POST":
        body = (request.get_json(silent=True) or {}).get("values") or {}
        for key, title, kind, default, lo, hi in SETTINGS:
            if key not in body:
                continue
            val = str(body[key]).strip()
            if kind == "int":
                if not re.fullmatch(r"\d{1,9}", val) or not lo <= int(val) <= hi:
                    return jsonify({"ok": False, "error": f"«{title}»: нужно число от {lo} до {hi}"})
            elif kind == "select":
                if val not in lo:
                    return jsonify({"ok": False, "error": f"«{title}»: допустимо {', '.join(lo)}"})
            elif not re.fullmatch(r"[A-Za-z0-9_+\-/]{1,60}", val):
                return jsonify({"ok": False, "error": f"«{title}»: недопустимое значение"})
            env[key] = val
        _env_write(MAIN, env)
        p = subprocess.run(["systemctl", "restart", SERVICE], capture_output=True, text=True, timeout=60)
        return jsonify({"ok": p.returncode == 0, "error": (p.stderr or "")[:200]})
    return jsonify({"ok": True, "fields": [
        {"key": key, "title": title, "kind": kind, "value": env.get(key, str(default)),
         "options": lo if kind == "select" else None, "min": lo if kind == "int" else None,
         "max": hi if kind == "int" else None} for key, title, kind, default, lo, hi in SETTINGS]})


# ---------- внешние инструменты (MCP-серверы): какие подключены ----------
MCP_SERVERS = BOT_DIR / "mcp_servers.json"
MCP_CACHE = BOT_DIR / "mcp_tools_cache.json"
# Щелчок вкл/выкл запоминается разницей {имя: on} поверх списка из git (как читает mcp_hub.servers),
# а не копией всего списка: новые серверы и исправленные адреса из git продолжают доходить до бота.
MCP_ON = STATE / "mcp_servers_on.json"


@bp.route("/api/lona/mcp", methods=["GET", "POST"])
def lona_mcp():
    if (r := admin_only()) is not None:
        return r
    try:
        items = json.loads(_effective(MCP_SERVERS).read_text(encoding="utf-8"))
        items = [s for s in items if isinstance(s, dict)]
    except (OSError, ValueError, TypeError):
        items = []
    try:
        on = json.loads(MCP_ON.read_text(encoding="utf-8"))
        on = {str(k): bool(v) for k, v in on.items()} if isinstance(on, dict) else {}
    except (OSError, ValueError, AttributeError):
        on = {}
    full = STATE / MCP_SERVERS.relative_to(BOT_DIR)   # полная копия, перенесённая вручную при переходе на state/
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if body.get("reset"):
            MCP_ON.unlink(missing_ok=True)
            full.unlink(missing_ok=True)
            MCP_CACHE.unlink(missing_ok=True)
            return jsonify({"ok": True})
        hit = next((s for s in items if s.get("name") == body.get("name")), None)
        if not hit:
            return jsonify({"ok": False, "error": "нет такого источника"}), 404
        on[hit["name"]] = bool(body.get("on"))
        on = {k: v for k, v in on.items() if any(s.get("name") == k and bool(s.get("on")) != v for s in items)}
        if on:
            _write_atomic(MCP_ON, json.dumps(on, ensure_ascii=False, indent=1))
        else:
            MCP_ON.unlink(missing_ok=True)   # всё как в списке — правку не держим
        MCP_CACHE.unlink(missing_ok=True)   # бот соберёт список инструментов заново при первом обращении
        return jsonify({"ok": True})
    try:
        cache = json.loads(MCP_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    names: dict = {}
    for t in cache.get("tools") or []:
        names.setdefault(t.get("server"), []).append(t.get("name"))
    return jsonify({"ok": True, "checked": cache.get("ts", 0), "edited": bool(on) or full.exists(), "servers": [
        {"name": s.get("name"), "title": s.get("title") or s.get("name"), "on": on.get(s.get("name"), bool(s.get("on"))),
         "tools": names.get(s.get("name"), [])} for s in items]})
