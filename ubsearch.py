"""Поиск по истории юзербота для админки: запускается отдельным процессом и печатает JSON.

Отдельный процесс нужен из-за словоформ: библиотека морфологии стоит в окружении бота,
а админка работает в своём.
    python ubsearch.py search "слова" [чат] [автор]
    python ubsearch.py around <чат> <id>
"""
import json
import sys

import ubdb


def brief(r: dict) -> dict:
    return {"chat": r.get("chat"), "id": r["id"], "date": r["date"][:16].replace("T", " "), "name": r["name"],
            "text": r["text"][:600], "media": r["media"][:300], "how": r.get("how", ""), "reply_to": r.get("reply_to")}


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "search":
        q = sys.argv[2] if len(sys.argv) > 2 else ""
        chat = sys.argv[3] if len(sys.argv) > 3 else ""
        author = (sys.argv[4] if len(sys.argv) > 4 else "").lower().strip()
        chats = sorted(ubdb.counts())
        want = 60
        res = []
        # Номера сообщений у чатов свои, поэтому «свежие первыми» берём по каждому чату отдельно.
        for c in ([chat] if chat in chats else chats):
            # С фильтром по автору берём с запасом: отсеется большая часть.
            got = ubdb.search(q, chat=c, limit=want * (8 if author else 1), newest=True)
            if author:
                got = [r for r in got if author in r["name"].lower()]
            res += got[:want]
        # По смыслу — в конец списка: то, что про то же самое другими словами. Векторы есть
        # не у всех сообщений (они пополняются постепенно), поэтому это дополнение, а не замена.
        try:
            import asyncio

            import ubvec
            have = {(r["chat"], r["id"]) for r in res}

            async def by_meaning():
                out = []
                for c in ([chat] if chat in chats else chats):
                    out += [r for r in await ubvec.search(q, c, k=12, floor=0.70) if (r["chat"], r["id"]) not in have]
                return out
            close = asyncio.run(by_meaning())
            if author:
                close = [r for r in close if author in r["name"].lower()]
            res += sorted(close, key=lambda r: -r["score"])[:15]
        except Exception:  # noqa: BLE001 — без векторов поиск по словам всё равно работает
            pass
        order = {"слово": 0, "часть слова": 1, "похожее": 2, "по смыслу": 3}
        # Точные совпадения выше; среди найденного с опечатками — сначала самые похожие;
        # при прочих равных — свежие первыми.
        res.sort(key=lambda r: r["date"], reverse=True)
        res.sort(key=lambda r: (order.get(r.get("how"), 3), -r.get("score", 1.0)))
        print(json.dumps({"ok": True, "results": [brief(r) for r in res[:want]], "more": len(res) > want,
                          "chats": chats}, ensure_ascii=False))
    elif cmd == "vecstats":
        import ubvec
        print(json.dumps({"ok": True, "chats": ubvec.stats()}, ensure_ascii=False))
    elif cmd == "around":
        chat, msg_id = sys.argv[2], int(sys.argv[3])
        print(json.dumps({"ok": True, "id": msg_id,
                          "results": [brief({**r, "chat": chat}) for r in ubdb.around(chat, msg_id, 5, 5)]},
                         ensure_ascii=False))
    else:
        print(json.dumps({"ok": False, "error": "неизвестная команда"}))


if __name__ == "__main__":
    main()
