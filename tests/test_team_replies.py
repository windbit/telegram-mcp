from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from telegram_mcp.team_replies import ReplyArrival, ReplySubscription, read_reply_page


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
    subscription = ReplySubscription('support:-100123:0:77', 'support', -100123, 77, (88,), 100)
    original = SimpleNamespace(id=99, sender_id=77, message='Support report')
    reply = SimpleNamespace(reply_to_msg_id=99, reply_to_top_id=None, reply_to_peer_id=None)
    sent = datetime(2026, 12, 11, 8, 9, tzinfo=timezone.utc)
    messages = [SimpleNamespace(id=101, sender_id=88, reply_to=reply, message='Approved draft', date=sent),
                SimpleNamespace(id=102, sender_id=999, reply_to=reply, message='Untrusted', date=sent)]
    class Client:
        async def iter_messages(self, chat, **options):
            assert chat == -100123
            assert options['min_id'] == 100
            for message in messages:
                yield message
        async def get_messages(self, chat, ids):
            assert ids == 99
            return original
    page = await read_reply_page(Client(), subscription, 0)
    assert page['cursor'] == 102
    assert [event['message_id'] for event in page['events']] == [101]
    assert page['events'][0]['reply']['replyTo']['text'] == 'Support report'
    assert page['events'][0]['reply']['date'] == '2026-12-11T08:09:00+00:00'
