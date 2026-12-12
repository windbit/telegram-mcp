"""Authenticated HTTP boundaries shared by the platform services."""

import hmac
import json

from starlette.requests import Request
from starlette.responses import JSONResponse

MAX_BODY_BYTES = 64 * 1024
PUBLIC_PATHS = {"/healthz", "/readyz"}


class RequestError(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code = code
        self.status = status


class PlatformMiddleware:
    def __init__(self, app, *, token: str, state=None):
        self.app = app
        self.token = token.encode()
        self.state = state

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        response = self.authorize(request)
        if response is not None:
            return await response(scope, receive, send)

        started = False

        async def track_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, track_send)
        except Exception:
            # Provider exceptions can contain the submitted credentials.
            if not started:
                await JSONResponse({"error": "internal_error"}, status_code=500)(
                    scope, receive, send
                )

    def authorize(self, request: Request):
        path = request.url.path
        if self.state is not None and self.state.logged_out and path != "/healthz":
            return JSONResponse({"error": "session_revoked"}, status_code=401)
        if path in PUBLIC_PATHS:
            return None
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(value.encode(), self.token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if path == "/mcp" and self.state is not None and not self.state.ready:
            code = "session_revoked" if self.state.revoked_reason is not None else "not_ready"
            return JSONResponse({"error": code}, status_code=503)
        return None


async def json_object(request: Request) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise RequestError("invalid_request", 413)
    try:
        value = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise RequestError("invalid_request") from None
    if not isinstance(value, dict):
        raise RequestError("invalid_request")
    return value


def required_text(body: dict, field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise RequestError("invalid_request")
    return value


async def request_error(request, exc: RequestError):
    return JSONResponse({"error": exc.code}, status_code=exc.status)


async def http_error(request, exc):
    code = "not_found" if exc.status_code == 404 else "method_not_allowed"
    return JSONResponse({"error": code}, status_code=exc.status_code)


async def internal_error(request, exc):
    return JSONResponse({"error": "internal_error"}, status_code=500)
