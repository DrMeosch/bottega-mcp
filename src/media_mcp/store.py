"""Bounded in-memory store of result images, scoped per user and chat.

Nothing is written to disk. Entries expire after a TTL, and the oldest entries are evicted when the
store would grow past its byte limit. A handle only resolves inside the scope that created it.
"""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Scope:
    """Who may see an image: always a user, and a chat when Open WebUI forwards the chat id."""

    user_id: str
    chat_id: str | None = None


@dataclass(frozen=True)
class StoredImage:
    handle: str
    scope: Scope
    data: bytes = field(repr=False)
    mime_type: str
    width: int
    height: int
    model: str
    expires_at: float


class StoreFullError(Exception):
    """The image is larger than the whole store."""


class ImageStore:
    def __init__(
        self,
        *,
        ttl_seconds: float,
        max_bytes: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._clock = clock
        self._images: OrderedDict[str, StoredImage] = OrderedDict()
        self._last: dict[Scope, str] = {}
        self._bytes = 0

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._images)

    def put(
        self, scope: Scope, data: bytes, *, mime_type: str, width: int, height: int, model: str
    ) -> StoredImage:
        if len(data) > self._max_bytes:
            raise StoreFullError("image is larger than the result store")
        self._expire()
        while self._bytes + len(data) > self._max_bytes:
            self._drop(next(iter(self._images)))
        handle = self._new_handle()
        image = StoredImage(
            handle=handle,
            scope=scope,
            data=data,
            mime_type=mime_type,
            width=width,
            height=height,
            model=model,
            expires_at=self._clock() + self._ttl,
        )
        self._images[handle] = image
        self._bytes += len(data)
        self._last[scope] = handle
        return image

    def get(self, scope: Scope, handle: str) -> StoredImage | None:
        """The image behind `handle`, only when it belongs to `scope`."""
        image = self._live(handle)
        if image is None or image.scope != scope:
            return None
        return image

    def last(self, scope: Scope) -> StoredImage | None:
        handle = self._last.get(scope)
        return None if handle is None else self.get(scope, handle)

    def get_unscoped(self, handle: str) -> StoredImage | None:
        """For signed download links, whose signature is the authorization."""
        return self._live(handle)

    def _live(self, handle: str) -> StoredImage | None:
        image = self._images.get(handle)
        if image is None:
            return None
        if image.expires_at <= self._clock():
            self._drop(handle)
            return None
        return image

    def _expire(self) -> None:
        now = self._clock()
        # Entries are kept in insertion order with one TTL, so expired entries come first.
        while self._images:
            handle, image = next(iter(self._images.items()))
            if image.expires_at > now:
                break
            self._drop(handle)

    def _drop(self, handle: str) -> None:
        image = self._images.pop(handle)
        self._bytes -= len(image.data)
        if self._last.get(image.scope) == handle:
            del self._last[image.scope]

    def _new_handle(self) -> str:
        while True:
            handle = "img_" + secrets.token_hex(5)
            if handle not in self._images:
                return handle
