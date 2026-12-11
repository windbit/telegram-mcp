"""Exercise the login HTTP contract without connecting to Telegram."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from telethon import errors, types
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

from telegram_mcp.platform import login

pytestmark = pytest.mark.asyncio


class FakeQR:
    def __init__(self):
        self.url = "tg://login?token=test-token"
        self.expires = datetime.now(timezone.utc) + timedelta(seconds=30)
        self.scanned = asyncio.Event()
        self.finish = asyncio.Event()
        self.waiting = asyncio.Event()
        self.password_required = True
        self.refreshes = 0
        self.expire_once = False
        self.refreshed = asyncio.Event()
        self.failure = None

    async def wait(self):
        if self.failure is not None:
            raise self.failure
        if self.expire_once:
            self.expire_once = False
            raise asyncio.TimeoutError
        self.waiting.set()
        await self.scanned.wait()
        await self.finish.wait()
        if self.password_required:
            raise errors.SessionPasswordNeededError(None)
        return types.User(id=42, first_name="Test")

    async def recreate(self):
        self.refreshes += 1
        self.url = f"tg://login?token=refreshed-{self.refreshes}"
        self.refreshed.set()


class FakeClient:
    def __init__(self):
        self.session = StringSession()
        self.session.set_dc(2, "149.154.167.51", 443)
        self.session.auth_key = AuthKey(b"x" * 256)
        self.qr = FakeQR()
        self.handlers = []
        self.disconnected = False
        self.closed = asyncio.Event()
        self.authorized = True
        self.connect_error = None
        self.phone_error = None
        self.code_error = None
        self.password_error = None
        self.password_requested = asyncio.Event()

    async def connect(self):
        if self.connect_error is not None:
            raise self.connect_error

    async def disconnect(self):
        self.disconnected = True
        self.closed.set()

    async def qr_login(self):
        return self.qr

    def add_event_handler(self, handler, event):
        self.handlers.append(handler)

    def remove_event_handler(self, handler):
        self.handlers.remove(handler)

    async def scan(self):
        await self.qr.waiting.wait()
        for handler in self.handlers:
            await handler(types.UpdateLoginToken())
        self.qr.scanned.set()

    async def __call__(self, request):
        self.password_requested.set()
        return types.account.Password(
            new_algo=types.PasswordKdfAlgoUnknown(),
            new_secure_algo=types.SecurePasswordKdfAlgoUnknown(),
            secure_random=b"",
            hint="A hint",
        )

    async def send_code_request(self, phone):
        if self.phone_error is not None:
            raise self.phone_error
        return SimpleNamespace(phone_code_hash="hash")

    async def sign_in(self, **kwargs):
        if "password" in kwargs:
            if self.password_error is not None:
                raise self.password_error
        elif self.code_error is not None:
            raise self.code_error

    async def get_me(self):
        return types.User(id=9007199254740993, username="test", first_name="Test")

    async def is_user_authorized(self):
        return self.authorized


@pytest.fixture
def telegram():
    return FakeClient()


@pytest.fixture
def login_http(monkeypatch, telegram):
    monkeypatch.setenv("LOGIN_SERVICE_KEY", "login-key")
    service = login.LoginService(lambda session="": telegram)
    app = login.create_app(service)

    @asynccontextmanager
    async def open_client():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer login-key"},
            ) as client:
                yield client

    return open_client


async def begin(client):
    response = await client.post("/login", json={})
    assert response.status_code == 200
    return response.json()


async def test_qr_scan_password_and_one_time_session(login_http, telegram, caplog):
    caplog.set_level(logging.DEBUG)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        assert initial["step"] == "qr"
        assert initial["qrUrl"].startswith("tg://login?token=")
        datetime.fromisoformat(initial["qrExpiresAt"])

        await telegram.scan()
        assert (await client.get(path)).json() == {"step": "scanned"}
        telegram.qr.finish.set()
        await telegram.password_requested.wait()
        assert (await client.get(path)).json() == {"step": "password", "hint": "A hint"}

        telegram.password_error = errors.PasswordHashInvalidError(None)
        response = await client.post(path + "/password", json={"password": "wrong-secret"})
        assert response.json()["error"] == "invalid_password"
        telegram.password_error = None
        response = await client.post(path + "/password", json={"password": "right-secret"})
        result = response.json()
        assert result["step"] == "done"
        assert result["session"] == StringSession.save(telegram.session)
        assert result["account"] == {
            "id": "9007199254740993",
            "username": "test",
            "firstName": "Test",
        }
        assert telegram.disconnected
        assert (await client.get(path)).status_code == 404
        assert (await client.get(path)).status_code == 404
        for secret in ("wrong-secret", "right-secret", result["session"]):
            assert secret not in caplog.text


async def test_qr_completion_delivers_session_to_only_one_concurrent_poll(login_http, telegram):
    telegram.qr.password_required = False
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        await telegram.scan()
        telegram.qr.finish.set()
        await asyncio.sleep(0)
        responses = await asyncio.gather(client.get(path), client.get(path))
        assert sorted(response.status_code for response in responses) == [200, 404]
        assert [
            response.json()["step"] for response in responses if response.status_code == 200
        ] == ["done"]
        assert telegram.disconnected


async def test_expired_qr_is_refreshed_without_another_request(login_http, telegram):
    telegram.qr.expire_once = True
    async with login_http() as client:
        initial = await begin(client)
        await telegram.qr.refreshed.wait()
        response = await client.get(f"/login/{initial['attemptId']}")
        assert response.json()["step"] == "qr"
        assert response.json()["qrUrl"] == "tg://login?token=refreshed-1"


@pytest.mark.parametrize("action", ["expiry", "cancel"])
async def test_abandoned_attempt_disconnects_and_forgets_session(
    login_http, telegram, monkeypatch, action
):
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        if action == "expiry":
            current = login.time.monotonic()
            monkeypatch.setattr(login.time, "monotonic", lambda: current + 601)
            reason = "expired"
        else:
            assert (await client.delete(path)).status_code == 204
            reason = "cancelled"
        assert (await client.get(path)).json() == {"step": "failed", "reason": reason}
        assert telegram.disconnected
        assert not telegram.handlers


@pytest.mark.parametrize("termination", ["cancelled", "expired"])
@pytest.mark.parametrize("phase", ["sign_in", "get_me"])
async def test_termination_interrupts_completion_before_it_can_deliver_session(
    login_http, telegram, monkeypatch, termination, phase
):
    clock = {"now": login.time.monotonic()}
    monkeypatch.setattr(login, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    entered = asyncio.Event()
    release = asyncio.Event()
    interrupted = asyncio.Event()

    original = getattr(telegram, phase)

    async def blocked_rpc(**kwargs):
        entered.set()
        try:
            await release.wait()
            return await original(**kwargs)
        except asyncio.CancelledError:
            interrupted.set()
            raise

    monkeypatch.setattr(telegram, phase, blocked_rpc)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        await client.post(path + "/phone", json={"phone": "+15551234567"})
        clock["now"] += 599
        submission = asyncio.create_task(
            client.post(path + "/code", json={"code": "private-code"})
        )
        await entered.wait()
        if termination == "expired":
            clock["now"] += 2
            terminal_request = asyncio.create_task(client.get(path))
        else:
            terminal_request = asyncio.create_task(client.delete(path))
        try:
            response = await asyncio.wait_for(asyncio.shield(terminal_request), 0.5)
            assert response.status_code == (204 if termination == "cancelled" else 200)
            assert interrupted.is_set()
            assert telegram.disconnected
            submitted = await asyncio.wait_for(asyncio.shield(submission), 0.5)
            assert submitted.json() == {"step": "failed", "reason": termination}
            assert (await client.get(path)).json() == {"step": "failed", "reason": termination}
        finally:
            release.set()
            await asyncio.gather(submission, terminal_request, return_exceptions=True)


async def test_cancelled_sign_in_cannot_deliver_a_late_provider_result(
    login_http, telegram, monkeypatch
):
    entered = asyncio.Event()
    release = asyncio.Event()
    interrupted = asyncio.Event()
    finished = asyncio.Event()

    async def cancellation_resistant_sign_in(**kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            interrupted.set()
            await release.wait()
        finally:
            finished.set()

    monkeypatch.setattr(telegram, "sign_in", cancellation_resistant_sign_in)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        await client.post(path + "/phone", json={"phone": "+15551234567"})
        submission = asyncio.create_task(
            client.post(path + "/code", json={"code": "private-code"})
        )
        await entered.wait()
        try:
            response = await asyncio.wait_for(client.delete(path), 0.5)
            assert response.status_code == 204
            assert interrupted.is_set()
            assert telegram.disconnected
            response = await asyncio.wait_for(asyncio.shield(submission), 0.5)
            assert response.json() == {"step": "failed", "reason": "cancelled"}
        finally:
            release.set()
            await asyncio.gather(submission, return_exceptions=True)
            await finished.wait()


async def test_remaining_ttl_bounds_a_cancellation_resistant_rpc(
    login_http, telegram, monkeypatch
):
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def stalled_sign_in(**kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            finished.set()

    monkeypatch.setattr(telegram, "sign_in", stalled_sign_in)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        await client.post(path + "/phone", json={"phone": "+15551234567"})
        monkeypatch.setattr(login, "ATTEMPT_TTL_SECONDS", 0.2)
        submission = asyncio.create_task(
            client.post(path + "/code", json={"code": "private-code"})
        )
        try:
            await asyncio.wait_for(entered.wait(), 1)
            response = await asyncio.wait_for(asyncio.shield(submission), 1)
            assert response.json() == {"step": "failed", "reason": "expired"}
            assert not release.is_set()
            assert telegram.disconnected
        finally:
            release.set()
            await asyncio.gather(submission, return_exceptions=True)
            await finished.wait()


async def test_sign_in_returning_after_ttl_never_delivers_session(
    login_http, telegram, monkeypatch
):
    clock = {"now": login.time.monotonic()}
    monkeypatch.setattr(login, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_sign_in(**kwargs):
        entered.set()
        await release.wait()

    monkeypatch.setattr(telegram, "sign_in", delayed_sign_in)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        await client.post(path + "/phone", json={"phone": "+15551234567"})
        clock["now"] += 599
        submission = asyncio.create_task(
            client.post(path + "/code", json={"code": "private-code"})
        )
        await entered.wait()
        clock["now"] += 2
        release.set()
        response = await submission
        assert response.json() == {"step": "failed", "reason": "expired"}
        assert telegram.disconnected


@pytest.mark.parametrize(
    "failure", [ConnectionError("private DC payload"), asyncio.TimeoutError()]
)
async def test_unreachable_dc_produces_safe_failed_state(login_http, telegram, failure, caplog):
    telegram.connect_error = failure
    async with login_http() as client:
        initial = await begin(client)
        assert initial["step"] == "failed"
        assert initial["reason"] == "telegram_unreachable"
        assert telegram.disconnected
        assert "private DC payload" not in caplog.text


async def test_unexpected_background_provider_failure_does_not_log_credentials(
    login_http, telegram, caplog
):
    caplog.set_level(logging.DEBUG)
    telegram.qr.failure = RuntimeError("private-provider-session")
    async with login_http() as client:
        initial = await begin(client)
        await telegram.closed.wait()
        response = await client.get(f"/login/{initial['attemptId']}")
        assert response.json() == {"step": "failed", "reason": "telegram_unreachable"}
        assert "private-provider-session" not in caplog.text


async def test_login_connection_deadline_releases_stalled_client(
    login_http, telegram, monkeypatch
):
    async def stalled_connect():
        await asyncio.Event().wait()

    monkeypatch.setattr(telegram, "connect", stalled_connect)
    monkeypatch.setattr(login, "CONNECT_TIMEOUT_SECONDS", 0.01)
    async with login_http() as client:
        response = await asyncio.wait_for(client.post("/login", json={}), 1)
        assert response.json()["reason"] == "telegram_unreachable"
        assert telegram.disconnected


@pytest.mark.parametrize(
    ("exception", "step", "error"),
    [
        (errors.PhoneNumberInvalidError(None), "phone", "invalid_phone"),
        (errors.FloodWaitError(None, capture=60), "phone", "flood"),
        (errors.PhoneCodeInvalidError(None), "code", "invalid_code"),
        (errors.PhoneCodeExpiredError(None), "code", "code_expired"),
    ],
)
async def test_phone_and_code_errors_keep_retryable_step(
    login_http, telegram, exception, step, error
):
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        if step == "phone":
            telegram.phone_error = exception
        else:
            telegram.code_error = exception
        response = await client.post(path + "/phone", json={"phone": "+15551234567"})
        if step == "code":
            assert response.json() == {"step": "code"}
            response = await client.post(path + "/code", json={"code": "private-code"})
        assert response.json() == {"step": step, "error": error}
        assert not telegram.handlers


@pytest.mark.parametrize("two_factor", [False, True])
async def test_phone_code_completes_or_requests_password(login_http, telegram, two_factor, caplog):
    if two_factor:
        telegram.code_error = errors.SessionPasswordNeededError(None)
    async with login_http() as client:
        initial = await begin(client)
        path = f"/login/{initial['attemptId']}"
        assert (await client.post(path + "/phone", json={"phone": "+15551234567"})).json() == {
            "step": "code"
        }
        response = await client.post(path + "/code", json={"code": "private-login-code"})
        assert response.json()["step"] == ("password" if two_factor else "done")
        assert "private-login-code" not in caplog.text


@pytest.mark.parametrize("authorized", [True, False])
async def test_session_check_disconnects_immediately(login_http, telegram, authorized, caplog):
    telegram.authorized = authorized
    async with login_http() as client:
        response = await client.post("/check", json={"session": "private-session-string"})
        assert response.status_code == (200 if authorized else 401)
        if authorized:
            assert response.json()["account"]["id"] == "9007199254740993"
        else:
            assert response.json() == {"error": "session_revoked"}
        assert telegram.disconnected
        assert "private-session-string" not in caplog.text


@pytest.mark.parametrize("session", ["invalid-session", "1AAAA", "1!!!!"])
async def test_malformed_string_session_is_a_safe_revoked_response(monkeypatch, session, caplog):
    monkeypatch.setenv("LOGIN_SERVICE_KEY", "login-key")
    app = login.create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/check", headers={"Authorization": "Bearer login-key"}, json={"session": session}
        )
    assert response.status_code == 401
    assert response.json() == {"error": "session_revoked"}
    assert session not in caplog.text


async def test_authentication_and_malformed_requests_are_safe(login_http):
    async with login_http() as client:
        assert (await client.get("/healthz", headers={"Authorization": ""})).status_code == 200
        assert (await client.get("/readyz", headers={"Authorization": ""})).status_code == 200
        for token in ("", "Bearer wrong", "Bearer ünicode", "Basic login-key"):
            # HTTPX restricts header strings to ASCII; bytes exercise the HTTP boundary.
            response = await client.post(
                "/login", headers={b"Authorization": token.encode()}, json={}
            )
            assert response.status_code == 401
            assert response.json() == {"error": "unauthorized"}
        response = await client.post("/login", content="not-json")
        assert response.status_code == 400
        assert response.json() == {"error": "invalid_request"}
