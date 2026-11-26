"""Общее для тестов: куски serve_group из userbot.py и тестовый ролик."""
import ast
import functools
import json
import shutil
import subprocess
import tempfile
from collections import deque
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@functools.cache
def serve_group_tree() -> ast.AsyncFunctionDef:
    """Разбор userbot.py занимает доли секунды, поэтому делаем его один раз на все тесты."""
    tree = ast.parse((ROOT / "userbot.py").read_text(encoding="utf-8"))
    return next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "serve_group")


def serve_group_parts(names: set[str], ns: dict) -> dict:
    """Выполняет в ns определения из serve_group с этими именами (функции и присваивания) в порядке файла.

    serve_group целиком нужен живой Telegram, поэтому модерацию проверяем по частям. Вложенные функции
    берут всё, чего им не хватает (mod, style_file, title, c…), из ns как глобальные имена.
    """
    path = ROOT / "userbot.py"
    group = serve_group_tree()
    found: dict[str, list] = {}
    for node in ast.walk(group):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if name in names:
            found.setdefault(name, []).append(node)
    missing = sorted(names - found.keys())
    twice = sorted(k for k, v in found.items() if len(v) > 1)
    if missing or twice:
        raise LookupError(f"serve_group: не найдено {missing}, определено больше одного раза {twice}")
    for node in sorted((v[0] for v in found.values()), key=lambda n: n.lineno):
        exec(compile(ast.Module([node], type_ignores=[]), str(path), "exec"), ns)  # noqa: S102
    return ns


class FakeClient:
    """Клиент Telegram, который только запоминает отправленное: (чат, текст, ответом на)."""

    def __init__(self):
        self.sent: list[tuple] = []

    async def send_message(self, entity, text, reply_to=None, parse_mode=None):
        self.sent.append((entity, text, reply_to))
        return SimpleNamespace(id=1000 + len(self.sent))


def moderation_chat(style: dict, parts: set[str], **extra) -> dict:
    """Части serve_group для чата с такими настройками (они же лежат в его style-файле), с подставным клиентом."""
    import userbot as u   # здесь, а не наверху: окружение тестов уже выставлено пакетом tests

    folder = Path(tempfile.mkdtemp(dir=u.DATA))
    style_file = folder / "style_test.json"
    style_file.write_text(json.dumps(style, ensure_ascii=False), encoding="utf-8")
    ns = dict(vars(u))
    ns.update(style=dict(style), style_file=style_file, title="Тестовый чат", by_name="Админ", c=FakeClient(),
              entity="chat", record_sent=lambda m, text: None, mod_last={}, mod_times=deque(), mod_sent={}, staff=u.modstaff.Staff(), staff_has=lambda rec: False, admins_start=lambda: None,
              modlog_file=folder / "modlog.json")
    ns.update(extra)
    return serve_group_parts(parts, ns)


def make_clip(folder: Path) -> tuple[bytes, bytes]:
    """Ролик 4 с: белый кадр, красный квадрат появляется только с 3-й секунды. Возвращает (mp4, первый кадр JPEG)."""
    clip, first = folder / "clip.mp4", folder / "first.jpg"
    vf = "drawbox=x=100:y=60:w=120:h=120:color=red:t=fill:enable='gte(t,3)'"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=320x240:d=4:r=10",
                    "-vf", vf, "-pix_fmt", "yuv420p", "-c:v", "libx264", str(clip)], check=True, timeout=60)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(clip), "-frames:v", "1", str(first)],
                   check=True, timeout=60)
    return clip.read_bytes(), first.read_bytes()
