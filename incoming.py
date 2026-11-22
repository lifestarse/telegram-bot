"""Приём вложений от пользователя: документы и голосовые сообщения.

Файл сохраняется в generated/, откуда его видят read_file, grep_file
и run_python — те же инструменты, что работают с созданными файлами.
Из документов сразу вытаскивается текст, чтобы модель поняла содержимое,
не тратя лишний шаг.
"""
import logging
import uuid
from pathlib import Path

from config import FILES_DIR, INCOMING_MAX_BYTES, INCOMING_PREVIEW_CHARS

log = logging.getLogger(__name__)

# Что умеем разбирать без сторонних сервисов.
TEXT_SUFFIXES = {
    ".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml", ".ini", ".log",
    ".py", ".js", ".ts", ".html", ".css", ".sql", ".sh", ".bat", ".c", ".cpp",
    ".java", ".go", ".rs", ".php", ".rb", ".srt", ".vtt",
}


def save_incoming(name: str, data: bytes) -> Path:
    """Кладёт присланный файл в рабочую папку под безопасным именем."""
    from tools import _safe_name

    FILES_DIR.mkdir(parents=True, exist_ok=True)
    # Префикс, как у создаваемых файлов: два человека могут прислать report.pdf.
    path = FILES_DIR / f"{uuid.uuid4().hex[:8]}_{_safe_name(name)}"
    path.write_bytes(data)
    return path


def extract_text(path: Path) -> str:
    """Достаёт текст из файла. Пустая строка — формат не текстовый."""
    suffix = path.suffix.lower()

    if suffix in TEXT_SUFFIXES:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log.warning("Не прочитать %s: %s", path.name, exc)
            return ""

    if suffix == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            pages = [(page.extract_text() or "") for page in reader.pages]
            return "\n".join(pages).strip()
        except Exception as exc:  # noqa: BLE001 — битые PDF не редкость
            log.warning("PDF %s не разобран: %s", path.name, exc)
            return ""

    if suffix in (".docx", ".doc"):
        try:
            import docx

            document = docx.Document(str(path))
            parts = [p.text for p in document.paragraphs]
            # Таблицы игнорировать нельзя: в договорах и отчётах там суть.
            for table in document.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
            return "\n".join(parts).strip()
        except Exception as exc:  # noqa: BLE001
            log.warning("DOCX %s не разобран: %s", path.name, exc)
            return ""

    return ""


def describe(path: Path, caption: str = "") -> str:
    """Готовит для модели описание присланного файла с началом текста."""
    size = path.stat().st_size
    # Прячем служебный префикс: модель должна работать с понятным именем.
    shown = path.name.split("_", 1)[-1]

    text = extract_text(path)
    header = f"[Пользователь прислал файл «{shown}», {size // 1024} КБ]"
    if caption:
        header += f"\nПодпись: {caption}"

    if not text:
        return (
            f"{header}\n"
            f"Текст из этого формата не извлекается. Файл лежит на диске под именем "
            f"«{shown}» — можешь обработать его через run_python, если нужно."
        )

    preview = text[:INCOMING_PREVIEW_CHARS]
    tail = (
        f"\n[...показано {len(preview)} из {len(text)} символов. "
        f"Файл целиком доступен как «{shown}»: читай read_file, ищи grep_file]"
        if len(text) > INCOMING_PREVIEW_CHARS
        else ""
    )
    return f"{header}\nСодержимое:\n{preview}{tail}"


def too_big(size: int) -> bool:
    return size > INCOMING_MAX_BYTES
