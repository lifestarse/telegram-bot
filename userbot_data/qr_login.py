"""Вход юзербота по QR. Пишет qr.png и qr_status (waiting / ok ... / 2fa / expired);
при QR_TG=1 ещё шлёт обновляемую картинку владельцу через @gemenidickbot."""
import asyncio
import io
import json
import os
import sys

import aiohttp
import qrcode

sys.path.insert(0, "/opt/telegram-bot")
import userbot  # noqa: E402
from telethon.errors import SessionPasswordNeededError  # noqa: E402

OUT = userbot.DATA / "qr.png"
STATUS = userbot.DATA / "qr_status"
TOKEN = os.environ.get("TELEGRAM", "")
# Кому слать QR — первый id из OWNER_IDS (.env). Раньше id был зашит в код, и экземпляр
# с чужим .env отправлял бы QR входа в чужой аккаунт. Владельца нет — в Telegram не шлём.
OWNER = next((int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()), None)
TG = bool(TOKEN) and os.environ.get("QR_TG") == "1" and OWNER is not None
if os.environ.get("QR_TG") == "1" and OWNER is None:
    print("ВНИМАНИЕ: OWNER_IDS не задан — QR в Telegram не отправляю, он есть только на странице админки.",
          file=sys.stderr)
API = f"https://api.telegram.org/bot{TOKEN}/"
CAP = ("QR для входа юзербота. Отсканируй со ВТОРОГО аккаунта: "
       "Настройки → Устройства → Подключить устройство. Обновляется сам.")
FINAL = {"expired": "QR истёк.", "2fa": "QR принят, нужен облачный пароль (2FA)."}


def png(url: str) -> bytes:
    b = io.BytesIO()
    qrcode.make(url).save(b, "PNG")
    tmp = OUT.with_suffix(".tmp")
    tmp.write_bytes(b.getvalue())
    tmp.replace(OUT)
    return b.getvalue()


async def main() -> None:
    # Сервис уже работает с этой сессией: второй процесс на том же файле сессии
    # даёт «database is locked» и может сбросить вход. Вход тогда и не нужен.
    import subprocess
    if subprocess.run(["systemctl", "is-active", "--quiet", "userbot"]).returncode == 0:
        STATUS.write_text("ok уже вошёл, сервис userbot работает (для нового входа сначала останови его)")
        return
    STATUS.write_text("waiting")
    c = userbot.client()
    await c.connect()
    if await c.is_user_authorized():
        u = await c.get_me()
        STATUS.write_text(f"ok {u.first_name} @{u.username} {u.id}")
        await c.disconnect()
        return
    qr = await c.qr_login()
    async with aiohttp.ClientSession() as s:
        mid = None
        data = png(qr.url)
        if TG:
            fd = aiohttp.FormData()
            fd.add_field("chat_id", str(OWNER))
            fd.add_field("caption", CAP)
            fd.add_field("photo", data, filename="qr.png", content_type="image/png")
            r = await (await s.post(API + "sendPhoto", data=fd)).json()
            mid = r["result"]["message_id"]

        async def tg_edit(caption: str, photo: bytes | None = None) -> None:
            if not mid:
                return
            fd = aiohttp.FormData()
            fd.add_field("chat_id", str(OWNER))
            fd.add_field("message_id", str(mid))
            if photo:
                fd.add_field("media", json.dumps({"type": "photo", "media": "attach://p", "caption": caption}))
                fd.add_field("p", photo, filename="qr.png", content_type="image/png")
                await s.post(API + "editMessageMedia", data=fd)
            else:
                fd.add_field("caption", caption)
                await s.post(API + "editMessageCaption", data=fd)

        res = "expired"
        for _ in range(24):  # ~10 минут
            try:
                u = await qr.wait(timeout=25)
                res = f"ok {u.first_name} @{u.username} {u.id}"
                break
            except asyncio.TimeoutError:
                await qr.recreate()
                try:
                    url = qr.url
                except AttributeError:  # отсканировали в момент пересоздания — Telethon вернул успех
                    u = await c.get_me()
                    res = f"ok {u.first_name} @{u.username} {u.id}"
                    break
                await tg_edit(CAP, png(url))
            except SessionPasswordNeededError:
                res = "2fa"
                break
        STATUS.write_text(res)
        OUT.unlink(missing_ok=True)
        await tg_edit(FINAL.get(res, "✅ Вход выполнен."))
    await c.disconnect()


asyncio.run(main())
