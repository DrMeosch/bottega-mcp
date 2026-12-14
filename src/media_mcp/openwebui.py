"""Calls back to Open WebUI with the user's own token: validate it, and fetch the user's files.

The token is only ever sent to the configured Open WebUI URL. It is never logged.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

import httpx2

logger = logging.getLogger(__name__)

# An Open WebUI file reference as the chat model sees it, absolute or relative:
# /api/v1/files/<id>/content (the form in <attached_files>), optionally without /content.
FILE_URL = re.compile(
    r"^(?:https?://[^/\s]+)?(?:/[^\s?#]*)?/api/v1/files/([A-Za-z0-9_-]{1,128})(?:/content)?/?(?:[?#]\S*)?$"
)
_CACHE_SIZE = 1024


@dataclass(frozen=True)
class User:
    id: str
    role: str


class AuthError(Exception):
    """The token is missing, invalid or not allowed."""


class FileFetchError(Exception):
    """A file could not be read from Open WebUI."""


def file_id_from_url(value: str) -> str | None:
    match = FILE_URL.match(value.strip())
    return match.group(1) if match else None


class OpenWebUI:
    def __init__(self, client: httpx2.AsyncClient, *, cache_seconds: float, max_file_bytes: int) -> None:
        self._client = client
        self._cache_seconds = cache_seconds
        self._max_file_bytes = max_file_bytes
        # sha256(token) -> (user, expiry); the token itself is not kept.
        self._cache: OrderedDict[str, tuple[User, float]] = OrderedDict()

    async def validate(self, token: str) -> User:
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        try:
            response = await self._client.get("/api/v1/auths/", headers=_bearer(token))
        except httpx2.HTTPError as exc:
            logger.warning("Open WebUI token check failed: %s", type(exc).__name__)
            raise AuthError("Open WebUI is not reachable to check the token") from None
        if response.status_code in (401, 403):
            raise AuthError("invalid or expired token")
        if response.status_code != 200:
            logger.warning("Open WebUI token check answered HTTP %d", response.status_code)
            raise AuthError("the token could not be checked")
        try:
            body = response.json()
            user = User(id=str(body["id"]), role=str(body.get("role") or "user"))
        except ValueError, KeyError, TypeError:
            raise AuthError("the token could not be checked") from None
        if not user.id or user.role == "pending":
            raise AuthError("this account is not active")
        if self._cache_seconds > 0:
            self._cache[key] = (user, time.monotonic() + self._cache_seconds)
            self._cache.move_to_end(key)
            while len(self._cache) > _CACHE_SIZE:
                self._cache.popitem(last=False)
        return user

    async def fetch_file(self, token: str, file_id: str) -> bytes:
        try:
            async with self._client.stream(
                "GET", f"/api/v1/files/{file_id}/content", headers=_bearer(token)
            ) as response:
                if response.status_code in (401, 403, 404):
                    raise FileFetchError(f"file {file_id} was not found or is not shared with this user")
                if response.status_code != 200:
                    raise FileFetchError(
                        f"Open WebUI answered HTTP {response.status_code} for file {file_id}"
                    )
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > self._max_file_bytes:
                    raise FileFetchError(f"file {file_id} is too large")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_file_bytes:
                        raise FileFetchError(f"file {file_id} is too large")
                    chunks.append(chunk)
        except httpx2.HTTPError as exc:
            raise FileFetchError(f"Open WebUI could not be reached for file {file_id}") from exc
        return b"".join(chunks)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
