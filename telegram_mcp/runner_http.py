"""HTTP entrypoint for running Telegram MCP behind Dokploy.

The upstream server is primarily a stdio MCP server. Dokploy and other PaaS
runtimes expect a long-running HTTP process, so this module exposes the same
FastMCP server through MCP Streamable HTTP at ``/mcp``.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from typing import Iterable, Literal, cast

import nest_asyncio
import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route
from mcp.server.transport_security import TransportSecuritySettings
from telethon.errors import RPCError
from telethon.tl.functions.messages import SetTypingRequest
from telethon.tl.types import SendMessageTypingAction

from telegram_mcp import runtime as _runtime
from telegram_mcp.install_guard import UnsafeInstallationError, assert_safe_distribution
from telegram_mcp.team_replies import ReplyReader, configure_reply_reader
from telegram_mcp.thread_events import ThreadOutbox, configure_thread_outbox

try:
    assert_safe_distribution()
except UnsafeInstallationError as exc:  # pragma: no cover - startup guard
    raise SystemExit(str(exc)) from None

from telegram_mcp.runner import _connect_authorized_client  # noqa: E402
import telegram_mcp.tools  # noqa: F401,E402 - registers MCP tools via decorators


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Tiny bearer-token guard for remote MCP deployments.

    Set MCP_AUTH_TOKEN in the container environment. Health endpoints are left
    public so Dokploy can probe the container without credentials.
    """

    def __init__(self, app, token: str, public_paths: Iterable[str] = ("/", "/healthz")):
        super().__init__(app)
        self.token = token
        self.public_paths = set(public_paths)

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self.public_paths:
            return await call_next(request)
        expected = f"Bearer {self.token}"
        if request.headers.get("authorization") != expected:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def _configure_http_settings() -> None:
    """Apply env-driven HTTP settings to the FastMCP instance."""

    settings = _runtime.mcp.settings
    settings.host = os.getenv("HOST", "0.0.0.0")
    settings.port = int(os.getenv("PORT", "8000"))
    settings.streamable_http_path = os.getenv("MCP_PATH", "/mcp")
    settings.log_level = cast(
        Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        os.getenv("LOG_LEVEL", settings.log_level).upper(),
    )
    settings.stateless_http = os.getenv("MCP_STATELESS_HTTP", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    allowed_hosts = [
        host.strip()
        for host in os.getenv(
            "MCP_ALLOWED_HOSTS",
            "127.0.0.1,localhost,telegram-mcp.dokploy.windbit.dev",
        ).split(",")
        if host.strip()
    ]
    settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    )


async def _serve_file(request):
    """Serve a previously downloaded file from an allowed root (behind bearer auth).

    Files are resolved relative to the first server root; the resolved path must
    stay within an allowed root, so `..` traversal is rejected.
    """
    roots = _runtime.SERVER_ALLOWED_ROOTS
    if not roots:
        return PlainTextResponse("file serving disabled: no allowed roots", status_code=404)
    candidate = roots[0] / request.path_params["file_path"]
    try:
        candidate = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return PlainTextResponse("not found", status_code=404)
    if not _runtime._path_is_within_any_root(candidate, roots) or not candidate.is_file():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(candidate)


def thread_event_reader(outbox: ThreadOutbox):
    async def read_events(request: Request):
        raw_cursor = request.query_params.get("after", "0")
        if not raw_cursor.isascii() or not raw_cursor.isdecimal() or len(raw_cursor) > 18:
            return JSONResponse({"error": "invalid cursor"}, status_code=400)
        return JSONResponse(await outbox.wait_after(int(raw_cursor)))

    return read_events


def team_reply_reader(replies: ReplyReader):
    async def read_replies(request: Request):
        key = request.query_params.get("key")
        raw_cursor = request.query_params.get("after", "0")
        if key not in replies:
            return JSONResponse({"error": "subscription-not-found"}, status_code=404)
        if not raw_cursor.isascii() or not raw_cursor.isdecimal() or len(raw_cursor) > 18:
            return JSONResponse({"error": "invalid cursor"}, status_code=400)
        try:
            page = await replies.wait_after(key, int(raw_cursor))
        except (asyncio.TimeoutError, OSError):
            return JSONResponse({"error": "telegram-unavailable"}, status_code=503)
        return JSONResponse(page, headers={"Cache-Control": "no-store"})

    return read_replies


