"""Single-account stateless MCP transport and revocation reporting."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import httpx
from mcp.server.transport_security import TransportSecuritySettings
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from telethon import errors, functions

from .client import CONNECT_TIMEOUT_SECONDS, REVOKED_ERRORS, disconnect
from .http import PlatformMiddleware, RequestError, http_error, internal_error, request_error
from .media import MediaStore, OneTimeFileResponse, get_media_store

MONITOR_INTERVAL_SECONDS = 10
MAX_REPORT_RETRY_SECONDS = 30
REPORT_TIMEOUT_SECONDS = 10
logger = logging.getLogger(__name__)


class ConnectionService:
    def __init__(self, client, *, token: str, status_url: str):
        self.client = client
        self.token = token
        self.status_url = status_url
        self.authorized = False
        self.logged_out = False
        self.revoked_reason: str | None = None
        self.tasks: set[asyncio.Task] = set()
        self.client.on_revoked = self.revoke

    def spawn(self, operation) -> None:
        task = asyncio.create_task(operation)
        self.tasks.add(task)
        task.add_done_callback(self.finish_background)

    def finish_background(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Background Telegram operation failed.")

    def revoke(self, reason: str) -> None:
        self.authorized = False
        if self.revoked_reason is not None or self.logged_out:
            return
        self.revoked_reason = reason
        self.spawn(self.report_revocation(reason))

    async def report_revocation(self, reason: str) -> None:
        delay = 1
        async with httpx.AsyncClient(
            timeout=REPORT_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            while True:
                try:
                    response = await client.post(
                        self.status_url,
                        headers={"Authorization": f"Bearer {self.token}"},
                        json={"status": "needs_relogin", "reason": reason},
                    )
                    if response.status_code < 500:
                        return
                except httpx.RequestError:
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_REPORT_RETRY_SECONDS)

    async def start(self) -> None:
        try:
            await asyncio.wait_for(self.connect(), CONNECT_TIMEOUT_SECONDS)
        except REVOKED_ERRORS:
            self.revoke("session_revoked")
        except (OSError, asyncio.TimeoutError, errors.RPCError):
            self.authorized = False
        if self.ready:
            self.spawn(self.warm_dialogs())
        self.spawn(self.monitor())

    async def connect(self) -> None:
        await self.client.connect()
        self.authorized = await self.client.is_user_authorized()
        if not self.authorized:
            self.revoke("session_revoked")

    @property
    def ready(self) -> bool:
        return (
            self.authorized
            and self.client.is_connected()
            and self.revoked_reason is None
            and not self.logged_out
        )

    async def warm_dialogs(self) -> None:
        try:
            await asyncio.wait_for(self.client.get_dialogs(), CONNECT_TIMEOUT_SECONDS)
        except REVOKED_ERRORS:
            self.revoke("session_revoked")
        except (OSError, asyncio.TimeoutError, errors.RPCError):
            pass

    async def monitor(self) -> None:
        while not self.logged_out and self.revoked_reason is None:
            await asyncio.sleep(MONITOR_INTERVAL_SECONDS)
            try:
                if not self.client.is_connected() or not self.authorized:
                    await asyncio.wait_for(self.connect(), CONNECT_TIMEOUT_SECONDS)
                else:
                    await asyncio.wait_for(
                        self.client(functions.updates.GetStateRequest()), CONNECT_TIMEOUT_SECONDS
                    )
            except REVOKED_ERRORS:
                self.revoke("session_revoked")
            except (OSError, asyncio.TimeoutError, errors.RPCError):
                self.authorized = False

    async def readiness(self, request) -> Response:
        if self.ready:
            return JSONResponse({"ok": True})
        code = "session_revoked" if self.revoked_reason is not None else "not_ready"
        return JSONResponse({"error": code}, status_code=503)

    async def logout(self, request) -> Response:
        try:
            logged_out = await asyncio.wait_for(self.client.log_out(), CONNECT_TIMEOUT_SECONDS)
            if not logged_out and self.revoked_reason is None:
                return JSONResponse({"error": "telegram_unreachable"}, status_code=503)
        except REVOKED_ERRORS:
            pass
        except (OSError, asyncio.TimeoutError, errors.RPCError):
            return JSONResponse({"error": "telegram_unreachable"}, status_code=503)
        self.logged_out = True
        self.authorized = False
        await self.close()
        return Response(status_code=204)

    async def close(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await disconnect(self.client)


def create_app(
    service: ConnectionService | None = None, *, server=None, media_store: MediaStore | None = None
):
    token = os.environ["MCP_AUTH_TOKEN"]
    status_url = os.environ["CONSOLE_STATUS_URL"]
    if not token or not status_url or not os.environ["CONNECTION_ID"]:
        raise ValueError("Missing connection service configuration")
    if server is None:
        from telegram_mcp import runtime
        import telegram_mcp.tools  # noqa: F401

        server = runtime.mcp
        client = runtime.get_client()
        service = service or ConnectionService(client, token=token, status_url=status_url)
        runtime.SERVER_ALLOWED_ROOTS = [get_media_store().directory]
    if service is None:
        raise ValueError("Missing connection service")
    media_store = media_store or get_media_store()
    server.settings.stateless_http = True
    server.settings.streamable_http_path = "/mcp"
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    app = server.streamable_http_app()
    transport_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with transport_lifespan(app):
            service.spawn(service.start())
            try:
                yield
            finally:
                await service.close()

    async def health(request):
        return JSONResponse({"ok": True})

    async def serve_file(request):
        if request.method != "GET":
            raise RequestError("method_not_allowed", 405)
        media = await media_store.claim(request.path_params["file_id"])
        return OneTimeFileResponse(media_store, media)

    app.router.lifespan_context = lifespan
    app.routes.extend(
        [
            Route("/healthz", health),
            Route("/readyz", service.readiness),
            Route("/internal/files/{file_id}", serve_file),
            Route("/internal/logout", service.logout, methods=["POST"]),
        ]
    )
    app.add_exception_handler(RequestError, request_error)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(Exception, internal_error)
    app.state.service = service
    app.add_middleware(PlatformMiddleware, token=token, state=service)
    return app
