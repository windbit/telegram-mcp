"""Read-only pages of replies to the supporter and mentions of them, using the already connected Telegram account."""
import asyncio
from dataclasses import dataclass

from telethon.tl.types import MessageEntityMention, MessageEntityMentionName


class ReplyArrival:
    def __init__(self):
        self.seen = 0
        self.ready = asyncio.Event()

    async def on_message(self, event):
        self.seen = max(self.seen, event.message.id)
        self.ready.set()


PAGE_LIMIT = 100
TEXT_LIMIT = 12000


@dataclass(frozen=True)
class ReplySubscription:
    key: str
    account: str
    chat_id: int
    supporter_id: int
    allowed_sender_ids: tuple[int, ...]
    after_message_id: int
    thread_id: int | None = None
    supporter_username: str | None = None

    def __post_init__(self):
        if (not self.key or not self.account or not str(self.chat_id).startswith("-100")
                or self.supporter_id <= 0 or self.after_message_id < 0
                or not self.allowed_sender_ids or any(sender <= 0 for sender in self.allowed_sender_ids)
                or (self.thread_id is not None and self.thread_id <= 0)):
            raise ValueError("Invalid reply subscription")


async def read_reply_page(client, subscription: ReplySubscription, after: int) -> dict:
    if after < subscription.after_message_id:
        after = subscription.after_message_id
    messages = [message async for message in client.iter_messages(
        subscription.chat_id, min_id=after, reverse=True, limit=PAGE_LIMIT
    )]
    events = []
    cursor = after
    for message in messages:
        cursor = message.id
        if (message.sender_id not in subscription.allowed_sender_ids
                or message.sender_id == subscription.supporter_id or not message.message):
            continue
        reply_header = getattr(message, "reply_to", None)
        topic = getattr(reply_header, "reply_to_top_id", None)
        if subscription.thread_id is not None and topic != subscription.thread_id:
            continue
        original = await _original(client, subscription, message, reply_header)
        mentioned = _mentions_supporter(message, subscription)
        if not mentioned and (original is None or original.sender_id != subscription.supporter_id):
            continue
        events.append({"seq": message.id, "message_id": message.id, "reply": {
            "chatId": subscription.chat_id, "messageId": message.id,
            "senderId": message.sender_id, "threadId": topic,
            "date": message.date.isoformat(), "mentioned": mentioned,
            "text": message.message[:TEXT_LIMIT],
            "replyTo": None if original is None else {
                "chatId": subscription.chat_id, "messageId": original.id,
                "senderId": original.sender_id, "text": (original.message or "")[:TEXT_LIMIT]},
        }})
    return {"subscription": subscription.key, "cursor": cursor, "events": events,
            "more": len(messages) == PAGE_LIMIT}


async def _original(client, subscription: ReplySubscription, message, reply_header):
    # Cross-chat quotes cannot establish ownership in the configured chat.
    if (not reply_header or not reply_header.reply_to_msg_id
            or getattr(reply_header, "reply_to_peer_id", None) is not None):
        return None
    original = await client.get_messages(subscription.chat_id, ids=reply_header.reply_to_msg_id)
    return original if original and original.id < message.id else None


def _mentions_supporter(message, subscription: ReplySubscription) -> bool:
    username = (subscription.supporter_username or "").lower()
    for entity, text in message.get_entities_text():
        if isinstance(entity, MessageEntityMentionName) and entity.user_id == subscription.supporter_id:
            return True
        if username and isinstance(entity, MessageEntityMention) and text.lower() == f"@{username}":
            return True
    return False
