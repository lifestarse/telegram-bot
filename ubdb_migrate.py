"""Разовый перенос данных юзербота из файлов в userbot.db.

Запускать при ОСТАНОВЛЕННОМ сервисе userbot. Исходные файлы не трогает.
Повторный запуск безопасен: история дозаписывается без дублей.
"""
import json
import sys
import time
from pathlib import Path

import ubdb

DATA = Path(__file__).parent / "userbot_data"


def read_jsonl(path: Path):
    bad = 0
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if isinstance(r.get("id"), int) and r.get("date"):
                    yield r
                else:
                    bad += 1
            except ValueError:
                bad += 1
    if bad:
        print(f"   {path.name}: пропущено битых строк: {bad}")


def main() -> None:
    t0 = time.time()
    chats = sorted(p for p in DATA.glob("*.jsonl") if not p.name.endswith(".old.jsonl"))
    for path in chats:
        chat = path.stem
        old = DATA / f"{chat}.old.jsonl"
        n_old = n_new = 0
        ids = set()
        # Сначала старая докачка, потом основной файл: при совпадении id остаётся запись
        # из основного (в ней есть описания картинок). В основном файле при дублях
        # побеждает последняя строка — как и было при чтении ленты.
        for src, replace in ((old, False), (path, True)):
            if not src.exists():
                continue
            batch = []
            for r in read_jsonl(src):
                batch.append(r)
                ids.add(r["id"])
                if len(batch) >= 5000:
                    ubdb.add_many(chat, batch, replace=replace)
                    batch = []
                if replace:
                    n_new += 1
                else:
                    n_old += 1
            ubdb.add_many(chat, batch, replace=replace)
        lo, hi, cnt = ubdb.bounds(chat)
        ok = "OK" if cnt == len(ids) else f"НЕ СХОДИТСЯ: уникальных id в файлах {len(ids)}"
        print(f"{chat}: строк в файлах {n_old}+{n_new}, в базе {cnt} (#{lo}…#{hi}) — {ok}")

    pf = DATA / "people.json"
    if pf.exists():
        people = json.loads(pf.read_text(encoding="utf-8"))
        ubdb.save_people(people)
        back = ubdb.load_people()
        print(f"люди: в файле {len(people)}, в базе {len(back)} — {'OK' if back == people else 'НЕ СХОДИТСЯ'}")

    sf = DATA / "seen_media.json"
    if sf.exists():
        seen = json.loads(sf.read_text(encoding="utf-8"))
        conn = ubdb.db()
        conn.execute("BEGIN")
        now = time.time()
        # Порядок в файле — от давно виденных к недавним; сохраняем его во времени.
        conn.executemany("INSERT OR REPLACE INTO seen_media (key, descr, ts) VALUES (?, ?, ?)",
                         [(k, v, now - len(seen) + i) for i, (k, v) in enumerate(seen.items())])
        conn.execute("COMMIT")
        n = conn.execute("SELECT COUNT(*) FROM seen_media").fetchone()[0]
        print(f"описания картинок: в файле {len(seen)}, в базе {n} — {'OK' if n >= len(seen) else 'НЕ СХОДИТСЯ'}")

    cf = DATA / "sticker_checks.json"
    if cf.exists():
        checks = json.loads(cf.read_text(encoding="utf-8"))
        for k, v in checks.items():
            ubdb.sticker_put(k, v)
        n = ubdb.db().execute("SELECT COUNT(*) FROM sticker_checks").fetchone()[0]
        print(f"проверки стикеров: в файле {len(checks)}, в базе {n} — {'OK' if n >= len(checks) else 'НЕ СХОДИТСЯ'}")

    ubdb.db().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"готово за {time.time() - t0:.1f} c, размер базы {ubdb.DB_PATH.stat().st_size / 1e6:.0f} МБ")


if __name__ == "__main__":
    if "--yes" not in sys.argv:
        sys.exit("Запускать при остановленном сервисе userbot: python ubdb_migrate.py --yes")
    main()
