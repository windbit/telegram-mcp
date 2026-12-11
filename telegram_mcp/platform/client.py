"""Memory-only clients with a credential-safe logging boundary."""

import asyncio
import logging
import os
import struct
from collections.abc import Callable

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from telegram_mcp.client_identity import client_identity_kwargs

CONNECT_TIMEOUT_SECONDS = 30
DISCONNECT_TIMEOUT_SECONDS = 5
REVOKED_ERRORS = (
    errors.UnauthorizedError,
    errors.AuthKeyUnregisteredError,
    errors.AuthKeyDuplicatedError,
    errors.AuthKeyInvalidError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)
REVOCATION_CODES = {
    errors.AuthKeyDuplicatedError: "auth_key_duplicated",
    errors.UserDeactivatedError: "user_deactivated",
    errors.UserDeactivatedBanError: "user_deactivated",
    errors.SessionExpiredError: "session_expired",
}


class PlatformClient(TelegramClient):
    on_revoked: Callable[[str], None] | None = None

    async def connect(self):
        return await asyncio.wait_for(super().connect(), CONNECT_TIMEOUT_SECONDS)

    async def _call(self, *args, **kwargs):
        try:
            return await super()._call(*args, **kwargs)
        except (errors.MultiError, *REVOKED_ERRORS) as exc:
            failures = exc.exceptions if isinstance(exc, errors.MultiError) else [exc]
            for failure in failures:
                if isinstance(failure, REVOKED_ERRORS) and self.on_revoked is not None:
                    self.on_revoked(REVOCATION_CODES.get(type(failure), "session_revoked"))
                    break
            raise

    async def start(self, *args, **kwargs):
        await self.connect()
        if not await self.is_user_authorized():
            if self.on_revoked is not None:
                self.on_revoked("session_revoked")
            raise errors.AuthKeyUnregisteredError(None)
        return self


def create_client(session: str = "") -> PlatformClient:
    try:
        memory_session = StringSession(session)
    except (ValueError, struct.error):
        raise ValueError("Invalid Telegram session") from None
    logger = logging.getLogger("telegram_mcp.platform.telethon")
    logger.setLevel(logging.CRITICAL + 1)
    logger.propagate = False
    return PlatformClient(
        memory_session,
        int(os.environ["TELEGRAM_API_ID"]),
        os.environ["TELEGRAM_API_HASH"],
        base_logger=logger,
        connection_retries=1,
        request_retries=1,
        flood_sleep_threshold=0,
        timeout=CONNECT_TIMEOUT_SECONDS,
        **client_identity_kwargs(),
    )


async def disconnect(client) -> None:
    if client.session is None:
        return
    try:
        await asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT_SECONDS)
    except (OSError, asyncio.TimeoutError):
        pass


def account_details(user) -> dict:
    result = {"id": str(user.id)}
    for source, target in (
        ("username", "username"),
        ("first_name", "firstName"),
        ("last_name", "lastName"),
    ):
        value = getattr(user, source, None)
        if value:
            result[target] = value
    return result
