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


# Служебные сообщения Telegram: вход/выход участника, закреп, смена названия/фото и т.п.
# Их никто не писал боту, и отвечать на них «не понимаю» — шум в группе.
SERVICE_FIELDS = (
    "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo", "delete_chat_photo",
    "group_chat_created", "supergroup_chat_created", "channel_chat_created",
    "message_auto_delete_timer_changed", "migrate_to_chat_id", "migrate_from_chat_id", "pinned_message",
    "users_shared", "chat_shared", "write_access_allowed", "proximity_alert_triggered",
    "forum_topic_created", "forum_topic_edited", "forum_topic_closed", "forum_topic_reopened",
    "general_forum_topic_hidden", "general_forum_topic_unhidden",
    "video_chat_scheduled", "video_chat_started", "video_chat_ended", "video_chat_participants_invited",
    "giveaway_created", "giveaway_completed", "boost_added", "chat_background_set",
    "successful_payment", "refunded_payment", "connected_website",
    # Новые служебные типы Bot API (aiogram 3.3x): подарки, итоги розыгрышей, цены платных сообщений,
    # отметки в чек-листах и т. п. Их тоже никто боту не пишет — без них в личке летело бы «не понимаю».
    # getattr с None безопасен и на старых версиях aiogram, где этих полей ещё нет.
    "gift", "unique_gift", "gift_upgrade_sent", "giveaway_winners",
    "paid_message_price_changed", "paid_messages_waived", "direct_message_price_changed",
    "checklist_tasks_done", "checklist_tasks_added",
    "chat_owner_changed", "chat_owner_left", "user_shared",
    "suggested_post_approved", "suggested_post_approval_failed", "suggested_post_declined",
    "suggested_post_paid", "suggested_post_refunded",
    "poll_option_added", "poll_option_deleted", "managed_bot_created",
    "community_chat_added", "community_chat_joined", "community_chat_removed",
)


def is_service(message) -> bool:
    """Служебное ли это сообщение (а не написанное человеком)."""
    return any(getattr(message, f, None) for f in SERVICE_FIELDS)


def addressed_to_bot(message, bot_id: int, bot_username: str | None) -> bool:
    """Обратились ли к боту: в личке — всегда; в группе — ответом на его сообщение
    или упоминанием @ника в тексте/подписи. Нужно, чтобы в группе не отвечать
    на то, что писали не ему."""
    chat = getattr(message, "chat", None)
    if getattr(chat, "type", None) == "private":
        return True
    reply = getattr(message, "reply_to_message", None)
    author = getattr(reply, "from_user", None) if reply else None
    if author is not None and getattr(author, "id", None) == bot_id:
        return True
    if bot_username:
        text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
        if f"@{bot_username}".lower() in text.lower():
            return True
    return False
