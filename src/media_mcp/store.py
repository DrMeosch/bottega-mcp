"""Bounded store of result images and videos on disk, scoped per user and chat.

Each result is one file in the store directory, readable by the server's user only. Memory holds only
the index: handle, scope, type, size, path and expiry. Entries expire after a TTL, and the oldest
entries are evicted when the files would grow past the byte limit; their files are deleted. The index
lives in the process, so files left by an earlier process are deleted when a store opens its directory.
A handle only resolves inside the scope that created it.

Files are written under a temporary name and renamed into place, so a result is never seen half
written. The index is changed only from the event loop thread; writing and reading file contents may
happen in worker threads.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

logger = logging.getLogger(__name__)

Kind = Literal["image", "video"]

# Handle prefix per kind: img_<10 hex> and vid_<10 hex>.
PREFIXES: dict[Kind, str] = {"image": "img_", "video": "vid_"}

# A stored result is named by its handle, a file being written by 16 random hex digits and ".part".
# Only names of these forms are ever deleted from the directory.
_OWN_FILE = re.compile(r"(?:img|vid)_[0-9a-f]{10}|[0-9a-f]{16}\.part")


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
    expires_at: float
    # Pixel size of an image; None for a video.
    width: int | None = None
    height: int | None = None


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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dir = _open_directory(Path(directory))
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._clock = clock
        self._entries: OrderedDict[str, StoredMedia] = OrderedDict()
        self._last: dict[tuple[Scope, Kind], str] = {}
        self._bytes = 0
        self._remove_own_files()

    @property
    def directory(self) -> Path:
        return self._dir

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
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        while True:
            path = self._dir / f"{secrets.token_hex(8)}.part"
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                continue
            os.close(fd)
            break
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

        The oldest results are deleted to make room. StoreFullError when it is larger than the store.
        """
        size = temp.stat().st_size
        if size > self._max_bytes:
            raise StoreFullError(f"{kind} is larger than the result store")
        self.expire()
        while self._bytes + size > self._max_bytes:
            self._drop(next(iter(self._entries)))
        handle = self._new_handle(kind)
        path = self._dir / handle
        temp.rename(path)
        entry = StoredMedia(
            handle=handle,
            kind=kind,
            scope=scope,
            path=path,
            size=size,
            mime_type=mime_type,
            model=model,
            expires_at=self._clock() + self._ttl,
            width=width,
            height=height,
        )
        self._entries[handle] = entry
        self._bytes += size
        self._last[scope, kind] = handle
        return entry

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
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
        return os.fdopen(fd, "rb")

    @classmethod
    def read(cls, entry: StoredMedia) -> bytes:
        """The result's bytes. FileNotFoundError when it was deleted meanwhile. Safe from any thread."""
        with cls.open(entry) as file:
            return file.read()

    # --- housekeeping ----------------------------------------------------------------------------------

    def expire(self) -> None:
        """Delete the results whose time is up."""
        now = self._clock()
        # Entries are kept in insertion order with one TTL, so expired entries come first.
        while self._entries:
            handle, entry = next(iter(self._entries.items()))
            if entry.expires_at > now:
                break
            self._drop(handle)

    def clear(self) -> None:
        """Delete every result."""
        while self._entries:
            self._drop(next(iter(self._entries)))

    def _live(self, handle: str) -> StoredMedia | None:
        entry = self._entries.get(handle)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._drop(handle)
            return None
        return entry

    def _drop(self, handle: str) -> None:
        entry = self._entries.pop(handle)
        self._bytes -= entry.size
        if self._last.get((entry.scope, entry.kind)) == handle:
            del self._last[entry.scope, entry.kind]
        try:
            entry.path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("could not delete %s: %s", entry.path.name, exc)

    def _new_handle(self, kind: Kind) -> str:
        while True:
            handle = PREFIXES[kind] + secrets.token_hex(5)
            if handle not in self._entries and not (self._dir / handle).exists():
                return handle

    def _remove_own_files(self) -> None:
        """Delete results and partly written files that an earlier process left behind."""
        for path in self._dir.iterdir():
            if _OWN_FILE.fullmatch(path.name):
                path.unlink(missing_ok=True)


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
