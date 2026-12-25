import pytest
from starlette.testclient import TestClient
from telethon.tl.types import InputPeerChannel, SendMessageTypingAction

from telegram_mcp import runner_http

AUTH = {"Authorization": "Bearer secret"}


class FakeTelegram:
    def __init__(self):
        self.requests = []

    async def get_input_entity(self, chat_id):
        if chat_id != -100123:
            raise ValueError("unknown chat")
        return InputPeerChannel(123, 0)

    async def __call__(self, request):
        self.requests.append(request)


@pytest.fixture
def telegram(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setenv("MCP_AUTH_TOKEN", "secret")
    monkeypatch.setattr(runner_http._runtime, "clients", {"default": fake})
    return fake


@pytest.fixture
def http(telegram):
    return TestClient(runner_http._build_app())


def test_typing_is_shown_in_the_requested_chat(http, telegram):
    assert http.post("/typing", json={"chat_id": -100123}, headers=AUTH).status_code == 200
    assert isinstance(telegram.requests[0].action, SendMessageTypingAction)


@pytest.mark.parametrize(
    ("body", "headers", "status"),
    [
        ({"chat_id": -100123}, {}, 401),
        ({}, AUTH, 400),
        ({"chat_id": 5}, AUTH, 404),
    ],
)
def test_typing_is_refused(http, telegram, body, headers, status):
    assert http.post("/typing", json=body, headers=headers).status_code == status
    assert telegram.requests == []
