"""Bounded store of result images and videos: files on disk, indexed by rows in the database.

Each result is a file in the store directory, readable by the server's user only, named by its handle,
and a row of the table `result` (owner, chat, kind, model, prompt, size, file, type, creation, expiry,
cost, tool, calling client). Memory holds an index of the rows whose files exist, rebuilt from the
database at startup. A result expires after a TTL, and the oldest results are evicted when a configured
byte limit or the free-space reserve would be crossed: their files are deleted and their rows marked
expired, never deleted, so that the history stays.
A handle only resolves inside the scope that created it.

A result is written in this order: its content goes to a temporary file, which is renamed into place,
then its record is written next to it as `<handle>.json`, then its row is inserted and the record file
removed. A row the database did not take (it was away) is inserted again later from the record file, by
this process or by the next one, so that no result is lost while the database is away. The record files
of results made before the database existed are imported the same way at startup. The index is changed
only from the event loop thread; writing and reading file contents may happen in worker threads.
"""

from __future__ import annotations

import contextlib
import errno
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
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO, Literal

import anyio

from .db import Database, DatabaseUnavailable, epoch, utc

logger = logging.getLogger(__name__)

# How many handles of results whose files are gone the startup log names.
MISSING_LOGGED = 10

Kind = Literal["image", "video"]
ExpiredReason = Literal["retention", "evicted", "missing"]

# Handle prefix per kind: img_<10 hex> and vid_<10 hex>.
PREFIXES: dict[Kind, str] = {"image": "img_", "video": "vid_"}
KINDS: dict[str, Kind] = {prefix: kind for kind, prefix in PREFIXES.items()}

# A result's content is named by its handle and its record file by the handle plus ".json"; a file being
# written is named by 16 random hex digits plus ".part". Only names of these forms are ever deleted.
_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")
_PART = re.compile(r"[0-9a-f]{16}\.part")
META_SUFFIX = ".json"

# The key that signs download links, kept with the results so that links work after a restart.
LINK_KEY_FILE = "link-signing.key"
LINK_KEY_BYTES = 32

# How many results list_results answers by default and at most.
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100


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
    # Pixel size of an image; None for a video.
    width: int | None = None
    height: int | None = None
    # What the gateway reported the call cost (None when it did not say).
    cost: Decimal | None = None


@dataclass(frozen=True)
class Provenance:
    """What made a result, kept in its row: the prompt, the job, the cost, the gateway's video id, the tool,
    and the client the call came through (`caller`)."""

    prompt: str | None = None
    job_id: str | None = None
    cost: Decimal | None = None
    gateway_video_id: str | None = None
    tool: str | None = None
    caller: str | None = None


@dataclass(frozen=True)
class ResultRow:
    """A result as list_results shows it, also after its file is gone."""

    handle: str
    kind: Kind
    user_id: str
    chat_id: str | None
    model: str
    prompt: str | None
    created_at: float
    expires_at: float
    expired_at: float | None
    expired_reason: str | None
    size: int
    cost: Decimal | None
    tool: str | None = None
    caller: str | None = None


WRITE_MARGIN_BYTES = 4096


class StoreFullError(Exception):
    """The result is larger than the whole store."""


class StoreDirectoryError(Exception):
    """The store directory cannot be used."""


class StoreWriteError(Exception):
    """A job's input file could not be written. The message is safe to show: it names no path."""

    def __init__(self) -> None:
        super().__init__("The server could not store the input images (the disk may be full).")


