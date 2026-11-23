"""Счётчики расхода: перенос за ключом при смене ключей."""
from pathlib import Path
from .core import BOT, MAIN, _data, _dir


def _usage_path(name: str) -> Path:
    return BOT / "usage.db" if name == MAIN else _dir(name) / "usage.db"


def _db_change(path: Path, change) -> None:
    """Одна короткая транзакция; сбой учёта не должен мешать смене ключа."""
    import sqlite3
    if not path.exists():
        return
    try:
        con = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            change(con, tables)
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        print(f"учёт ключей ({path.name}) не перенесён:", exc)


def _rekey_usage(name: str, before: list[str], after: list[str]) -> None:
    """Базы хранят расход под номером ключа (№1, №2…), а номера сдвигаются при замене ключей. Переносим счётчики
    вслед за самими ключами, а расход удалённых — под номер 0, чтобы новый ключ не получал чужую статистику."""
    if before == after:
        return
    from datetime import datetime
    from zoneinfo import ZoneInfo
    move = {i + 1: after.index(v) + 1 if v in after else 0 for i, v in enumerate(before)}
    day = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")

    def usage_db(con, tables):
        if "usage" in tables:
            rows = con.execute("SELECT key, model, ok, quota, err, last FROM usage WHERE day = ? AND key > 0",
                               (day,)).fetchall()
            con.execute("DELETE FROM usage WHERE day = ? AND key > 0", (day,))
            for key, model, ok, quota, err, last in rows:
                con.execute("INSERT INTO usage (day, key, model, ok, quota, err, last) VALUES (?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(day, key, model) DO UPDATE SET ok = ok + excluded.ok, "
                            "quota = quota + excluded.quota, err = err + excluded.err, "
                            "last = MAX(COALESCE(last, 0), COALESCE(excluded.last, 0))",
                            (day, move.get(key, 0), model, ok, quota, err, last))
        if "exhausted" in tables:
            rows = con.execute("SELECT key, model, quota_id, until FROM exhausted").fetchall()
            con.execute("DELETE FROM exhausted")
            con.executemany("INSERT OR REPLACE INTO exhausted (key, model, quota_id, until) VALUES (?, ?, ?, ?)",
                            [(move[k], m, q, u) for k, m, q, u in rows if move.get(k)])
        if "recent" in tables:
            rows = con.execute("SELECT family, key, ts FROM recent").fetchall()
            con.execute("DELETE FROM recent")
            con.executemany("INSERT INTO recent (family, key, ts) VALUES (?, ?, ?)",
                            [(f, move[k], t) for f, k, t in rows if move.get(k)])

    def vector_db(con, tables):
        if "vec_budget" not in tables:
            return
        rows = con.execute("SELECT key, n FROM vec_budget WHERE day = ?", (day,)).fetchall()   # здесь номера с нуля
        con.execute("DELETE FROM vec_budget WHERE day = ?", (day,))
        for key, n in rows:
            new = move.get(key + 1, 0)
            if new:
                con.execute("INSERT INTO vec_budget (day, key, n) VALUES (?, ?, ?) "
                            "ON CONFLICT(day, key) DO UPDATE SET n = n + excluded.n", (day, new - 1, n))

    _db_change(_usage_path(name), usage_db)
    _db_change(_data(name) / "userbot.db", vector_db)
