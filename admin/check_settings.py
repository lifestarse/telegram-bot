"""Проверяет, что схема настроек админки совпадает с тем, что читает userbot.py.

Запуск из корня репозитория: python admin/check_settings.py
Источник правды по умолчаниям — код бота: панель должна показывать то, с чем бот реально работает.
"""
import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "admin" / "botadmin" / "settings_schema.py"
BOT = ROOT / "userbot.py"


def load_schema() -> list[tuple]:
    tree = ast.parse(SCHEMA.read_text(encoding="utf-8"))
    env: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in ("_VOICES", "SETTINGS"):
            exec(compile(ast.Expression(node.value), "schema", "eval"), env, env)  # только литералы и _VOICES
            env[node.targets[0].id] = eval(compile(ast.Expression(node.value), "schema", "eval"), env)
    return [item for _group, items in env["SETTINGS"] for item in items]


def to_raw(kind: str, value):
    if kind == "pct":
        return float(value) / 100
    if kind == "min":
        return float(value) * 60
    return value


def code_default(source: str, key: str) -> str | None:
    found = re.search(r'getenv\(\s*"%s"\s*,\s*"([^"]*)"' % re.escape(key), source)
    if found:
        return found.group(1)
    short = key.removeprefix("USERBOT_CHECK_").lower()
    if key.startswith("USERBOT_CHECK_") and re.search(r'CHECKS = \{k for k in \([^)]*"%s"' % short, source):
        return "1"   # проверки читаются общим циклом: USERBOT_CHECK_<ВИД>, по умолчанию включены
    return None


def main() -> int:
    source = BOT.read_text(encoding="utf-8")
    problems = []
    items = load_schema()
    keys = [item[0] for item in items]
    problems += [f"{k}: поле встречается в схеме дважды" for k in sorted({k for k in keys if keys.count(k) > 1})]
    for key, _title, _hint, kind, low, high, default in items:
        raw = code_default(source, key)
        if raw is None:
            problems.append(f"{key}: бот не читает эту настройку")
            continue
        if kind.startswith("sel:"):
            if raw != default:
                problems.append(f"{key}: в панели {default}, у бота {raw}")
            if raw not in kind[4:].split(","):
                problems.append(f"{key}: значения бота {raw} нет в списке панели")
            continue
        if abs(float(raw) - float(to_raw(kind, default))) > 1e-9:
            problems.append(f"{key}: в панели {to_raw(kind, default)}, у бота {raw}")
        if not low <= default <= high:
            problems.append(f"{key}: значение по умолчанию {default} вне границ {low}..{high}")
    for line in problems:
        print("РАСХОЖДЕНИЕ", line)
    print(f"проверено полей: {len(items)}, расхождений: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
