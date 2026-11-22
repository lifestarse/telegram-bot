"""Докачивает дыры в истории и сортирует файл по id."""
import asyncio, json, sys
sys.path.insert(0, "/opt/telegram-bot")
import userbot
async def main():
    c = userbot.client(); await c.start(phone=userbot.PHONE)
    entity = await userbot.join(c)
    path = userbot._history_file(entity)
    recs = {}
    for line in path.open(encoding="utf-8"):
        r = json.loads(line); recs[r["id"]] = r
    ids = sorted(recs)
    gaps = [(a, b) for a, b in zip(ids, ids[1:]) if b - a > 50]
    userbot.log.info("дыры: %s", gaps)
    n = 0
    for a, b in gaps:
        async for msg in c.iter_messages(entity, reverse=True, min_id=a, max_id=b):
            if msg.action:
                continue
            recs[msg.id] = userbot._record(msg, await msg.get_sender()); n += 1
            if n % 500 == 0:
                userbot.log.info("докачка: %d…", n)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for i in sorted(recs):
            f.write(json.dumps(recs[i], ensure_ascii=False) + "\n")
    tmp.replace(path)
    with path.with_suffix(".txt").open("w", encoding="utf-8") as dst:
        for i in sorted(recs):
            r = recs[i]; dst.write(f"{r['date'][:16].replace('T', ' ')}  {userbot._line(r, -1)}\n")
    userbot.log.info("докачка: +%d, всего %d", n, len(recs))
    await c.disconnect()
asyncio.run(main())
