"""Verify stateless MCP, credential boundaries and ephemeral file delivery."""

import asyncio
import inspect
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession

from telegram_mcp.platform import client as platform_client
from telegram_mcp.platform import connection
from telegram_mcp.platform.media import MediaStore, OneTimeFileResponse

pytestmark = pytest.mark.asyncio


@pytest.fixture
def telegram(monkeypatch):
    state = SimpleNamespace(
        connected=False,
        authorized=True,
        rpc_error=None,
        warming=asyncio.Event(),
        warm_release=asyncio.Event(),
        connected_event=asyncio.Event(),
        logged_out=False,
    )

    async def connect(client):
        state.connected = True

    async def disconnect(client):
        state.connected = False

    async def authorized(client):
        state.connected_event.set()
        return state.authorized

    async def dialogs(client):
        state.warming.set()
        await state.warm_release.wait()
        return []

    async def rpc(client, sender, request, **kwargs):
        if state.rpc_error is not None:
            raise state.rpc_error
        if isinstance(request, functions.auth.LogOutRequest):
            state.logged_out = True
            return types.auth.LoggedOut()
        return types.updates.State(pts=0, qts=0, date=None, seq=0, unread_count=0)

    monkeypatch.setattr(TelegramClient, "connect", connect)
    monkeypatch.setattr(TelegramClient, "disconnect", disconnect)
    monkeypatch.setattr(TelegramClient, "is_connected", lambda client: state.connected)
    monkeypatch.setattr(TelegramClient, "is_user_authorized", authorized)
    monkeypatch.setattr(TelegramClient, "get_dialogs", dialogs)
    monkeypatch.setattr(TelegramClient, "_call", rpc)
    client = platform_client.create_client()
    return client, state


@pytest.fixture
def connection_http(monkeypatch, telegram, tmp_path):
    token = "connection-key"
    monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    monkeypatch.setenv("CONSOLE_STATUS_URL", "http://console.test/status")
    monkeypatch.setenv("CONNECTION_ID", "test-connection")
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    client, state = telegram
    service = connection.ConnectionService(
        client, token=token, status_url="http://console.test/status"
    )
    server = FastMCP("test-platform", stateless_http=True)

    @server.tool()
    async def telegram_rpc() -> str:
        await client(functions.updates.GetStateRequest())
        return "ok"

    store = MediaStore(str(tmp_path), 16)
    app = connection.create_app(service, server=server, media_store=store)

    @asynccontextmanager
    async def open_client():
        async with app.router.lifespan_context(app):
            await state.connected_event.wait()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": f"Bearer {token}"},
            ) as http_client:
                yield http_client, service, store

    return open_client


async def test_auth_and_logout_disable_every_route_except_liveness(connection_http, telegram):
    async with connection_http() as (client, service, store):
        for path in ("/healthz", "/readyz"):
            assert (await client.get(path, headers={"Authorization": ""})).status_code == 200
        for path in ("/mcp", "/internal/logout", "/internal/files/unknown"):
            response = await client.post(path, headers={"Authorization": "Bearer wrong"})
            assert response.status_code == 401
            assert response.json() == {"error": "unauthorized"}
        assert (await client.post("/internal/logout")).status_code == 204
        assert telegram[1].logged_out
        assert not telegram[1].connected
        for path in ("/readyz", "/mcp", "/internal/files/unknown", "/internal/logout", "/unknown"):
            response = await client.get(path)
            assert response.status_code == 401
            assert response.json() == {"error": "session_revoked"}
        assert (await client.get("/healthz")).status_code == 200


async def test_background_dialog_warmup_does_not_block_readiness(connection_http, telegram):
    async with connection_http() as (client, service, store):
        await telegram[1].warming.wait()
        assert not telegram[1].warm_release.is_set()
        assert (await client.get("/readyz")).status_code == 200


@pytest.mark.parametrize("state", ["not_ready", "session_revoked"])
async def test_unavailable_connection_rejects_mcp_after_authentication(
    connection_http, telegram, state
):
    async with connection_http() as (client, service, store):
        if state == "not_ready":
            telegram[1].connected = False
        else:
            service.revoked_reason = "session_revoked"
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        response = await client.post(
            "/mcp", headers={"Authorization": "Bearer wrong"}, json=payload
        )
        assert response.status_code == 401
        response = await client.post(
            "/mcp", headers={"Accept": "application/json, text/event-stream"}, json=payload
        )
        assert response.status_code == 503
        assert response.json() == {"error": state}
        assert (await client.get("/healthz")).status_code == 200
        ready = await client.get("/readyz", headers={"Authorization": ""})
        assert ready.status_code == 503
        assert ready.json() == {"error": state}
        media = await stage(store, "available.txt", b"file")
        assert (await client.get(f"/internal/files/{media.path.name}")).content == b"file"
        assert (await client.post("/internal/logout")).status_code == 204


