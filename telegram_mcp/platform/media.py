"""Bounded ephemeral media storage and one-time streaming downloads."""

import asyncio
import mimetypes
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from starlette.responses import FileResponse

from .http import RequestError

DEFAULT_MEDIA_MAX_BYTES = 400 * 1024 * 1024
FILE_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")


@dataclass(frozen=True)
class StoredMedia:
    path: Path
    name: str
    size: int
    content_type: str


class MediaLimitExceeded(Exception):
    pass


class MediaStore:
    def __init__(self, directory: str, max_bytes: int):
        if max_bytes <= 0:
            raise ValueError("Invalid media limit")
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.files: dict[str, StoredMedia] = {}
        self.sending: set[str] = set()
        self.lock = asyncio.Lock()
        self.transfer_lock = asyncio.Lock()
        self.evict(0)

    async def retain(self, staging: Path, name: str) -> StoredMedia:
        async with self.lock:
            size = staging.stat().st_size
            if size > self.max_bytes:
                raise MediaLimitExceeded
            self.evict(size, staging=staging)
            file_id = uuid4().hex
            path = self.directory / file_id
            os.replace(staging, path)
            name = Path(name).name
            media = StoredMedia(
                path, name, size, mimetypes.guess_type(name)[0] or "application/octet-stream"
            )
            self.files[file_id] = media
            return media

    def evict(self, incoming_size: int, *, staging: Path | None = None) -> None:
        candidates = sorted(
            (
                path
                for path in self.directory.rglob("*")
                if path.is_file() and not path.is_symlink() and path != staging
            ),
            key=lambda path: path.stat().st_mtime_ns,
        )
        total = sum(path.stat().st_size for path in candidates)
        for path in candidates:
            if total + incoming_size <= self.max_bytes:
                return
            if path.name in self.sending:
                continue
            total -= path.stat().st_size
            path.unlink(missing_ok=True)
            if path.parent == self.directory:
                self.files.pop(path.name, None)
        if total + incoming_size > self.max_bytes:
            raise MediaLimitExceeded

    async def claim(self, file_id: str) -> StoredMedia:
        if not FILE_ID_PATTERN.fullmatch(file_id):
            raise RequestError("not_found", 404)
        async with self.lock:
            media = self.files.get(file_id)
            if media is None or file_id in self.sending or not media.path.is_file():
                raise RequestError("not_found", 404)
            self.sending.add(file_id)
            return media

    async def release(self, file_id: str) -> None:
        async with self.lock:
            self.sending.discard(file_id)

    async def remove(self, file_id: str) -> None:
        async with self.lock:
            media = self.files.pop(file_id, None)
            if media is not None:
                media.path.unlink(missing_ok=True)
            self.sending.discard(file_id)


class OneTimeFileResponse(FileResponse):
    def __init__(self, store: MediaStore, media: StoredMedia):
        super().__init__(media.path, filename=media.name, media_type=media.content_type)
        self.store = store
        self.file_id = media.path.name
        self.headers["accept-ranges"] = "none"
        self.headers["cache-control"] = "no-store"

    async def __call__(self, scope, receive, send):
        # A partial response must not consume a one-time download.
        full_scope = {
            **scope,
            "headers": [(key, value) for key, value in scope["headers"] if key != b"range"],
            "extensions": {},
        }
        try:
            await super().__call__(full_scope, receive, send)
        except BaseException:
            await self.store.release(self.file_id)
            raise
        else:
            await self.store.remove(self.file_id)


def get_media_store() -> MediaStore:
    return _media_store(
        os.environ["MEDIA_DIR"],
        int(os.getenv("MEDIA_MAX_BYTES", str(DEFAULT_MEDIA_MAX_BYTES))),
    )


@lru_cache(maxsize=1)
def _media_store(directory: str, max_bytes: int) -> MediaStore:
    return MediaStore(directory, max_bytes)


async def download_media(client, message, limit: int) -> str:
    store = get_media_store()
    limit = min(limit, store.max_bytes)
    declared_size = getattr(getattr(message, "file", None), "size", None)
    if isinstance(declared_size, int) and declared_size > limit:
        return "Media exceeds the download limit."
    async with store.transfer_lock:
        staging = store.directory / f".download-{uuid4().hex}"

        async def enforce_limit(received: int, total: int | None) -> None:
            if received > limit or (total and total > limit):
                raise MediaLimitExceeded
            async with store.lock:
                store.evict(received, staging=staging)

        try:
            with staging.open("xb") as target:
                result = await client.download_media(
                    message, file=target, progress_callback=enforce_limit
                )
            if not result:
                return "Media download failed."
            if staging.stat().st_size > limit:
                raise MediaLimitExceeded
            name = getattr(getattr(message, "file", None), "name", None)
            if not name:
                extension = getattr(getattr(message, "file", None), "ext", None) or ".bin"
                name = f"telegram-{message.id}{extension}"
            media = await store.retain(staging, name)
            return f"Media downloaded: agentek-file://{media.path.name}\nName: {media.name}\nSize: {media.size} bytes"
        except MediaLimitExceeded:
            return "Media exceeds the download limit."
        finally:
            staging.unlink(missing_ok=True)
