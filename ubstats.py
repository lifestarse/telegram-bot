"""Статистика по участникам чата: кто самый «буйный».
Запуск: .venv/bin/python ubstats.py <чат> [дней=30] [мин. сообщений=150]"""
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import ubdb

MAT = re.compile(r"\b\w*(?:ху[йяеёию]|пизд|еба|ёба|ебл|ебу|ебн|бля|сука|суч|мудак|мудил|долбо|гандон|пидор|пидр|залуп|шлюх|даун|дебил|уеб|уёб)\w*", re.I)
UTC_OFFSET = 2
METRICS = [("mat", "мат", 1.5), ("caps", "капс", 1.0), ("flood", "флуд", 1.0), ("rep", "повторы", 1.0),
           ("night", "ночь", 0.7), ("mono", "сам с собой", 0.8), ("excl", "!!!/???", 0.6)]


def collect(chat: str, days: int = 30, min_msgs: int = 150, me_id: int = 0) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    # Своим соединением только для чтения: под общим замком базы обход большого чата на секунды
    # останавливал запись и чтение во всех остальных чатах.
    rows = ubdb._read_only(
        "SELECT id, date, sender_id, name, text, media FROM messages WHERE chat = ? AND date >= ? ORDER BY id",
        (chat, since))
    u = defaultdict(lambda: {"n": 0, "mat": 0, "caps": 0, "night": 0, "excl": 0, "words": 0, "media": 0,
                             "texts": Counter(), "hours": Counter(), "run": 0, "maxrun": 0, "name": ""})
    prev = None
    for _id, date, sid, name, text, media in rows:
        if not sid or sid == me_id or (name or "").lower().rstrip(")").endswith("bot"):
            prev = sid
            continue
        d = u[sid]
        d["name"] = (re.sub(r"[\u0600-\u08ff\u0300-\u036f]+", "", re.sub(r"\s*\(@\w+\)$", "", name or "?")).strip(" .") or "?")[:28]
        d["n"] += 1
        t = (text or "").strip()
        dt = datetime.fromisoformat(date)
        d["hours"][dt.strftime("%Y%m%d%H")] += 1
        if 1 <= (dt.hour + UTC_OFFSET) % 24 < 6:
            d["night"] += 1
        if media:
            d["media"] += 1
        d["run"] = d["run"] + 1 if prev == sid else 1
        d["maxrun"] = max(d["maxrun"], d["run"])
        prev = sid
        if not t:
            continue
        d["words"] += len(t.split())
        d["mat"] += len(MAT.findall(t))
        letters = [c for c in t if c.isalpha()]
        if len(letters) >= 6 and sum(c.isupper() for c in letters) / len(letters) > 0.7:
            d["caps"] += 1
        if re.search(r"[!?]{3,}", t):
            d["excl"] += 1
        if len(t) >= 4:
            d["texts"][t.lower()] += 1
    out = []
    for sid, d in u.items():
        n = d["n"]
        if n < min_msgs:
            continue
        out.append({"id": sid, "name": d["name"], "n": n,
                    "mat": 100 * d["mat"] / n, "caps": 100 * d["caps"] / n, "night": 100 * d["night"] / n,
                    "excl": 100 * d["excl"] / n, "flood": max(d["hours"].values()),
                    "rep": 100 * sum(c - 1 for c in d["texts"].values() if c > 1) / n,
                    "mono": d["maxrun"], "media": 100 * d["media"] / n, "words": d["words"] / n})
    if len(out) >= 3:
        for key, _label, _w in METRICS:
            vals = [x[key] for x in out]
            mu, sd = statistics.mean(vals), statistics.pstdev(vals) or 1.0
            for x in out:
                x["z_" + key] = max(-2.0, min(4.0, (x[key] - mu) / sd))
        for x in out:
            x["score"] = sum(w * x["z_" + k] for k, _l, w in METRICS)
            x["why"] = ", ".join(l for k, l, _w in sorted(METRICS, key=lambda m: -x["z_" + m[0]])[:2] if x["z_" + k] > 0.8)
    else:
        for x in out:
            x["score"], x["why"] = 0.0, ""
    return sorted(out, key=lambda x: -x["score"])


if __name__ == "__main__":
    chat = sys.argv[1]
    top = collect(chat, int(sys.argv[2]) if len(sys.argv) > 2 else 30, int(sys.argv[3]) if len(sys.argv) > 3 else 150,
                  int(sys.argv[4]) if len(sys.argv) > 4 else 0)
    print(f"{'#':>2} {'имя':28} {'балл':>5} {'сообщ':>6} {'мат/100':>7} {'капс%':>5} {'флуд/ч':>6} {'повт%':>5} {'ночь%':>5} {'подряд':>6}  чем выделяется")
    for i, x in enumerate(top[:15], 1):
        print(f"{i:>2} {x['name']:28} {x['score']:>5.1f} {x['n']:>6} {x['mat']:>7.1f} {x['caps']:>5.1f} {x['flood']:>6} "
              f"{x['rep']:>5.1f} {x['night']:>5.1f} {x['mono']:>6}  {x['why']}")