async def test_unsuccessful_telegram_logout_keeps_connection_retryable(connection_http, telegram):
    async with connection_http() as (client, service, store):
        telegram[1].rpc_error = errors.FloodWaitError(None, capture=10)
        response = await client.post("/internal/logout")
        assert response.status_code == 503
        assert response.json() == {"error": "telegram_unreachable"}
        assert not service.logged_out
        telegram[1].rpc_error = None
        assert (await client.post("/internal/logout")).status_code == 204


async def test_warmup_failure_preserves_readiness_without_logging_provider_payload(
    connection_http, monkeypatch, caplog
):
    failed = asyncio.Event()
    caplog.set_level(logging.DEBUG)

    async def broken_dialogs(client):
        failed.set()
        raise RuntimeError("private-background-session")

    monkeypatch.setattr(TelegramClient, "get_dialogs", broken_dialogs)
    async with connection_http() as (client, service, store):
        await failed.wait()
        await asyncio.sleep(0)
        assert (await client.get("/readyz")).status_code == 200
        assert "private-background-session" not in caplog.text


async def test_mcp_is_stateless_across_independent_requests(connection_http):
    async with connection_http() as (client, service, store):
        headers = {"Accept": "application/json, text/event-stream"}
        for request_id in (1, 2):
            response = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            assert response.status_code == 200
            assert "Mcp-Session-Id" not in response.headers
        response = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 200
        assert "telegram_rpc" in response.text
        assert "Mcp-Session-Id" not in response.headers
        assert (await client.get("/files/arbitrary-path")).status_code == 404


async def stage(store, name: str, data: bytes):
    staging = store.directory / ".staging"
    staging.write_bytes(data)
    return await store.retain(staging, name)


async def test_file_stream_is_one_time_and_carries_original_metadata(connection_http):
    async with connection_http() as (client, service, store):
        media = await stage(store, "report.pdf", b"pdf-content")
        response = await client.get(f"/internal/files/{media.path.name}")
        assert response.status_code == 200
        assert response.content == b"pdf-content"
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"] == 'attachment; filename="report.pdf"'
        assert not media.path.exists()
        assert (await client.get(f"/internal/files/{media.path.name}")).status_code == 404


async def test_file_range_request_receives_complete_one_time_content(connection_http):
    async with connection_http() as (client, service, store):
        media = await stage(store, "sample.txt", b"123456")
        response = await client.get(
            f"/internal/files/{media.path.name}", headers={"Range": "bytes=0-1"}
        )
        assert response.status_code == 200
        assert response.content == b"123456"
        assert not media.path.exists()


async def test_failed_stream_remains_available_and_concurrent_claim_is_rejected(tmp_path):
    store = MediaStore(str(tmp_path), 16)
    media = await stage(store, "sample.txt", b"123456")
    await store.claim(media.path.name)
    response = OneTimeFileResponse(store, media)
    scope = {"type": "http", "method": "GET", "headers": []}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def broken_send(message):
        if message["type"] == "http.response.body":
            raise OSError("connection closed")

    from telegram_mcp.platform.http import RequestError

    with pytest.raises(RequestError):
        await store.claim(media.path.name)
    with pytest.raises(OSError):
        await response(scope, receive, broken_send)
    assert media.path.exists()
    assert (await store.claim(media.path.name)).size == 6


async def test_media_budget_evicts_oldest_files(connection_http):
    async with connection_http() as (client, service, store):
        oldest = await stage(store, "oldest.txt", b"12345678")
        newer = await stage(store, "newer.txt", b"12345678")
        latest = await stage(store, "latest.txt", b"abc")
        assert not oldest.path.exists()
        assert newer.path.exists()
        assert latest.path.exists()
        assert sum(path.stat().st_size for path in store.directory.iterdir()) <= store.max_bytes
        assert (await client.get(f"/internal/files/{oldest.path.name}")).status_code == 404


