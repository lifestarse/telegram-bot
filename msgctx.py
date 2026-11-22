"""Контекст входящего сообщения для модели: автор, на что ответили, что переслано.

Общий для основного бота и секретаря. Без этого ответ реплаем на старое
сообщение модель привязывала к последнему обмену, а пересланный чужой текст
принимала за слова самого собеседника.
"""
from aiogram.types import Message


def sender_name(message) -> str:
    """Как зовут отправителя: имя, а в скобках @username, если он есть."""
    # Анонимный админ или канал пишут от имени чата: from_user у них общий служебный.
    chat = getattr(message, "sender_chat", None)
    if chat:
        return chat.title or "канал"
    user = getattr(message, "from_user", None)
    if not user:
        return "неизвестный"
    name = " ".join(filter(None, (user.first_name, user.last_name))).strip()
    if user.username:
        return f"{name} (@{user.username})" if name else f"@{user.username}"
    return name or f"id{user.id}"


def snippet(message, limit: int = 200) -> str:
    """Начало текста сообщения (или подписи), а для медиа — что это."""
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if not text:
        for attr, kind in (("photo", "фото"), ("document", "файл"), ("voice", "голосовое"),
                           ("video", "видео"), ("sticker", "стикер"), ("audio", "аудио")):
            if getattr(message, attr, None):
                return f"[{kind}]"
        return "[без текста]"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def origin_name(origin) -> str:
    """Кто автор пересланного (четыре вида источника в Bot API 7+)."""
    for path in (("sender_user",), ("sender_user_name",), ("sender_chat", "title"), ("chat", "title")):
        value = origin
        for attr in path:
            value = getattr(value, attr, None)
        if value:
            if hasattr(value, "first_name"):
                name = " ".join(filter(None, (value.first_name, value.last_name))).strip()
                return f"{name} (@{value.username})" if value.username else name or "пользователя"
            return str(value)
    return "неизвестного"


def _quote(message) -> str:
    quote = getattr(getattr(message, "quote", None), "text", None)
    return " ".join(quote.split())[:200] if quote else ""


def context_lines(message: Message, own_ids: set) -> str:
    """Строки о том, на что ответили и что переслано. own_ids — чьи сообщения
    для модели «твои» (бот — сам бот, секретарь — владелец)."""
    lines = []
    reply = message.reply_to_message
    # В темах форума Telegram ставит «ответом» служебное сообщение создания темы
    # на каждую реплику в ней — это не настоящий ответ.
    if reply and (getattr(reply, "forum_topic_created", None) or (
            getattr(message, "is_topic_message", False) and reply.message_id == message.message_thread_id)):
        reply = None
    if reply:
        if reply.from_user and reply.from_user.id in own_ids:
            who = "твоё сообщение"
        else:
            who = f"сообщение {sender_name(reply)}"
        lines.append(f"[в ответ на {who}: «{_quote(message) or snippet(reply)}»]")
    elif getattr(message, "external_reply", None):
        ext = message.external_reply
        src = origin_name(ext.origin) if getattr(ext, "origin", None) else "другого чата"
        quoted = _quote(message)
        lines.append(f"[в ответ на сообщение от {src}" + (f": «{quoted}»]" if quoted else "]"))
    if getattr(message, "forward_origin", None):
        lines.append(f"[переслано от {origin_name(message.forward_origin)} — это не слова пользователя]")
    return "\n".join(lines)
