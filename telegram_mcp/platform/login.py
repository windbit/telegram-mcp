"""In-memory QR, phone and two-factor login attempts."""

import asyncio
import os
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import timezone
from uuid import uuid4

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from telethon import errors, events, functions, types
from telethon.sessions import StringSession

from .client import (
    CONNECT_TIMEOUT_SECONDS,
    REVOKED_ERRORS,
    account_details,
    create_client,
    disconnect,
)
from .http import (
    PlatformMiddleware,
    RequestError,
    http_error,
    internal_error,
    json_object,
    request_error,
    required_text,
)

ATTEMPT_TTL_SECONDS = 600
SWEEP_INTERVAL_SECONDS = 1
NETWORK_ERRORS = (OSError, asyncio.TimeoutError, errors.RPCError)


@dataclass
class Attempt:
    client: object
    id: str = field(default_factory=lambda: uuid4().hex)
    created: float = field(default_factory=time.monotonic)
    result: dict = field(default_factory=lambda: {"step": "qr"})
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    qr_task: asyncio.Task | None = None
    phone: str | None = None
    phone_code_hash: str | None = None


class LoginService:
    def __init__(self, client_factory=create_client):
        self.client_factory = client_factory
        self.attempts: dict[str, Attempt] = {}
        self.failures: dict[str, tuple[float, str]] = {}

    async def begin(self) -> dict:
        attempt = Attempt(self.client_factory())
        self.attempts[attempt.id] = attempt
        try:
            qr = await asyncio.wait_for(self.start_qr(attempt), CONNECT_TIMEOUT_SECONDS)
            self.update_qr(attempt, qr)
            attempt.qr_task = asyncio.create_task(self.watch_qr(attempt, qr))
        except NETWORK_ERRORS:
            await self.fail(attempt, "telegram_unreachable")
        return {"attemptId": attempt.id, **attempt.result}

    async def start_qr(self, attempt: Attempt):
        await attempt.client.connect()
        return await attempt.client.qr_login()

    async def watch_qr(self, attempt: Attempt, qr) -> None:
        async def scanned(update):
            if attempt.result["step"] == "qr":
                attempt.result = {"step": "scanned"}

        attempt.client.add_event_handler(scanned, events.Raw(types.UpdateLoginToken))
        try:
            while True:
                try:
                    await qr.wait()
                    async with attempt.lock:
                        await self.complete(attempt)
                    return
                except asyncio.TimeoutError:
                    await asyncio.wait_for(qr.recreate(), CONNECT_TIMEOUT_SECONDS)
                    self.update_qr(attempt, qr)
                except errors.SessionPasswordNeededError:
                    async with attempt.lock:
                        await self.require_password(attempt)
                    return
        except Exception:
            # Background provider failures must not reach asyncio's traceback logger.
            async with attempt.lock:
                await self.fail(attempt, "telegram_unreachable")
        finally:
            attempt.client.remove_event_handler(scanned)

    def update_qr(self, attempt: Attempt, qr) -> None:
        expires = qr.expires
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        attempt.result = {
            "step": "qr",
            "qrUrl": qr.url,
            "qrExpiresAt": expires.isoformat(),
        }

    async def require_password(self, attempt: Attempt) -> None:
        attempt.result = {"step": "scanned"}
        password = await asyncio.wait_for(
            attempt.client(functions.account.GetPasswordRequest()), CONNECT_TIMEOUT_SECONDS
        )
        attempt.result = {"step": "password"}
        if password.hint:
            attempt.result["hint"] = password.hint

    async def complete(self, attempt: Attempt) -> None:
        user = await asyncio.wait_for(attempt.client.get_me(), CONNECT_TIMEOUT_SECONDS)
        session = StringSession.save(attempt.client.session)
        await disconnect(attempt.client)
        attempt.phone = attempt.phone_code_hash = None
        attempt.result = {"step": "done", "account": account_details(user), "session": session}

    async def fail(self, attempt: Attempt, reason: str) -> None:
        await disconnect(attempt.client)
        attempt.phone = attempt.phone_code_hash = None
        attempt.result = {"step": "failed", "reason": reason}

    async def stop_qr(self, attempt: Attempt) -> None:
        task = attempt.qr_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        attempt.qr_task = None

    async def expire(self) -> None:
        now = time.monotonic()
        for attempt in list(self.attempts.values()):
            if now - attempt.created < ATTEMPT_TTL_SECONDS:
                continue
            async with attempt.lock:
                if self.attempts.pop(attempt.id, None) is None:
                    continue
                await self.stop_qr(attempt)
                await disconnect(attempt.client)
                attempt.result = {}
                self.failures[attempt.id] = (now, "expired")
        self.failures = {
            key: value
            for key, value in self.failures.items()
            if now - value[0] < ATTEMPT_TTL_SECONDS
        }

    async def sweep(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            await self.expire()

    async def close(self) -> None:
        for attempt in list(self.attempts.values()):
            await self.stop_qr(attempt)
            await disconnect(attempt.client)
        self.attempts.clear()
        self.failures.clear()

    async def handle_attempt(self, request) -> Response:
        await self.expire()
        attempt_id = request.path_params["attempt_id"]
        attempt = self.attempts.get(attempt_id)
        if request.method == "DELETE":
            if attempt is not None:
                async with attempt.lock:
                    await self.stop_qr(attempt)
                    await disconnect(attempt.client)
                    self.attempts.pop(attempt_id, None)
                    attempt.result = {}
                    self.failures[attempt_id] = (time.monotonic(), "cancelled")
            return Response(status_code=204)
        if attempt is None:
            failure = self.failures.get(attempt_id)
            if failure is not None:
                return JSONResponse({"step": "failed", "reason": failure[1]})
            raise RequestError("not_found", 404)
        async with attempt.lock:
            if self.attempts.get(attempt_id) is not attempt:
                raise RequestError("not_found", 404)
            if request.method == "POST":
                await self.submit(attempt, request)
            result = attempt.result.copy()
            if result["step"] in {"done", "failed"}:
                self.attempts.pop(attempt_id, None)
                attempt.result = {}
            return JSONResponse(result)

    async def submit(self, attempt: Attempt, request) -> None:
        action = request.path_params["action"]
        body = await json_object(request)
        if action == "phone":
            if attempt.result["step"] not in {"qr", "phone", "code"}:
                raise RequestError("invalid_step", 409)
            phone = required_text(body, "phone")
            await self.stop_qr(attempt)
            operation = self.phone(attempt, phone)
        elif action == "code" and attempt.result["step"] == "code":
            operation = self.code(attempt, required_text(body, "code"))
        elif action == "password" and attempt.result["step"] == "password":
            operation = self.password(attempt, required_text(body, "password"))
        else:
            raise RequestError("invalid_step", 409)
        try:
            await asyncio.wait_for(operation, CONNECT_TIMEOUT_SECONDS)
        except NETWORK_ERRORS:
            await self.fail(attempt, "telegram_unreachable")

    async def phone(self, attempt: Attempt, phone: str) -> None:
        attempt.result = {"step": "phone"}
        try:
            sent = await attempt.client.send_code_request(phone)
            attempt.phone = phone
            attempt.phone_code_hash = sent.phone_code_hash
            attempt.result = {"step": "code"}
        except (errors.PhoneNumberInvalidError, errors.PhoneNumberBannedError):
            attempt.result["error"] = "invalid_phone"
        except (errors.FloodWaitError, errors.PhoneNumberFloodError):
            attempt.result["error"] = "flood"

    async def code(self, attempt: Attempt, code: str) -> None:
        attempt.result = {"step": "code"}
        try:
            await attempt.client.sign_in(
                phone=attempt.phone, code=code, phone_code_hash=attempt.phone_code_hash
            )
            await self.complete(attempt)
        except errors.SessionPasswordNeededError:
            await self.require_password(attempt)
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
            attempt.result["error"] = "invalid_code"
        except errors.PhoneCodeExpiredError:
            attempt.result["error"] = "code_expired"

    async def password(self, attempt: Attempt, password: str) -> None:
        attempt.result.pop("error", None)
        try:
            await attempt.client.sign_in(password=password)
            await self.complete(attempt)
        except errors.PasswordHashInvalidError:
            attempt.result["error"] = "invalid_password"

    async def check(self, request) -> Response:
        body = await json_object(request)
        try:
            client = self.client_factory(required_text(body, "session"))
        except ValueError:
            return JSONResponse({"error": "session_revoked"}, status_code=401)
        try:
            user = await asyncio.wait_for(self.check_client(client), CONNECT_TIMEOUT_SECONDS)
            if user is None:
                return JSONResponse({"error": "session_revoked"}, status_code=401)
            return JSONResponse({"account": account_details(user)})
        except REVOKED_ERRORS:
            return JSONResponse({"error": "session_revoked"}, status_code=401)
        except NETWORK_ERRORS:
            return JSONResponse({"error": "telegram_unreachable"}, status_code=503)
        finally:
            await disconnect(client)

    async def check_client(self, client):
        await client.connect()
        if not await client.is_user_authorized():
            return None
        return await client.get_me()


def create_app(service: LoginService | None = None) -> Starlette:
    token = os.environ["LOGIN_SERVICE_KEY"]
    if not token:
        raise ValueError("Missing login service key")
    service = service or LoginService()

    @asynccontextmanager
    async def lifespan(app):
        sweeper = asyncio.create_task(service.sweep())
        try:
            yield
        finally:
            sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await sweeper
            await service.close()

    async def health(request):
        return JSONResponse({"ok": True})

    async def begin(request):
        await json_object(request)
        return JSONResponse(await service.begin())

    app = Starlette(
        routes=[
            Route("/healthz", health),
            Route("/readyz", health),
            Route("/login", begin, methods=["POST"]),
            Route("/login/{attempt_id}", service.handle_attempt, methods=["GET", "DELETE"]),
            Route("/login/{attempt_id}/{action}", service.handle_attempt, methods=["POST"]),
            Route("/check", service.check, methods=["POST"]),
        ],
        lifespan=lifespan,
        exception_handlers={
            RequestError: request_error,
            HTTPException: http_error,
            Exception: internal_error,
        },
    )
    app.state.service = service
    app.add_middleware(PlatformMiddleware, token=token)
    return app
