"""Memory-only clients with a credential-safe logging boundary."""

import asyncio
import logging
import os
from collections.abc import Callable

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from telegram_mcp.client_identity import client_identity_kwargs

CONNECT_TIMEOUT_SECONDS = 30
DISCONNECT_TIMEOUT_SECONDS = 5
REVOKED_ERRORS = (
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

    async def _call(self, *args, **kwargs):
        try:
            return await super()._call(*args, **kwargs)
        except REVOKED_ERRORS as exc:
            if self.on_revoked is not None:
                self.on_revoked(REVOCATION_CODES.get(type(exc), "session_revoked"))
            raise


def create_client(session: str = "") -> PlatformClient:
    logger = logging.getLogger("telegram_mcp.platform.telethon")
    logger.setLevel(logging.CRITICAL + 1)
    logger.propagate = False
    return PlatformClient(
        StringSession(session),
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