@pytest.mark.parametrize(
    "error_type",
    [errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.UserDeactivatedError],
)
async def test_revocation_reports_once_with_retry_and_fails_readiness(
    connection_http, telegram, monkeypatch, error_type, caplog
):
    caplog.set_level(logging.DEBUG)
    real_post = httpx.AsyncClient.post
    requests = []
    delivered = asyncio.Event()

    async def intercepted_post(client, url, **kwargs):
        if url != "http://console.test/status":
            return await real_post(client, url, **kwargs)
        requests.append(kwargs)
        if len(requests) == 1:
            raise httpx.ConnectError("network unavailable")
        delivered.set()
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", intercepted_post)
    async with connection_http() as (client, service, store):
        telegram[1].rpc_error = error_type(None)
        with pytest.raises(error_type):
            await telegram[0](functions.updates.GetStateRequest())
        with pytest.raises(error_type):
            await telegram[0](functions.updates.GetStateRequest())
        await asyncio.wait_for(delivered.wait(), 3)
        assert len(requests) == 2
        assert requests[-1]["headers"] == {"Authorization": "Bearer connection-key"}
        assert requests[-1]["json"]["status"] == "needs_relogin"
        assert requests[-1]["json"]["reason"] in {"session_revoked", "user_deactivated"}
        assert (await client.get("/readyz")).status_code == 503
        assert (await client.get("/healthz")).status_code == 200
        assert "connection-key" not in caplog.text


def document_message():
    return types.Message(
        id=7,
        peer_id=types.PeerUser(123),
        date=datetime.now(timezone.utc),
        message="",
        media=types.MessageMediaDocument(
            document=types.Document(
                id=11,
                access_hash=12,
                file_reference=b"",
                date=datetime.now(timezone.utc),
                mime_type="application/pdf",
                size=3,
                dc_id=2,
                attributes=[types.DocumentAttributeFilename("document.pdf")],
            )
        ),
    )


async def test_platform_download_returns_marker_without_root_negotiation(
    tmp_path, monkeypatch, telegram
):
    from telegram_mcp import runtime
    from telegram_mcp.tools import media

    message = document_message()

    async def get_entity(client, chat):
        return types.User(id=123)

    async def get_messages(client, entity, ids):
        return message

    async def download(client, message, file, progress_callback):
        file.write(b"pdf")
        await progress_callback(3, 3)
        return file

    telegram[1].connected = True
    monkeypatch.setattr(TelegramClient, "get_entity", get_entity)
    monkeypatch.setattr(TelegramClient, "get_messages", get_messages)
    monkeypatch.setattr(TelegramClient, "download_media", download)
    monkeypatch.setattr(runtime, "clients", {"default": telegram[0]})
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    result = await inspect.unwrap(media.download_media)("@test", 7, file_path="/outside/ignored")
    assert "agentek-file://" in result
    assert "Name: document.pdf" in result
    assert "Size: 3 bytes" in result
    assert str(tmp_path) not in result
    assert "/outside/ignored" not in result
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert files[0].read_bytes() == b"pdf"
    assert result.split("agentek-file://")[1].splitlines()[0] == files[0].name


@pytest.mark.parametrize("payload", [b"pdf", b"x" * 17])
async def test_streaming_download_enforces_budget_and_removes_oversized_staging(
    tmp_path, monkeypatch, payload
):
    from telegram_mcp.platform.media import download_media

    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    monkeypatch.setenv("MEDIA_MAX_BYTES", "16")
    nested = tmp_path / "nested"
    nested.mkdir()
    older = nested / "older.pdf"
    older.write_bytes(b"x" * 12)
    newer = tmp_path / "newer.pdf"
    newer.write_bytes(b"pdf")

    class DownloadClient:
        async def download_media(self, message, file, progress_callback):
            file.write(payload)
            file.flush()
            await progress_callback(len(payload), None)
            assert not older.exists()
            assert sum(path.stat().st_size for path in tmp_path.rglob("*") if path.is_file()) <= 16
            return file

    response = await download_media(DownloadClient(), document_message(), 20)
    if len(payload) > 16:
        assert "exceeds" in response
        assert older.exists()
        assert not list(tmp_path.glob(".download-*"))
    else:
        assert "agentek-file://" in response
        assert not older.exists()
    assert newer.exists()


async def test_single_account_discovery_ignores_other_sessions(monkeypatch, telegram):
    from telegram_mcp import runtime

    monkeypatch.setenv("TELEGRAM_PLATFORM_MODE", "connection")
    monkeypatch.setenv("TELEGRAM_SESSION_STRING", "")
    monkeypatch.setenv("TELEGRAM_SESSION_STRING_OTHER", "not-a-real-session")
    monkeypatch.setenv("TELEGRAM_SESSION_STRINGS", "also-not-real")
    discovered = runtime._discover_accounts()
    assert list(discovered) == ["default"]
    assert isinstance(discovered["default"].session, StringSession)


async def test_platform_telethon_logger_never_propagates_provider_credentials(telegram, caplog):
    caplog.set_level(logging.DEBUG)
    telegram[0]._log["telethon.client.auth"].error("private-password-code-session")
    assert "private-password-code-session" not in caplog.text
