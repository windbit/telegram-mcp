from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from telethon.tl.types import MessageEntityMention, MessageEntityMentionName
from starlette.testclient import TestClient

from telegram_mcp import runner_http
from telegram_mcp.team_replies import (
    ReplyArrival,
    ReplySubscription,
    configure_reply_reader,
    read_reply_page,
)

SENT = datetime(2026, 12, 11, 8, 9, tzinfo=timezone.utc)


def _message(message_id, sender_id, text, reply=None, entities=()):
    return SimpleNamespace(
        id=message_id,
        sender_id=sender_id,
        reply_to=reply,
        message=text,
        date=SENT,
        get_entities_text=lambda: list(entities),
    )


@pytest.mark.asyncio
async def test_registered_callback_can_be_awaited_like_telethon_dispatch():
    arrival = ReplyArrival()
    await arrival.on_message(SimpleNamespace(message=SimpleNamespace(id=105)))
    assert arrival.ready.is_set()
    assert arrival.seen == 105
    await arrival.on_message(SimpleNamespace(message=SimpleNamespace(id=104)))
    assert arrival.seen == 105


@pytest.mark.asyncio
async def test_reply_page_skips_noise_and_preserves_original():
    subscription = ReplySubscription("support:-100123:0:77", "support", -100123, 77, (88,), 100)
    original = SimpleNamespace(id=99, sender_id=77, message="Support report")
    reply = SimpleNamespace(reply_to_msg_id=99, reply_to_top_id=None, reply_to_peer_id=None)
    messages = [_message(101, 88, "Approved draft", reply), _message(102, 999, "Untrusted", reply)]

    class Client:
        async def iter_messages(self, chat, **options):
            assert chat == -100123
            assert options["min_id"] == 100
            for message in messages:
                yield message

        async def get_messages(self, chat, ids):
            assert ids == 99
            return original

    page = await read_reply_page(Client(), subscription, 0)
    assert page["cursor"] == 102
    assert [event["message_id"] for event in page["events"]] == [101]
    assert page["events"][0]["reply"]["replyTo"]["text"] == "Support report"
    assert page["events"][0]["reply"]["date"] == "2026-12-11T08:09:00+00:00"


@pytest.mark.asyncio
async def test_page_includes_mentions_of_the_supporter_only():
    subscription = ReplySubscription(
        "support:-100123:0:77",
        "support",
        -100123,
        77,
        (88,),
        100,
        supporter_username="Support_Bot",
    )
    to_colleague = SimpleNamespace(reply_to_msg_id=99, reply_to_top_id=None, reply_to_peer_id=None)
    by_name = MessageEntityMention(0, 12)
    messages = [
        _message(
            101, 88, "@support_bot is it connected?", to_colleague, [(by_name, "@support_bot")]
        ),
        _message(
            102,
            88,
            "Support, look",
            None,
            [(MessageEntityMentionName(0, 7, user_id=77), "Support")],
        ),
        _message(103, 88, "@someone_else look", None, [(by_name, "@someone_else")]),
        _message(104, 88, "support_bot without a mention"),
        _message(105, 999, "@support_bot from a stranger", None, [(by_name, "@support_bot")]),
    ]

    class Client:
        async def iter_messages(self, chat, **options):
            for message in messages:
                yield message

        async def get_messages(self, chat, ids):
            return SimpleNamespace(id=99, sender_id=88, message="Colleague question")

    page = await read_reply_page(Client(), subscription, 0)

    assert [event["message_id"] for event in page["events"]] == [101, 102]
    assert page["events"][0]["reply"]["replyTo"]["text"] == "Colleague question"
    assert page["events"][0]["reply"]["mentioned"] is True
    assert page["events"][1]["reply"]["replyTo"] is None


SUBSCRIPTIONS = """[{"key": "support:-100123:0:77", "account": "default", "chat_id": -100123,
"supporter_id": 77, "supporter_username": "Support_Bot", "allowed_sender_ids": [88], "after_message_id": 100}]"""


class ConnectedClient:
    def add_event_handler(self, callback, event):
        self.callback = callback

    async def iter_messages(self, chat, **options):
        yield _message(
            101, 88, "@support_bot help", None, [(MessageEntityMention(0, 12), "@support_bot")]
        )


def test_configured_subscription_is_served_behind_the_token(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "secret")
    monkeypatch.setenv("TELEGRAM_REPLY_SUBSCRIPTIONS", SUBSCRIPTIONS)
    replies = configure_reply_reader({"default": ConnectedClient()}, lambda chat_id: True)
    http = TestClient(runner_http._build_app(replies=replies))
    auth = {"Authorization": "Bearer secret"}
    query = {"key": "support:-100123:0:77", "after": "0"}

    page = http.get("/team-replies", params=query, headers=auth).json()

    assert (page["cursor"], [event["message_id"] for event in page["events"]]) == (101, [101])
    assert http.get("/team-replies", params=query).status_code == 401
    assert http.get("/team-replies", params={"key": "other"}, headers=auth).status_code == 404


def test_chat_outside_the_allowlist_is_refused(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "secret")
    monkeypatch.setenv("TELEGRAM_REPLY_SUBSCRIPTIONS", SUBSCRIPTIONS)
    with pytest.raises(ValueError, match="allowlist"):
        configure_reply_reader({"default": ConnectedClient()}, lambda chat_id: False)
