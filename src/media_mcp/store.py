"""Bounded in-memory store of result images and videos, scoped per user and chat.

Nothing is written to disk. Entries expire after a TTL, and the oldest entries are evicted when the
store would grow past its byte limit. A handle only resolves inside the scope that created it.
"""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["image", "video"]

# Handle prefix per kind: img_<10 hex> and vid_<10 hex>.
PREFIXES: dict[Kind, str] = {"image": "img_", "video": "vid_"}


@dataclass(frozen=True)
class Scope:
    """Who may see a result: always a user, and a chat when Open WebUI forwards the chat id."""

    user_id: str
    chat_id: str | None = None


@dataclass(frozen=True)
class StoredMedia:
    handle: str
    kind: Kind
    scope: Scope
    data: bytes = field(repr=False)
    mime_type: str
    model: str
    expires_at: float
    # Pixel size of an image; None for a video.
    width: int | None = None
    height: int | None = None


class StoreFullError(Exception):
    """The result is larger than the whole store."""


class MediaStore:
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
        self._entries: OrderedDict[str, StoredMedia] = OrderedDict()
        self._last: dict[tuple[Scope, Kind], str] = {}
        self._bytes = 0

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    def put(
        self,
        scope: Scope,
        data: bytes,
        *,
        kind: Kind = "image",
        mime_type: str,
        model: str,
        width: int | None = None,
        height: int | None = None,
    ) -> StoredMedia:
        if len(data) > self._max_bytes:
            raise StoreFullError(f"{kind} is larger than the result store")
        self._expire()
        while self._bytes + len(data) > self._max_bytes:
            self._drop(next(iter(self._entries)))
        entry = StoredMedia(
            handle=self._new_handle(kind),
            kind=kind,
            scope=scope,
            data=data,
            mime_type=mime_type,
            model=model,
            expires_at=self._clock() + self._ttl,
            width=width,
            height=height,
        )
        self._entries[entry.handle] = entry
        self._bytes += len(data)
        self._last[scope, kind] = entry.handle
        return entry

    def get(self, scope: Scope, handle: str) -> StoredMedia | None:
        """The result behind `handle`, only when it belongs to `scope`."""
        entry = self._live(handle)
        if entry is None or entry.scope != scope:
            return None
        return entry

    def last(self, scope: Scope, kind: Kind = "image") -> StoredMedia | None:
        """The most recent result of this kind in `scope`."""
        handle = self._last.get((scope, kind))
        return None if handle is None else self.get(scope, handle)

    def get_unscoped(self, handle: str) -> StoredMedia | None:
        """For signed download links, whose signature is the authorization."""
        return self._live(handle)

    def _live(self, handle: str) -> StoredMedia | None:
        entry = self._entries.get(handle)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._drop(handle)
            return None
        return entry

    def _expire(self) -> None:
        now = self._clock()
        # Entries are kept in insertion order with one TTL, so expired entries come first.
        while self._entries:
            handle, entry = next(iter(self._entries.items()))
            if entry.expires_at > now:
                break
            self._drop(handle)

    def _drop(self, handle: str) -> None:
        entry = self._entries.pop(handle)
        self._bytes -= len(entry.data)
        if self._last.get((entry.scope, entry.kind)) == handle:
            del self._last[entry.scope, entry.kind]

    def _new_handle(self, kind: Kind) -> str:
        while True:
            handle = PREFIXES[kind] + secrets.token_hex(5)
            if handle not in self._entries:
                return handle
