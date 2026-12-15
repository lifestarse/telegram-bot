"""Правки из админки LONA лежат отдельно от кода, в state/ (папка в .gitignore).

Промпты, очередь моделей, список MCP-серверов и инструкции инструментов в git — это умолчания.
Раньше админка переписывала их на месте, рабочая копия становилась «грязной», и deploy/deploy.sh
отказывался выкатывать. Теперь админка пишет копию в state/ с тем же относительным путём
(state/prompt.md, state/tool_docs/web_search.md…), а бот берёт копию, если она есть, иначе умолчание.
Модуль без зависимостей: его импортируют config, tools, mcp_hub и gemini_client.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"


def _rel(default: Path) -> Path:
    """Путь умолчания относительно папки бота; файл вне неё (PROMPT_FILE=/abs/путь) — просто по имени."""
    try:
        return Path(default).resolve().relative_to(ROOT)
    except ValueError:
        return Path(Path(default).name)


def override_path(default: Path) -> Path:
    """Куда админка кладёт правку этого файла."""
    return STATE_DIR / _rel(default)


def path(default: Path) -> Path:
    """Файл, который действует сейчас: правка из админки, если есть, иначе умолчание из git."""
    o = override_path(default)
    return o if o.exists() else Path(default)


def write(default: Path, text: str) -> Path:
    """Сохраняет правку через временный файл: бот перечитывает промпт по mtime и не должен застать его наполовину записанным."""
    o = override_path(default)
    o.parent.mkdir(parents=True, exist_ok=True)
    tmp = o.with_name(o.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, o)
    return o
