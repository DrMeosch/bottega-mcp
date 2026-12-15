"""Bounded store of result images and videos on disk, scoped per user and chat.

Each result is two files in the store directory, readable by the server's user only: the content,
named by its handle, and its metadata (`<handle>.json`: scope, type, size, model, creation order,
expiry). Memory holds an index of the metadata. Results expire after a TTL, and the oldest results are
evicted when a configured byte limit or the free-space reserve would be crossed; their files are deleted.

Results survive a restart until they expire: a store that opens a directory rebuilds its index from the
metadata files, and deletes expired results and orphans (content without metadata, metadata without
content, files that were being written). A handle only resolves inside the scope that created it.

Files are written under a temporary name and renamed into place, so a result is never seen half
written. Content is renamed into place before its metadata and deleted after it, so a result whose
metadata exists always has its content. The index is changed only from the event loop thread; writing
and reading file contents may happen in worker threads.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, Literal

logger = logging.getLogger(__name__)

Kind = Literal["image", "video"]

# Handle prefix per kind: img_<10 hex> and vid_<10 hex>.
PREFIXES: dict[Kind, str] = {"image": "img_", "video": "vid_"}
KINDS: dict[str, Kind] = {prefix: kind for kind, prefix in PREFIXES.items()}

# A result's content is named by its handle and its metadata by the handle plus ".json"; a file being
# written is named by 16 random hex digits plus ".part". Only names of these forms are ever deleted.
_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")
_PART = re.compile(r"[0-9a-f]{16}\.part")
META_SUFFIX = ".json"

# The key that signs download links, kept with the results so that links work after a restart.
LINK_KEY_FILE = "link-signing.key"
LINK_KEY_BYTES = 32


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
    path: Path
    size: int
    mime_type: str
    model: str
    # Unix times (seconds).
    created_at: float
    expires_at: float
    # Creation order in the directory, also across restarts (the clock can tie or step back).
    sequence: int = 0
    # Pixel size of an image; None for a video.
    width: int | None = None
    height: int | None = None


WRITE_MARGIN_BYTES = 4096


class StoreFullError(Exception):
    """The result is larger than the whole store."""


class StoreDirectoryError(Exception):
    """The store directory cannot be used."""


class MediaStore:
    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        ttl_seconds: float,
        max_bytes: int,
        min_free_bytes: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = _open_directory(Path(directory))
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._min_free_bytes = min_free_bytes
        self._clock = clock
        # In creation order (the persisted sequence), which is the eviction order.
        self._entries: OrderedDict[str, StoredMedia] = OrderedDict()
        self._last: dict[tuple[Scope, Kind], str] = {}
        self._bytes = 0
        self._sequence = 0
        self._key: bytes | None = None
        self._load()

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    # --- writing ---------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def temp_file(self) -> Iterator[Path]:
        """A new empty file, readable by the server's user only, to write a result into.

        Pass it to `add` once it is complete. Whatever is not added is deleted when the block ends.
        """
        _open_directory(self._dir)
        self._keep_key()
        path = _create_exclusive(self._dir)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    def add(
        self,
        scope: Scope,
        temp: Path,
        *,
        kind: Kind = "image",
        mime_type: str,
        model: str,
        width: int | None = None,
        height: int | None = None,
    ) -> StoredMedia:
        """Store the complete file `temp` (from `temp_file`) as a new result: the file moves into place.

        The oldest results are deleted to make room. StoreFullError only when it is larger than the whole
        store (an explicit size cap). The free-space reserve never refuses a result.
        """
        size = temp.stat().st_size
        if self._max_bytes and size > self._max_bytes:
            raise StoreFullError(f"{kind} is larger than the result store")
        self.expire()
        while self._max_bytes and self._bytes + size > self._max_bytes:
            self._evict_oldest("raise MEDIA_MCP_STORE_MAX_MB")
        self._keep_reserve()
        handle = self._new_handle(kind)
        now = self._clock()
        entry = StoredMedia(
            handle=handle,
            kind=kind,
            scope=scope,
            path=self._dir / handle,
            size=size,
            mime_type=mime_type,
            model=model,
            created_at=now,
            expires_at=now + self._ttl,
            sequence=self._sequence + 1,
            width=width,
            height=height,
        )
        self._sequence = entry.sequence
        temp.rename(entry.path)
        try:
            self._write_meta(entry)
        except BaseException:
            entry.path.unlink(missing_ok=True)
            raise
        self._index(entry)
        return entry

    def make_room(self, size: int) -> bool:
        """Delete the oldest results until the volume has room for a file of `size` bytes, to write it.

        False only when there was nothing left to delete and it still does not fit.
        """
        self.expire()
        shortfall = size + WRITE_MARGIN_BYTES - shutil.disk_usage(self._dir).free
        deleted = False
        while shortfall > 0 and self._entries:
            shortfall -= self._entries[next(iter(self._entries))].size
            self._evict_oldest("the volume has no room for a new result")
            deleted = True
        return shortfall <= 0 or deleted

    def _keep_reserve(self) -> None:
        """Delete the oldest results to bring free space (it already counts the new file) up to the reserve.

        When the reserve is out of reach even with every kept result deleted, nothing more is deleted.
        The new result is kept either way.
        """
        if not self._min_free_bytes:
            return
        free = shutil.disk_usage(self._dir).free
        shortfall = self._min_free_bytes - free
        if shortfall > self._bytes:
            logger.warning(
                "free space %d bytes is below MEDIA_MCP_STORE_MIN_FREE_MB (%d bytes) and deleting results "
                "cannot restore it",
                free,
                self._min_free_bytes,
            )
            return
        while shortfall > 0:
            shortfall -= self._entries[next(iter(self._entries))].size
            self._evict_oldest("lower MEDIA_MCP_STORE_MIN_FREE_MB")

    def _evict_oldest(self, hint: str) -> None:
        oldest = self._entries[next(iter(self._entries))]
        logger.warning(
            "result store is full: deleting %s with %d seconds of retention left; %s",
            oldest.handle,
            max(0, round(oldest.expires_at - self._clock())),
            hint,
        )
        self._drop(oldest.handle)

    # --- reading ---------------------------------------------------------------------------------------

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

    @staticmethod
    def open(entry: StoredMedia) -> BinaryIO:
        """The result's file, open for reading. FileNotFoundError when it was deleted meanwhile.

        An open file stays readable when the entry expires or is evicted while it is being read.
        """
        return _open_no_follow(entry.path)

    @classmethod
    def read(cls, entry: StoredMedia) -> bytes:
        """The result's bytes. FileNotFoundError when it was deleted meanwhile. Safe from any thread."""
        with cls.open(entry) as file:
            return file.read()

    def link_key(self) -> bytes:
        """The key that signs download links, made on first use and kept in the store directory.

        StoreDirectoryError when it can be neither read nor written.
        """
        path = self._dir / LINK_KEY_FILE
        try:
            with _open_no_follow(path) as file:
                key = file.read(LINK_KEY_BYTES + 1)
            if len(key) == LINK_KEY_BYTES:
                self._key = key
                return key
            logger.warning("%s is damaged; download links made before are no longer valid", LINK_KEY_FILE)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise StoreDirectoryError(f"{path}: {exc.strerror or exc}") from None
        key = secrets.token_bytes(LINK_KEY_BYTES)
        try:
            self._write_atomically(path, key)
        except OSError as exc:
            raise StoreDirectoryError(f"{path}: {exc.strerror or exc}") from None
        self._key = key
        return key

    def _keep_key(self) -> None:
        """Write the link key back if its file is gone, so results on disk keep the key that signs them."""
        if self._key is not None and not (self._dir / LINK_KEY_FILE).exists():
            self._write_atomically(self._dir / LINK_KEY_FILE, self._key)

    # --- housekeeping ----------------------------------------------------------------------------------

    def expire(self) -> None:
        """Delete the results whose time is up."""
        now = self._clock()
        for handle, entry in list(self._entries.items()):
            if entry.expires_at <= now:
                self._drop(handle)

    def _live(self, handle: str) -> StoredMedia | None:
        entry = self._entries.get(handle)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._drop(handle)
            return None
        return entry

    def _index(self, entry: StoredMedia) -> None:
        self._entries[entry.handle] = entry
        self._bytes += entry.size
        self._last[entry.scope, entry.kind] = entry.handle

    def _drop(self, handle: str) -> None:
        entry = self._entries.pop(handle)
        self._bytes -= entry.size
        if self._last.get((entry.scope, entry.kind)) == handle:
            del self._last[entry.scope, entry.kind]
        # Metadata first: content left without metadata is an orphan, deleted at the next startup.
        self._remove(handle + META_SUFFIX, handle)

    def _new_handle(self, kind: Kind) -> str:
        while True:
            handle = PREFIXES[kind] + secrets.token_hex(5)
            taken = (self._dir / handle).exists() or (self._dir / (handle + META_SUFFIX)).exists()
            if handle not in self._entries and not taken:
                return handle

    def _write_meta(self, entry: StoredMedia) -> None:
        meta = {
            "handle": entry.handle,
            "user_id": entry.scope.user_id,
            "chat_id": entry.scope.chat_id,
            "size": entry.size,
            "mime_type": entry.mime_type,
            "model": entry.model,
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
            "sequence": entry.sequence,
            "width": entry.width,
            "height": entry.height,
        }
        self._write_atomically(self._dir / (entry.handle + META_SUFFIX), json.dumps(meta).encode())

    def _write_atomically(self, path: Path, data: bytes) -> None:
        temp = _create_exclusive(self._dir)
        try:
            temp.write_bytes(data)
            temp.rename(path)
        finally:
            temp.unlink(missing_ok=True)

    def _remove(self, *names: str) -> None:
        for name in names:
            try:
                (self._dir / name).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("could not delete %s: %s", name, exc)

    # --- startup ---------------------------------------------------------------------------------------

    def _load(self) -> None:
        """Rebuild the index from the directory; delete expired results and orphans."""
        now = self._clock()
        names = {path.name for path in self._dir.iterdir()}
        kept: list[StoredMedia] = []
        for name in names:
            if _PART.fullmatch(name):
                self._remove(name)  # being written when the earlier process stopped
            elif _HANDLE.fullmatch(name):
                if name + META_SUFFIX not in names:
                    self._remove(name)  # content without metadata
            elif name.endswith(META_SUFFIX) and _HANDLE.fullmatch(handle := name.removesuffix(META_SUFFIX)):
                entry = self._read_meta(handle)
                if entry is not None:
                    # A TTL lowered since the result was made applies to it too.
                    entry = replace(entry, expires_at=min(entry.expires_at, entry.created_at + self._ttl))
                if entry is None or entry.expires_at <= now:
                    self._remove(name, handle)
                else:
                    kept.append(entry)
        for entry in sorted(kept, key=lambda entry: entry.sequence):
            self._index(entry)
        # `last` is the most recently made result of each scope and kind.
        self._last = {}
        for entry in sorted(kept, key=lambda entry: entry.sequence):
            self._last[entry.scope, entry.kind] = entry.handle
        self._sequence = max((entry.sequence for entry in kept), default=0)
        # A byte limit lowered since the results were made applies to them too.
        while self._max_bytes and self._bytes > self._max_bytes:
            self._evict_oldest("raise MEDIA_MCP_STORE_MAX_MB")
        if self._entries:
            logger.info("kept %d results (%d bytes) from before the start", len(self._entries), self._bytes)

    def _read_meta(self, handle: str) -> StoredMedia | None:
        """The result `handle` as its metadata describes it, or None when it is unusable."""
        path = self._dir / handle
        try:
            with _open_no_follow(self._dir / (handle + META_SUFFIX)) as file:
                meta = json.loads(file.read(64 * 1024))
            content = path.lstat()
            entry = StoredMedia(
                handle=handle,
                kind=KINDS[handle[:4]],
                scope=Scope(_text(meta["user_id"]), _optional_text(meta["chat_id"])),
                path=path,
                size=_whole(meta["size"]),
                mime_type=_text(meta["mime_type"]),
                model=_text(meta["model"]),
                created_at=_number(meta["created_at"]),
                expires_at=_number(meta["expires_at"]),
                sequence=_whole(meta["sequence"]),
                width=_optional_whole(meta.get("width")),
                height=_optional_whole(meta.get("height")),
            )
            matches = meta.get("handle") == handle
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("deleting unreadable result %s: %s", handle, exc)
            return None
        if not matches or not stat.S_ISREG(content.st_mode) or content.st_size != entry.size:
            logger.warning("deleting result %s: its content does not match its metadata", handle)
            return None
        return entry


def _create_exclusive(directory: Path) -> Path:
    """A new empty owner-only file with a random `.part` name in `directory`."""
    while True:
        path = directory / f"{secrets.token_hex(8)}.part"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return path


def _open_no_follow(path: Path) -> BinaryIO:
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("expected text")
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _whole(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("expected a whole number")
    return value


def _optional_whole(value: object) -> int | None:
    return None if value is None else _whole(value)


def _number(value: object) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError("expected a number")
    return float(value)


def _open_directory(path: Path) -> Path:
    """Create the store directory (owner-only) when it is missing, and check that it can be used."""
    if not path.is_absolute():
        raise StoreDirectoryError(f"{path} is not an absolute path")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise StoreDirectoryError(f"{path}: {exc.strerror or exc}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise StoreDirectoryError(f"{path} is not a directory (a symbolic link is not followed)")
    # Another user's directory (say, one made in a shared /tmp before the server started) could have
    # its files replaced by that user.
    if info.st_uid != os.geteuid():
        raise StoreDirectoryError(f"{path} belongs to another user")
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise StoreDirectoryError(f"{path} is not writable")
    return path