async def typing(request):
    """Show «typing…» in a chat; Telegram drops the status by itself after a few seconds."""
    try:
        chat_id = int((await request.json())["chat_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"error": "invalid-chat"}, status_code=400)
    client = _runtime.get_client(None)
    try:
        await client(
            SetTypingRequest(await client.get_input_entity(chat_id), SendMessageTypingAction())
        )
    except (ValueError, RPCError):
        return JSONResponse({"error": "chat-unavailable"}, status_code=404)
    except OSError:
        return JSONResponse({"error": "telegram-unavailable"}, status_code=503)
    return JSONResponse({"ok": True})


def _build_app(outbox: ThreadOutbox | None = None, replies: ReplyReader | None = None):
    if outbox is not None and not os.getenv("MCP_AUTH_TOKEN"):
        raise ValueError("Thread events require bearer authentication")
    app = _runtime.mcp.streamable_http_app()

    async def healthz(request):  # noqa: ARG001
        return JSONResponse(
            {
                "ok": True,
                "service": "telegram-mcp",
                "transport": "streamable-http",
                "path": _runtime.mcp.settings.streamable_http_path,
                "accounts": sorted(_runtime.clients.keys()),
            }
        )

    async def root(request):  # noqa: ARG001
        return PlainTextResponse("telegram-mcp streamable-http endpoint: /mcp\n")

    if outbox is not None:
        app.routes.append(Route("/thread-events", thread_event_reader(outbox), methods=["GET"]))
    if replies is not None:
        app.routes.append(Route("/team-replies", team_reply_reader(replies), methods=["GET"]))
    app.routes.append(Route("/healthz", healthz, methods=["GET"]))
    app.routes.append(Route("/typing", typing, methods=["POST"]))
    app.routes.append(Route("/", root, methods=["GET"]))
    app.routes.append(Route("/files/{file_path:path}", _serve_file, methods=["GET"]))

    token = os.getenv("MCP_AUTH_TOKEN")
    if token:
        app.add_middleware(BearerAuthMiddleware, token=token)
    else:
        print(
            "WARNING: MCP_AUTH_TOKEN is not set; remote MCP endpoint is unauthenticated.",
            file=sys.stderr,
        )
    return app


async def _main_http() -> None:
    try:
        labels = ", ".join(_runtime.clients.keys())
        print(
            f"Starting {len(_runtime.clients)} Telegram client(s) ({labels})...", file=sys.stderr
        )
        outbox = configure_thread_outbox(_runtime.clients, _runtime.is_chat_allowed)
        replies = configure_reply_reader(_runtime.clients, _runtime.is_chat_allowed)
        await asyncio.gather(
            *(
                _connect_authorized_client(label, client)
                for label, client in _runtime.clients.items()
            )
        )

        print("Warming entity caches...", file=sys.stderr)
        await asyncio.gather(*(client.get_dialogs() for client in _runtime.clients.values()))

        if outbox is not None:
            await outbox.recover(_runtime.clients[outbox.subscription.account])

        _configure_http_settings()
        app = _build_app(outbox, replies)
        settings = _runtime.mcp.settings
        print(
            "Telegram client(s) started "
            f"({labels}). Running MCP Streamable HTTP on "
            f"{settings.host}:{settings.port}{settings.streamable_http_path}",
            file=sys.stderr,
        )
        config = uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
        server = uvicorn.Server(config)
        await server.serve()
    except Exception as exc:
        print(f"Error starting HTTP MCP server: {exc}", file=sys.stderr)
        if isinstance(exc, sqlite3.OperationalError) and "database is locked" in str(exc):
            print(
                "Database lock detected. Please ensure no other instances are using the same file session.",
                file=sys.stderr,
            )
        sys.exit(1)
    finally:
        try:
            await asyncio.gather(
                *(client.disconnect() for client in _runtime.clients.values()),
                return_exceptions=True,
            )
        except Exception:
            pass


def main() -> None:
    _runtime._configure_allowed_roots_from_cli(sys.argv[1:])
    _runtime._apply_exposed_tools_mode()
    nest_asyncio.apply()
    asyncio.run(_main_http())


if __name__ == "__main__":
    main()
