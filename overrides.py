"""Правки из админки LONA лежат отдельно от кода, в state/ (папка в .gitignore).

Промпты, очередь моделей, список MCP-серверов и инструкции инструментов в git — это умолчания.
Раньше админка переписывала их на месте, рабочая копия становилась «грязной», и deploy/deploy.sh
отказывался выкатывать. Теперь админка пишет копию в state/ с тем же относительным путём
(state/prompt.md, state/tool_docs/web_search.md…), а бот берёт копию, если она есть, иначе умолчание.
Модуль без зависимостей: его импортируют config, tools, mcp_hub и gemini_client.
"""
import os
import tempfile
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


def write_atomic(target: Path, text: str) -> None:
    """Пишет файл через временный рядом с ним. Имя временного уникальное: два сохранения одновременно
    (две вкладки админки, бот и админка, три процесса бота при старте) не должны делить один .tmp —
    иначе один os.replace падает с FileNotFoundError, а чужой текст может оказаться под нашим именем."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        # mkstemp создаёт файл 0600; правку из админки читают процессы бота — права как у обычной записи
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write(default: Path, text: str) -> Path:
    """Сохраняет правку атомарно: бот перечитывает промпт по mtime и не должен застать его наполовину записанным."""
    o = override_path(default)
    write_atomic(o, text)
    return o


def active() -> list[str]:
    """Какие правки из админки сейчас действуют (пути внутри state/) — бот пишет их в журнал при старте:
    правка заслоняет файл из git, и обновления этого файла до бота не доходят, пока её не убрать."""
    if not STATE_DIR.is_dir():
        return []
    return sorted(str(f.relative_to(STATE_DIR)) for f in STATE_DIR.rglob("*")
                  if f.is_file() and not f.name.endswith((".tmp", ".bak-admin"))
                  and f.relative_to(STATE_DIR).parts[0] != "tool_docs_auto")
