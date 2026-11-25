"""Общее для тестов: куски serve_group из userbot.py и тестовый ролик."""
import ast
import functools
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@functools.cache
def serve_group_tree(path: Path = ROOT / "userbot.py") -> ast.AsyncFunctionDef:
    """Разбор userbot.py занимает доли секунды, поэтому делаем его один раз на все тесты."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "serve_group")


def serve_group_parts(names: set[str], ns: dict) -> dict:
    """Выполняет в ns определения из serve_group с этими именами (функции и присваивания) в порядке файла.

    serve_group целиком нужен живой Telegram, поэтому модерацию проверяем по частям. Вложенные функции
    берут всё, чего им не хватает (mod, style_file, title, c…), из ns как глобальные имена.
    """
    path = ROOT / "userbot.py"
    group = serve_group_tree(path)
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


def make_clip(folder: Path) -> tuple[bytes, bytes]:
    """Ролик 4 с: белый кадр, красный квадрат появляется только с 3-й секунды. Возвращает (mp4, первый кадр JPEG)."""
    clip, first = folder / "clip.mp4", folder / "first.jpg"
    vf = "drawbox=x=100:y=60:w=120:h=120:color=red:t=fill:enable='gte(t,3)'"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=320x240:d=4:r=10",
                    "-vf", vf, "-pix_fmt", "yuv420p", "-c:v", "libx264", str(clip)], check=True, timeout=60)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(clip), "-frames:v", "1", str(first)],
                   check=True, timeout=60)
    return clip.read_bytes(), first.read_bytes()
