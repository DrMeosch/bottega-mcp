"""Calls back to Open WebUI with the user's own token: validate it, and fetch the user's files.

The token is only ever sent to the configured Open WebUI URL. It is never logged.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass

import httpx2

logger = logging.getLogger(__name__)

# An Open WebUI file reference as the chat model sees it, absolute or relative:
# /api/v1/files/<id>/content (the form in <attached_files>). The host, if any, is ignored.
FILE_URL = re.compile(r"^(?:https?://[^/\s]+)?/api/v1/files/([A-Za-z0-9_-]{1,128})/content$")

# An Open WebUI user id, as carried in the "id" claim of its tokens (a UUID).
USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Account roles that Open WebUI lets use the app; "pending" accounts await an admin's approval.
ACTIVE_ROLES = frozenset({"user", "admin"})


@dataclass(frozen=True)
class User:
    id: str
    role: str


class AuthError(Exception):
    """The token is missing, invalid or not allowed; or, with `unavailable`, Open WebUI could not check it."""

    def __init__(self, message: str, *, unavailable: bool = False) -> None:
        super().__init__(message)
        self.unavailable = unavailable


class FileFetchError(Exception):
    """A file could not be read from Open WebUI. `kind`: not_found, too_large or gateway (Open WebUI
    failed)."""

    def __init__(self, message: str, kind: str = "gateway") -> None:
        super().__init__(message)
        self.kind = kind


def file_id_from_url(value: str) -> str | None:
    match = FILE_URL.match(value.strip())
    return match.group(1) if match else None


class OpenWebUI:
    def __init__(self, client: httpx2.AsyncClient, *, max_file_bytes: int) -> None:
        self._client = client
        self._max_file_bytes = max_file_bytes

    async def validate(self, token: str) -> User:
        """Check the token with Open WebUI and return the user it belongs to.

        Open WebUI forwards a signed JWT whose "id" claim names the user: a "session" token for a
        chat in the browser, a "subagent" token for sub-agent runs and queued turns, and an
        "automation" token for automations. Open WebUI checks it (signature, expiry, type, revocation and the
        account's role) on GET /api/v1/users/{id}/info, which accepts all three types, and answers
        with that user's id and role. The id in the answer must match the claim.
        """
        claimed_id = _claimed_user_id(token)
        if claimed_id is None:
            raise AuthError("invalid or expired token")
        try:
            response = await self._client.get(f"/api/v1/users/{claimed_id}/info", headers=_bearer(token))
        except httpx2.HTTPError as exc:
            logger.warning("Open WebUI token check failed: %s", type(exc).__name__)
            raise AuthError("Open WebUI is not reachable to check the token", unavailable=True) from None
        if response.status_code in (401, 403):
            raise AuthError("invalid or expired token, or the account is not active")
        if response.status_code != 200:
            logger.warning("Open WebUI token check answered HTTP %d", response.status_code)
            raise AuthError("the token could not be checked", unavailable=response.status_code >= 500)
        try:
            body = response.json()
            user = User(id=str(body["id"]), role=str(body["role"]))
        except ValueError, KeyError, TypeError:
            raise AuthError("the token could not be checked") from None
        if user.id != claimed_id:
            logger.warning("Open WebUI token check answered for a different user")
            raise AuthError("the token could not be checked")
        if user.role not in ACTIVE_ROLES:
            raise AuthError("this account is not active")
        return user

    async def fetch_file(self, token: str, file_id: str) -> bytes:
        try:
            async with self._client.stream(
                "GET", f"/api/v1/files/{file_id}/content", headers=_bearer(token)
            ) as response:
                if response.status_code in (401, 403, 404):
                    raise FileFetchError(
                        f"file {file_id} was not found or is not shared with this user", "not_found"
                    )
                if response.status_code != 200:
                    raise FileFetchError(
                        f"Open WebUI answered HTTP {response.status_code} for file {file_id}"
                    )
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > self._max_file_bytes:
                    raise FileFetchError(f"file {file_id} is too large", "too_large")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_file_bytes:
                        raise FileFetchError(f"file {file_id} is too large", "too_large")
                    chunks.append(chunk)
        except httpx2.HTTPError as exc:
            raise FileFetchError(f"Open WebUI could not be reached for file {file_id}") from exc
        return b"".join(chunks)


def _claimed_user_id(token: str) -> str | None:
    """The user id named in a JWT's payload, read without checking the signature.

    Only used to pick the URL of the check; Open WebUI verifies the token on that call.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError, RecursionError:
        return None
    user_id = payload.get("id") if isinstance(payload, dict) else None
    return user_id if isinstance(user_id, str) and USER_ID.fullmatch(user_id) else None


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
