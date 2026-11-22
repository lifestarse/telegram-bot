"""Доля сообщений с опечатками среди последних N человеческих сообщений группы."""
import asyncio, json, sys
sys.path.insert(0, "/opt/telegram-bot")
import userbot as u, gemini_client
from google.genai import types
from config import MODELS, WEAK_MODELS

PROMPT = """Тебе дают пронумерованные сообщения из чата. Для каждого определи, есть ли в нём ОПЕЧАТКА или ОРФОГРАФИЧЕСКАЯ ОШИБКА — нечаянная: пропущенная/лишняя/переставленная/не та буква, слитно-раздельно, «тся/ться», безграмотное написание слова.
НЕ считается: сленг и намеренные сокращения (щас, чо, норм, спс), мат, отсутствие запятых, точек и заглавных, «е» вместо «ё», латиница/транслит, эмодзи, имена и ники.
Верни только JSON: {"typos": [номера сообщений с опечатками]}"""

async def main(stem, n=2000):
    recs = [json.loads(l) for l in open(u.DATA / f"{stem}.jsonl", encoding="utf-8")]
    msgs = [r for r in recs if not u.is_bot(r) and r["sender_id"] != 1173505037 and len(r["text"].split()) >= 2][-n:]
    cfg = types.GenerateContentConfig(system_instruction=PROMPT, response_mime_type="application/json", temperature=0)
    models = list(dict.fromkeys(WEAK_MODELS + MODELS))
    flagged, total = 0, 0
    for i in range(0, len(msgs), 150):
        batch = msgs[i:i + 150]
        text = "\n".join(f"{j}. {r['text'][:300].replace(chr(10), ' ')}" for j, r in enumerate(batch))
        raw = None
        for _ in range(3):
            resp, _m = await gemini_client._request(models, "secretary", [gemini_client.user_part(text)], cfg=cfg)
            raw = resp.text
            if raw:
                break
        if not raw:
            print("пачка пропущена (модель не ответила)"); continue
        ids = {int(x) for x in json.loads(raw).get("typos", []) if str(x).isdigit() and int(x) < len(batch)}
        flagged += len(ids); total += len(batch)
        if i == 0:
            print("примеры:", [batch[j]["text"][:60] for j in sorted(ids)[:8]])
    words = sum(len(r["text"].split()) for r in msgs) / len(msgs)
    rate = flagged / total
    print(f"{stem}: {flagged}/{total} сообщений с опечатками = {rate:.1%}, в среднем {words:.1f} слова")
    (u.DATA / f"style_{stem}.json").write_text(json.dumps({"typo_rate": round(rate, 3), "avg_words": round(words, 1), "sample": total}))

for s in sys.argv[1:]:
    asyncio.run(main(s))