class MediaStore:
    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        db: Database,
        ttl_seconds: float,
        max_bytes: int,
        min_free_bytes: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = _open_directory(Path(directory))
        self._db = db
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._min_free_bytes = min_free_bytes
        self._clock = clock
        # In creation order, which is the eviction order.
        self._entries: OrderedDict[str, StoredMedia] = OrderedDict()
        self._last: dict[tuple[Scope, Kind], str] = {}
        self._bytes = 0
        self._key: bytes | None = None
        # Rows not written yet (the database was away): their record files are on disk.
        self._unrecorded: dict[str, tuple[StoredMedia, Provenance]] = {}
        # Rows to mark expired, not written yet: handle -> (reason, time).
        self._marks: dict[str, tuple[ExpiredReason, float]] = {}
        self._flush_lock = anyio.Lock()

    @property
    def size_bytes(self) -> int:
        return self._bytes

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def unwritten(self) -> int:
        """How many rows (new results and expiry marks) wait for the database."""
        return len(self._unrecorded) + len(self._marks)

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

    async def add(
        self,
        scope: Scope,
        temp: Path,
        *,
        kind: Kind = "image",
        mime_type: str,
        model: str,
        width: int | None = None,
        height: int | None = None,
        provenance: Provenance | None = None,
    ) -> StoredMedia:
        """Store the complete file `temp` (from `temp_file`) as a new result: the file moves into place.

        The oldest results are deleted to make room. StoreFullError only when it is larger than the whole
        store (an explicit size cap); the free-space reserve never refuses a result. The result is usable at
        once; its row is written now, or later when the database is away.
        """
        provenance = provenance or Provenance()
        size = os.stat(temp).st_size
        if self._max_bytes and size > self._max_bytes:
            raise StoreFullError(f"{kind} is larger than the result store")
        handle = await self._new_handle(kind)
        self._expire_now()
        while self._entries and self._max_bytes and self._bytes + size > self._max_bytes:
            self._evict_oldest("raise MEDIA_MCP_STORE_MAX_MB")
        self._keep_reserve()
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
            width=width,
            height=height,
            cost=provenance.cost,
        )
        os.rename(temp, entry.path)
        try:
            self._write_record(entry, provenance)
        except BaseException:
            entry.path.unlink(missing_ok=True)
            raise
        self._index(entry)
        self._unrecorded[handle] = (entry, provenance)
        await self.flush()
        return entry

    async def write_input(self, name: str, data: bytes) -> None:
        """Write `data` as the file `name` in the store directory: an input a job keeps until it ends (such as
        the image a video starts from), not a result.

        It makes room exactly as a result does: the oldest results are deleted when the volume is full, and
        to keep the free-space reserve. StoreWriteError when it cannot be written.
        """
        try:
            _open_directory(self._dir)
            self.make_room(len(data))
            temp = _create_exclusive(self._dir)
            try:
                async with await anyio.open_file(temp, "wb", buffering=0) as file:
                    await write_making_room(file, data, self.make_room)
                os.replace(temp, self._dir / name)
            finally:
                temp.unlink(missing_ok=True)
        except (OSError, StoreDirectoryError) as exc:
            logger.error("could not write the job input %s: %s", name, exc)
            raise StoreWriteError from None
        self._keep_reserve()

    def make_room(self, size: int) -> int:
        """Delete the oldest results until the volume has room for a file of `size` bytes, to write it.

        Returns how many results were deleted.
        """
        before = len(self._entries)
        self._expire_now()
        shortfall = size + WRITE_MARGIN_BYTES - shutil.disk_usage(self._dir).free
        while shortfall > 0 and self._entries:
            shortfall -= self._entries[next(iter(self._entries))].size
            self._evict_oldest("the volume has no room for a new result")
        return before - len(self._entries)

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
        self._drop(oldest.handle, "evicted")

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

    async def find(
        self,
        user_id: str | None,
        *,
        kind: Kind | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        before: str | None = None,
    ) -> list[ResultRow]:
        """The results of `user_id` (all chats; None: of every user), newest first, after the result
        `before` when given.

        Results whose rows are not written yet are not listed. DatabaseUnavailable when it is away.
        """
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT handle, kind, user_id, chat_id, model, prompt, created_at, expires_at, expired_at, "
                "expired_reason, size_bytes, cost, tool, caller FROM result "
                "WHERE (%(user)s::text IS NULL OR user_id = %(user)s) "
                "AND (%(kind)s::text IS NULL OR kind = %(kind)s) "
                "AND (%(before)s::text IS NULL OR (created_at, seq) < "
                "(SELECT created_at, seq FROM result WHERE handle = %(before)s "
                "AND (%(user)s::text IS NULL OR user_id = %(user)s))) "
                "ORDER BY created_at DESC, seq DESC LIMIT %(limit)s",
                {"user": user_id, "kind": kind, "before": before, "limit": limit},
            )
            rows = await cursor.fetchall()
        return [
            ResultRow(
                handle=handle,
                kind=row_kind,
                user_id=owner,
                chat_id=chat_id,
                model=model,
                prompt=prompt,
                created_at=created_at.timestamp(),
                expires_at=expires_at.timestamp(),
                expired_at=epoch(expired_at),
                expired_reason=reason,
                size=size,
                cost=cost,
                tool=tool,
                caller=caller,
            )
            for (
                handle,
                row_kind,
                owner,
                chat_id,
                model,
                prompt,
                created_at,
                expires_at,
                expired_at,
                reason,
                size,
                cost,
                tool,
                caller,
            ) in rows
        ]

    async def costs(self, handles: list[str]) -> dict[str, Decimal | None]:
        """What the gateway reported each of these results cost (None: it did not say). A handle without a
        row is left out. DatabaseUnavailable when the database is away."""
        if not handles:
            return {}
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT handle, cost FROM result WHERE handle = ANY(%s)", (handles,)
            )
            return {handle: cost for handle, cost in await cursor.fetchall()}

    async def spend(self) -> list[tuple[str, str, Decimal]]:
        """What the gateway reported all results cost together, per tool and model: (tool, model, total).
        A result whose tool is not known counts under `unknown`. DatabaseUnavailable when it is away."""
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT coalesce(tool, 'unknown'), model, sum(cost) FROM result WHERE cost IS NOT NULL "
                "GROUP BY 1, 2 ORDER BY 1, 2"
            )
            return [(tool, model, total) for tool, model, total in await cursor.fetchall()]

    async def gateway_video_id(self, handle: str) -> str | None:
        """The gateway's id of the video result `handle` (None when it is not known, for example for a result
        imported from before the database). DatabaseUnavailable when the database is away."""
        waiting = self._unrecorded.get(handle)
        if waiting is not None:
            return waiting[1].gateway_video_id
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT gateway_video_id FROM result WHERE handle = %s AND kind = 'video'", (handle,)
            )
            row = await cursor.fetchone()
        return None if row is None else row[0]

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

    async def expire(self) -> None:
        """Delete the files of the results whose time is up, and mark their rows expired."""
        self._expire_now()
        await self.flush()

    def _expire_now(self) -> None:
        now = self._clock()
        for handle, entry in list(self._entries.items()):
            if entry.expires_at <= now:
                self._drop(handle, "retention")

    async def flush(self) -> bool:
        """Write the rows that wait for the database; True when none waits any more."""
        async with self._flush_lock:
            try:
                for handle, (entry, provenance) in list(self._unrecorded.items()):
                    await self._insert(entry, provenance)
                    self._unrecorded.pop(handle, None)
                    self._remove(handle + META_SUFFIX)
                if self._marks:
                    async with self._db.connection() as connection:
                        for handle, (reason, when) in list(self._marks.items()):
                            await connection.execute(
                                "UPDATE result SET expired_at = %s, expired_reason = %s "
                                "WHERE handle = %s AND expired_at IS NULL",
                                (utc(when), reason, handle),
                            )
                            self._marks.pop(handle, None)
            except DatabaseUnavailable:
                logger.warning("%d result rows wait for the database", self.unwritten)
                return False
        return True

    async def _insert(self, entry: StoredMedia, provenance: Provenance) -> None:
        """Insert the row of `entry` unless it is there already."""
        async with self._db.connection() as connection:
            await connection.execute(
                "INSERT INTO result (handle, kind, user_id, chat_id, model, prompt, size_bytes, file_name, "
                "mime_type, width, height, created_at, expires_at, cost, gateway_video_id, job_id, tool, "
                "caller) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (handle) DO NOTHING",
                (
                    entry.handle,
                    entry.kind,
                    entry.scope.user_id,
                    entry.scope.chat_id,
                    entry.model,
                    provenance.prompt,
                    entry.size,
                    entry.path.name,
                    entry.mime_type,
                    entry.width,
                    entry.height,
                    utc(entry.created_at),
                    utc(entry.expires_at),
                    provenance.cost,
                    provenance.gateway_video_id,
                    provenance.job_id,
                    provenance.tool,
                    provenance.caller,
                ),
            )

    def _live(self, handle: str) -> StoredMedia | None:
        entry = self._entries.get(handle)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._drop(handle, "retention")
            return None
        return entry

    def _index(self, entry: StoredMedia) -> None:
        self._entries[entry.handle] = entry
        self._bytes += entry.size
        self._last[entry.scope, entry.kind] = entry.handle

    def _drop(self, handle: str, reason: ExpiredReason) -> None:
        """Forget a result, delete its file and note that its row is to be marked expired."""
        entry = self._entries.pop(handle)
        self._bytes -= entry.size
        if self._last.get((entry.scope, entry.kind)) == handle:
            del self._last[entry.scope, entry.kind]
        self._remove(handle)
        self._marks[handle] = (reason, self._clock())

    async def _new_handle(self, kind: Kind) -> str:
        while True:
            handle = PREFIXES[kind] + secrets.token_hex(5)
            taken = (self._dir / handle).exists() or (self._dir / (handle + META_SUFFIX)).exists()
            if handle in self._entries or handle in self._marks or taken:
                continue
            # A handle is never reused, also not one whose file expired long ago.
            try:
                async with self._db.connection() as connection:
                    cursor = await connection.execute("SELECT 1 FROM result WHERE handle = %s", (handle,))
                    if await cursor.fetchone() is not None:
                        continue
            except DatabaseUnavailable:
                pass  # 40 random bits: a clash is unlikely, and the row is written later anyway
            return handle

    def _write_record(self, entry: StoredMedia, provenance: Provenance) -> None:
        record = {
            "handle": entry.handle,
            "user_id": entry.scope.user_id,
            "chat_id": entry.scope.chat_id,
            "size": entry.size,
            "mime_type": entry.mime_type,
            "model": entry.model,
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
            "width": entry.width,
            "height": entry.height,
            "prompt": provenance.prompt,
            "job_id": provenance.job_id,
            "cost": None if provenance.cost is None else str(provenance.cost),
            "gateway_video_id": provenance.gateway_video_id,
            "tool": provenance.tool,
            "caller": provenance.caller,
        }
        self._write_atomically(self._dir / (entry.handle + META_SUFFIX), json.dumps(record).encode())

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

    async def load(self) -> None:
        """Import the record files, then rebuild the index from the rows whose files are complete.

        Files being written when the earlier process stopped, and content that no live row names, are
        deleted. Rows whose time is up, or whose files are gone, are marked expired. DatabaseUnavailable
        when the database is away.
        """
        now = self._clock()
        names = {path.name for path in self._dir.iterdir()}
        for name in names:
            if _PART.fullmatch(name):
                self._remove(name)  # being written when the earlier process stopped
        await self._import_records(names, now)
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT handle, kind, user_id, chat_id, model, size_bytes, file_name, mime_type, width, "
                "height, created_at, expires_at, cost FROM result WHERE expired_at IS NULL ORDER BY seq"
            )
            rows = await cursor.fetchall()
        live: set[str] = set()
        missing: list[str] = []
        for row in rows:
            entry = _entry_of(self._dir, row)
            # A TTL lowered since the result was made applies to it too.
            entry = replace(entry, expires_at=min(entry.expires_at, entry.created_at + self._ttl))
            if entry.expires_at <= now:
                self._remove(entry.handle)
                self._marks[entry.handle] = ("retention", now)
            elif not _complete(entry):
                missing.append(entry.handle)
                self._remove(entry.handle)
                self._marks[entry.handle] = ("missing", now)
            else:
                self._index(entry)
                live.add(entry.handle)
        if missing:
            # Many at once when the store volume was replaced while the database was kept.
            logger.warning(
                "%d results have no complete file any more and are marked expired: %s%s",
                len(missing),
                ", ".join(missing[:MISSING_LOGGED]),
                ", ..." if len(missing) > MISSING_LOGGED else "",
            )
        # Content that no live row names: an orphan, or the leftover of an expired result.
        for name in names:
            if _HANDLE.fullmatch(name) and name not in live and name not in self._unrecorded:
                self._remove(name)
        # A byte limit lowered since the results were made applies to them too.
        while self._entries and self._max_bytes and self._bytes > self._max_bytes:
            self._evict_oldest("raise MEDIA_MCP_STORE_MAX_MB")
        await self.flush()
        if self._entries:
            logger.info("kept %d results (%d bytes) from before the start", len(self._entries), self._bytes)

    async def _import_records(self, names: set[str], now: float) -> None:
        """Insert the row of every record file that has none: results made before the database existed, and
        results whose rows the database did not take. The record file is removed once its row is written."""
        records: list[tuple[int, StoredMedia, Provenance]] = []
        for name in names:
            if not name.endswith(META_SUFFIX) or not _HANDLE.fullmatch(
                handle := name.removesuffix(META_SUFFIX)
            ):
                continue
            read = self._read_record(handle)
            if read is None:
                self._remove(name, handle)
                continue
            records.append(read)
        imported = 0
        for _, entry, provenance in sorted(records, key=lambda item: (item[0], item[1].created_at)):
            missing = not _complete(entry)
            expired = min(entry.expires_at, entry.created_at + self._ttl) <= now
            await self._insert(entry, provenance)
            if missing or expired:
                self._remove(entry.handle)
                self._marks[entry.handle] = ("missing" if missing else "retention", now)
            self._remove(entry.handle + META_SUFFIX)
            imported += 1
        if imported:
            logger.info("imported %d results from their record files", imported)

    def _read_record(self, handle: str) -> tuple[int, StoredMedia, Provenance] | None:
        """The result `handle` as its record file describes it, or None when the file is unusable."""
        path = self._dir / handle
        try:
            with _open_no_follow(self._dir / (handle + META_SUFFIX)) as file:
                meta = json.loads(file.read(256 * 1024))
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
                width=_optional_whole(meta.get("width")),
                height=_optional_whole(meta.get("height")),
            )
            cost = meta.get("cost")
            provenance = Provenance(
                prompt=_optional_text(meta.get("prompt")),
                job_id=_optional_text(meta.get("job_id")),
                cost=None if cost is None else Decimal(_text(cost)),
                gateway_video_id=_optional_text(meta.get("gateway_video_id")),
                tool=_optional_text(meta.get("tool")),
                caller=_optional_text(meta.get("caller")),
            )
            entry = replace(entry, cost=provenance.cost)
            sequence = _whole(meta.get("sequence", 0))
            matches = meta.get("handle") == handle
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
            logger.warning("deleting unreadable result %s: %s", handle, exc)
            return None
        if not matches:
            logger.warning("deleting result %s: its record names another result", handle)
            return None
        return sequence, entry, provenance


async def write_making_room(file: Any, chunk: bytes, make_room: Callable[[int], int]) -> None:
    """Write all of `chunk` to the async `file`; on a full disk delete old results with `make_room(bytes)` and
    go on from the byte where it stopped."""
    rest = memoryview(chunk)
    while rest:
        try:
            written = await file.write(rest)
        except OSError as exc:
            if exc.errno != errno.ENOSPC or not make_room(len(rest)):
                raise
            continue
        rest = rest[written:]


def _entry_of(directory: Path, row: Any) -> StoredMedia:
    (
        handle,
        kind,
        user_id,
        chat_id,
        model,
        size,
        file_name,
        mime_type,
        width,
        height,
        created,
        expires,
        cost,
    ) = row
    return StoredMedia(
        handle=handle,
        kind=kind,
        scope=Scope(user_id, chat_id),
        path=directory / file_name,
        size=size,
        mime_type=mime_type,
        model=model,
        created_at=created.timestamp(),
        expires_at=expires.timestamp(),
        width=width,
        height=height,
        cost=cost,
    )


def _complete(entry: StoredMedia) -> bool:
    """Whether the result's file is there, a regular file of the recorded size."""
    try:
        info = entry.path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == entry.size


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
