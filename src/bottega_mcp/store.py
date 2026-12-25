"""Bounded store of result images and videos: files on disk, indexed by rows in the database.

Each result is a file in the store directory, readable by the server's user only, named by its handle,
and a row of the table `result` (owner, chat, kind, model, prompt, size, file, type, creation, expiry,
cost, tool, calling client). Memory holds an index of the rows whose files exist, rebuilt from the
database at startup. A result expires after a TTL, and the oldest results are evicted when a configured
byte limit or the free-space reserve would be crossed: their files are deleted and their rows marked
expired, never deleted, so that the history stays. A pinned result is kept past its TTL and never
evicted; its owner can unpin it again, or delete it (its file is deleted and its row marked deleted, also
kept). Pins together never take more than the pin limit (`pin_limit`), which always leaves the room the
largest new result needs, so that pins cannot fill the store; a pin that would cross it is refused.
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
import psycopg

from . import posters
from .db import CLEAR_ROWS, FORGOTTEN, Database, DatabaseUnavailable, epoch, utc

logger = logging.getLogger(__name__)

# How many handles of results whose files are gone the startup log names.
MISSING_LOGGED = 10

Kind = Literal["image", "video"]
ExpiredReason = Literal["retention", "evicted", "missing", "deleted"]

# Handle prefix per kind: img_<10 hex> and vid_<10 hex>.
PREFIXES: dict[Kind, str] = {"image": "img_", "video": "vid_"}
KINDS: dict[str, Kind] = {prefix: kind for kind, prefix in PREFIXES.items()}

# A result's content is named by its handle and its record file by the handle plus ".json"; a file being
# written is named by 16 random hex digits plus ".part". Only names of these forms are ever deleted.
_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")
_PART = re.compile(r"[0-9a-f]{16}\.part")
META_SUFFIX = ".json"
# A video's poster frame is kept beside it, named by its handle plus this, and goes when the video goes.
POSTER_SUFFIX = ".poster.jpg"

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
    # Kept past expires_at and never evicted, until unpinned.
    pinned: bool = False
    # The size of a video's poster frame, kept beside it (0: none).
    poster_size: int = 0

    @property
    def disk_bytes(self) -> int:
        """What the result takes on disk: its file and its poster."""
        return self.size + self.poster_size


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
    """A result as list_results and the gallery show it, also after its file is gone."""

    handle: str
    kind: Kind
    user_id: str
    chat_id: str | None
    model: str
    prompt: str | None
    created_at: float
    expires_at: float
    # When the file was deleted and why (ExpiredReason); None while it is kept.
    expired_at: float | None
    expired_reason: str | None
    size: int
    cost: Decimal | None
    mime_type: str
    width: int | None
    height: int | None
    pinned_at: float | None
    deleted_by: str | None

    # The tool that made it and the client it was called through (None on rows from before).
    tool: str | None = None
    caller: str | None = None

    @property
    def pinned(self) -> bool:
        return self.pinned_at is not None and self.expired_at is None

    @property
    def deleted(self) -> bool:
        return self.expired_reason == "deleted"

    def lapsed(self, now: float) -> bool:
        """Whether the file is gone, or its time is up and the next sweep deletes it."""
        return self.expired_at is not None or (not self.pinned and self.expires_at <= now)


# The place of one result in the order of the results, for paging.
_POSITION = "(SELECT created_at, seq FROM result WHERE handle = {handle}{mine})"

_ROW_COLUMNS = (
    "handle, kind, user_id, chat_id, model, prompt, created_at, expires_at, expired_at, expired_reason, "
    "size_bytes, cost, mime_type, width, height, pinned_at, deleted_by, tool, caller"
)


WRITE_MARGIN_BYTES = 4096


class StoreFullError(Exception):
    """The result is larger than the whole store."""


class StoreDirectoryError(Exception):
    """The store directory cannot be used."""


# The message of the disk error a new result gets when pinned results hold all the room it needs (pins
# taken before the pin limit existed, or under a larger store).
PINNED_FULL = "pinned results hold the room a new result needs; unpin or delete some of them"

# The share of the store's size budget that pins may take when BOTTEGA_MCP_PIN_MAX_MB is not set.
PIN_SHARE = 0.5
# The advisory lock that makes the check of the pin limit and the pin one step for every server on the
# database.
PIN_LOCK_ID = 7_301_552_015
MIB = 1024 * 1024


def largest_result_bytes(max_image_bytes: int, max_video_bytes: int | None) -> int:
    """The most room one new result can need: the largest image, or the largest video with its poster frame
    (None: the server makes no videos), plus the margin a write keeps free."""
    video = 0 if max_video_bytes is None else max_video_bytes + posters.MAX_POSTER_BYTES
    return max(max_image_bytes, video) + WRITE_MARGIN_BYTES


def megabytes(size: int) -> str:
    """A size in MB (MiB), for the pin limit: one decimal below 100 MB, and never a size that is not nothing
    shown as nothing."""
    value = size / MIB
    if size <= 0:
        return "0 MB"
    if value < 0.05:
        return "under 0.1 MB"
    return f"{value:,.1f} MB" if value < 100 else f"{value:,.0f} MB"


@dataclass(frozen=True)
class PinUsage:
    """What the pinned results of every user take on disk, against the pin limit (bytes)."""

    pinned: int
    limit: int
    # What the pinned results of the owner asked for take (None: no owner was asked for).
    own: int | None = None
    # The store's size budget, and the room kept in it for the largest new result (bytes).
    budget: int = 0
    reserved: int = 0

    @property
    def over(self) -> bool:
        """Whether pins take more than the limit (pins taken before the limit, or before it shrank)."""
        return self.pinned > self.limit


def pin_refusal(usage: PinUsage, needed: int) -> str:
    """Why a pin of a result that takes `needed` bytes is refused: the same words on every surface."""
    if usage.limit <= 0:
        return (
            "Not pinned: pinning is off right now because the store has no room to spare beyond what new "
            f"results need. The store's budget is {megabytes(usage.budget)} and {megabytes(usage.reserved)} "
            "of it is kept for the largest new result. Free disk space or raise BOTTEGA_MCP_STORE_MAX_MB."
        )
    if needed > usage.limit:
        return (
            f"Not pinned: this result ({megabytes(needed)}) is larger than the pin limit "
            f"({megabytes(usage.limit)}) and cannot be pinned."
        )
    return (
        f"Not pinned: pins are at their limit. Pinned results take {megabytes(usage.pinned)} of "
        f"{megabytes(usage.limit)}, and this one takes {megabytes(needed)}. Unpin or delete a pinned result "
        "first."
    )


class PinLimitError(Exception):
    """The pin would take pins over the pin limit. The message is safe to show."""

    def __init__(self, usage: PinUsage, needed: int) -> None:
        super().__init__(pin_refusal(usage, needed))
        self.usage = usage
        self.needed = needed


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
        pin_max_bytes: int = 0,
        headroom_bytes: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`pin_max_bytes` is the configured pin limit (0: the default share of the budget), and
        `headroom_bytes` the room pins always leave free: what the largest new result needs
        (`largest_result_bytes`)."""
        self._dir = _open_directory(Path(directory))
        self._db = db
        self._ttl = ttl_seconds
        self._max_bytes = max_bytes
        self._min_free_bytes = min_free_bytes
        self._pin_max_bytes = pin_max_bytes
        self._headroom_bytes = headroom_bytes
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
        # Poster sizes not written to their rows yet: handle -> bytes.
        self._poster_sizes: dict[str, int] = {}
        # The results whose row the database refused: logged in full once.
        self._refused: set[str] = set()
        # Records refused at the start, which have no row to index them: handle -> when their content goes.
        self._held: dict[str, float] = {}
        self._flush_lock = anyio.Lock()
        # Videos whose poster could not be made: logged once, not tried again until a restart.
        self._poster_failed: set[str] = set()

    @property
    def size_bytes(self) -> int:
        return self._bytes

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def unwritten(self) -> int:
        """How many rows (new results, expiry marks and poster sizes) wait for the database."""
        return len(self._unrecorded) + len(self._marks) + len(self._poster_sizes)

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

        The oldest results that are not pinned are deleted to make room. StoreFullError only when it is
        larger than the whole store (an explicit size cap); OSError (no space) when pinned results hold the
        room it needs under that cap, which the pin limit prevents for pins taken under it. The free-space
        reserve never refuses a result. The result is usable at once; its row is written now, or later when
        the database is away.
        """
        provenance = provenance or Provenance()
        size = os.stat(temp).st_size
        if self._max_bytes and size > self._max_bytes:
            raise StoreFullError(f"{kind} is larger than the result store")
        handle = await self._new_handle(kind)
        self._expire_now()
        if self._max_bytes and self._bytes - self._unpinned_bytes() + size > self._max_bytes:
            raise OSError(errno.ENOSPC, f"BOTTEGA_MCP_STORE_MAX_MB: {PINNED_FULL}")
        while self._max_bytes and self._bytes + size > self._max_bytes:
            self._evict_oldest("raise BOTTEGA_MCP_STORE_MAX_MB")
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
        # A cancel must not end a call whose result is already kept: the caller would count its cost twice.
        with anyio.CancelScope(shield=True):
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
        """Delete the oldest results that are not pinned until the volume has room for a file of `size`
        bytes, to write it.

        Returns how many results were deleted.
        """
        before = len(self._entries)
        self._expire_now()
        shortfall = size + WRITE_MARGIN_BYTES - shutil.disk_usage(self._dir).free
        if shortfall > self._unpinned_bytes():
            if any(entry.pinned for entry in self._entries.values()):
                logger.warning("the volume has no room for a new result: %s", PINNED_FULL)
            return before - len(self._entries)
        while shortfall > 0:
            oldest = self._oldest_unpinned()
            if oldest is None:
                break
            shortfall -= oldest.disk_bytes
            self._evict_oldest("the volume has no room for a new result")
        return before - len(self._entries)

    def _keep_reserve(self) -> None:
        """Delete the oldest results that are not pinned to bring free space (it already counts the new
        file) up to the reserve.

        When the reserve is out of reach even with every result that is not pinned deleted, nothing more is
        deleted. The new result is kept either way.
        """
        if not self._min_free_bytes:
            return
        free = shutil.disk_usage(self._dir).free
        shortfall = self._min_free_bytes - free
        if shortfall > self._unpinned_bytes():
            logger.warning(
                "free space %d bytes is below BOTTEGA_MCP_STORE_MIN_FREE_MB (%d bytes) and deleting results "
                "that are not pinned cannot restore it",
                free,
                self._min_free_bytes,
            )
            return
        while shortfall > 0:
            oldest = self._oldest_unpinned()
            if oldest is None:
                break
            shortfall -= oldest.disk_bytes
            self._evict_oldest("lower BOTTEGA_MCP_STORE_MIN_FREE_MB")

    def _unpinned_bytes(self) -> int:
        return sum(entry.disk_bytes for entry in self._entries.values() if not entry.pinned)

    def _oldest_unpinned(self, keep: str | None = None) -> StoredMedia | None:
        return next(
            (entry for entry in self._entries.values() if not entry.pinned and entry.handle != keep), None
        )

    def _evict_oldest(self, hint: str, *, keep: str | None = None) -> bool:
        """Delete the oldest result that is not pinned (other than `keep`); False when there is none."""
        oldest = self._oldest_unpinned(keep)
        if oldest is None:
            return False
        logger.warning(
            "result store is full: deleting %s with %d seconds of retention left; %s",
            oldest.handle,
            max(0, round(oldest.expires_at - self._clock())),
            hint,
        )
        self._drop(oldest.handle, "evicted")
        return True

    # --- reading ---------------------------------------------------------------------------------------

    def get(self, scope: Scope, handle: str) -> StoredMedia | None:
        """The result behind `handle`, only when it belongs to `scope`."""
        entry = self._live(handle)
        if entry is None or entry.scope != scope:
            return None
        return entry

    def last(self, scope: Scope, kind: Kind = "image") -> StoredMedia | None:
        """The most recent result of this kind in `scope`."""
        while (handle := self._last.get((scope, kind))) is not None:
            entry = self.get(scope, handle)
            if entry is not None:
                return entry
            # Its time was up: `get` dropped it, and the one before it is the last now.
        return None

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

    def owned(self, owner: str | None, handle: str) -> StoredMedia | None:
        """The result behind `handle`, only when it belongs to `owner` (in any chat; None: any user)."""
        entry = self._live(handle)
        if entry is None or (owner is not None and entry.scope.user_id != owner):
            return None
        return entry

    async def find(
        self,
        owner: str | None,
        *,
        kind: Kind | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        before: str | None = None,
        after: str | None = None,
        model: str | None = None,
        models: tuple[str, ...] | None = None,
        kept: bool = False,
        tool: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> list[ResultRow]:
        """The results of `owner` (all chats; None: every user's, for an admin), newest first.

        `models` keeps the results of any of those models; `kept` only those whose file is still kept (not
        deleted, and pinned or not yet lapsed).

        `before` lists those older than that result, `after` those newer (the page before). `model` and
        `tool` keep the results of that model or tool, `since` and `until` those made in [since, until).
        Results whose rows are not written yet are not listed. DatabaseUnavailable when it is away.
        """
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        values = {
            "owner": owner,
            "kind": kind,
            "before": before,
            "after": after,
            "limit": limit,
            "model": model,
            "models": None if models is None else list(models),
            "now": utc(self._clock()),
            "tool": tool,
            "since": None if since is None else utc(since),
            "until": None if until is None else utc(until),
        }
        mine = "" if owner is None else " AND user_id = %(owner)s"
        where = "TRUE" + mine
        if kind is not None:
            where += " AND kind = %(kind)s"
        if model is not None:
            where += " AND model = %(model)s"
        if models is not None:
            where += " AND model = ANY(%(models)s)"
        if kept:
            where += " AND expired_at IS NULL AND (pinned_at IS NOT NULL OR expires_at > %(now)s)"
        if tool is not None:
            where += " AND tool = %(tool)s"
        if since is not None:
            where += " AND created_at >= %(since)s"
        if until is not None:
            where += " AND created_at < %(until)s"
        # A handle of another owner (or none) matches no row, so the page is empty.
        if before is not None:
            where += " AND (created_at, seq) < " + _POSITION.format(handle="%(before)s", mine=mine)
        if after is not None:
            where += " AND (created_at, seq) > " + _POSITION.format(handle="%(after)s", mine=mine)
        order = "ASC" if after is not None and before is None else "DESC"
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_ROW_COLUMNS} FROM result WHERE {where} "  # noqa: S608 - constant fragments
                f"ORDER BY created_at {order}, seq {order} LIMIT %(limit)s",
                values,
            )
            rows = [_row_of(row) for row in await cursor.fetchall()]
        return rows[::-1] if order == "ASC" else rows

    async def row(self, owner: str | None, handle: str) -> ResultRow | None:
        """The row of the result `handle` when it belongs to `owner` (None: any user). DatabaseUnavailable
        when the database is away."""
        mine = "" if owner is None else " AND user_id = %(owner)s"
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_ROW_COLUMNS} FROM result WHERE handle = %(handle)s{mine}",  # noqa: S608
                {"handle": handle, "owner": owner},
            )
            row = await cursor.fetchone()
        return None if row is None else _row_of(row)

    # --- posters ---------------------------------------------------------------------------------------

    async def poster(self, entry: StoredMedia) -> bytes | None:
        """The poster frame (a small JPEG) of the video `entry`: kept beside it, taken on first use for a
        video that has none. None when no frame can be taken; that is logged once per video."""
        path = self._dir / (entry.handle + POSTER_SUFFIX)
        try:
            with _open_no_follow(path) as file:
                return file.read()
        except FileNotFoundError:
            pass
        except OSError as exc:
            return self._poster_lost(entry.handle, exc, None)
        if entry.handle in self._poster_failed:
            return None
        try:
            data = await posters.extract(entry.path)
        except posters.PosterError as exc:
            return self._poster_lost(entry.handle, exc, None)
        current = self._entries.get(entry.handle)
        if current is not None:  # not deleted or evicted while the frame was taken
            if not self._room_for_poster(current, len(data)):
                return self._poster_lost(
                    entry.handle, OSError(errno.ENOSPC, f"BOTTEGA_MCP_STORE_MAX_MB: {PINNED_FULL}"), data
                )
            try:
                self._write_atomically(path, data)
            except OSError as exc:
                return self._poster_lost(entry.handle, exc, data)
            self._count_poster(current, len(data))
            await self.flush()
        return data

    def _room_for_poster(self, entry: StoredMedia, size: int) -> bool:
        """Delete the oldest results that are not pinned, other than `entry`, until its poster of `size` bytes
        fits under the size cap; False when it cannot fit (it is then served without being kept). The poster
        of a pinned video counts toward the pin limit too: it is kept only when the pins stay within it."""
        if entry.pinned:
            pinned = sum(other.disk_bytes for other in self._entries.values() if other.pinned)
            if pinned - entry.poster_size + size > self.pin_limit():
                return False
        while self._max_bytes and self._bytes - entry.poster_size + size > self._max_bytes:
            if not self._evict_oldest("raise BOTTEGA_MCP_STORE_MAX_MB", keep=entry.handle):
                return False
        return True

    def _count_poster(self, entry: StoredMedia, size: int) -> None:
        """Count the poster of `entry` (`size` bytes) in its disk use, and note that its row is to say so."""
        self._entries[entry.handle] = replace(entry, poster_size=size)
        self._bytes += size - entry.poster_size
        self._poster_sizes[entry.handle] = size

    def _poster_lost(self, handle: str, error: Exception, data: bytes | None) -> bytes | None:
        """Note, once per video, that its poster could not be made or kept; `data` is returned as it is."""
        if handle not in self._poster_failed:
            self._poster_failed.add(handle)
            logger.warning("no poster for %s: %s", handle, error)
        return data

    # --- pins and deletes ------------------------------------------------------------------------------

    async def pin(self, owner: str | None, handle: str, *, by: str) -> StoredMedia | None:
        """Keep the result `handle` of `owner` (None: any user) past its expiry and out of eviction, until
        it is unpinned. `by` is who pins it. A result that is pinned already stays pinned.

        None when it is not kept (expired, deleted, another user's). PinLimitError when pins would take more
        than the pin limit with it. DatabaseUnavailable when the pin cannot be written. Either way nothing
        changed.
        """
        return await self._set_pin(owner, handle, by=by, pinned=True)

    async def unpin(self, owner: str | None, handle: str, *, by: str) -> StoredMedia | None:
        """Return the result `handle` of `owner` to its original expiry: when that is past, the next sweep
        deletes it. None when it is not kept. DatabaseUnavailable when it cannot be written."""
        return await self._set_pin(owner, handle, by=by, pinned=False)

    async def _set_pin(self, owner: str | None, handle: str, *, by: str, pinned: bool) -> StoredMedia | None:
        entry = self.owned(owner, handle)
        if entry is None:
            return None
        if entry.pinned == pinned:
            return entry
        await self._recorded(handle)
        entry = self.owned(owner, handle)
        if entry is None:
            return None
        if entry.pinned == pinned:
            return entry
        changed: StoredMedia | None = None
        try:
            async with self._db.connection() as connection, connection.transaction():
                current = self._entries.get(handle)
                if current is None or current.pinned == pinned:  # gone, or changed by another call, meanwhile
                    return current
                entry = current
                if pinned:
                    # The check and the pin are one transaction under a lock that every pin takes, so that
                    # pins made at the same time (by any server on the database) never cross the limit
                    # together.
                    await connection.execute("SELECT pg_advisory_xact_lock(%s)", (PIN_LOCK_ID,))
                    usage = await self._pin_usage(connection, others_than=handle)
                    current = self._entries.get(handle)
                    if current is None or current.pinned:  # evicted, or pinned by another call, meanwhile
                        return current
                    entry = current
                    if usage.pinned + entry.disk_bytes > usage.limit:
                        raise PinLimitError(usage, entry.disk_bytes)
                # Changed in memory before the row, so that nothing evicts it while the row is written.
                self._entries[handle] = changed = replace(entry, pinned=pinned)
                cursor = await connection.execute(
                    "UPDATE result SET pinned_at = %s, pinned_by = %s "
                    "WHERE handle = %s AND user_id = %s AND expired_at IS NULL RETURNING handle",
                    (
                        utc(self._clock()) if pinned else None,
                        by if pinned else None,
                        handle,
                        entry.scope.user_id,
                    ),
                )
                written = await cursor.fetchone() is not None
        except BaseException:
            if changed is not None and self._entries.get(handle) == changed:
                self._entries[handle] = entry
            raise
        if not written:  # marked expired meanwhile
            if self._entries.get(handle) == changed:
                self._forget(handle)
            return None
        logger.info("%s %s", "pinned" if pinned else "unpinned", handle)
        return changed

    def pin_limit(self) -> int:
        """How many bytes the pinned results of every user may take on disk together, now.

        `BOTTEGA_MCP_PIN_MAX_MB`, or else PIN_SHARE of the store's budget: the size cap, or without a cap the
        room the store can use now (its results plus the free space, less the free-space reserve). Either way
        at most the budget less the room the largest new result needs, so that pins never take that room.
        Without a cap it follows the free space, so it shrinks as the volume fills.
        """
        return self._pin_limit_of(self._pin_budget())

    def _pin_budget(self) -> int:
        if self._max_bytes:
            return self._max_bytes
        try:
            free = shutil.disk_usage(self._dir).free
        except OSError as exc:
            logger.warning("cannot read the free space of the store volume: %s", exc)
            free = 0
        return self._bytes + free - self._min_free_bytes

    def _pin_limit_of(self, budget: int) -> int:
        share = self._pin_max_bytes or int(budget * PIN_SHARE)
        return max(0, min(share, budget - self._headroom_bytes))

    async def pin_usage(self, owner: str | None = None) -> PinUsage:
        """What the pinned results of every user take against the pin limit, and those of `owner` when one is
        given. DatabaseUnavailable when the database is away."""
        async with self._db.connection() as connection:
            return await self._pin_usage(connection, owner=owner)

    async def _pin_usage(
        self, connection: Any, *, owner: str | None = None, others_than: str | None = None
    ) -> PinUsage:
        """The pin usage from the rows; `others_than` leaves that result out of the pinned bytes."""
        cursor = await connection.execute(
            "SELECT coalesce(sum(size_bytes + poster_bytes) "
            "FILTER (WHERE handle IS DISTINCT FROM %(others_than)s), 0)::bigint, "
            "coalesce(sum(size_bytes + poster_bytes) FILTER (WHERE user_id = %(owner)s), 0)::bigint "
            "FROM result WHERE pinned_at IS NOT NULL AND expired_at IS NULL",
            {"others_than": others_than, "owner": owner},
        )
        pinned, own = await cursor.fetchone()
        budget = self._pin_budget()
        return PinUsage(
            pinned=pinned,
            limit=self._pin_limit_of(budget),
            own=None if owner is None else own,
            budget=budget,
            reserved=self._headroom_bytes,
        )

    async def delete(self, owner: str | None, handle: str, *, by: str) -> StoredMedia | None:
        """Delete the file of the result `handle` of `owner` (None: any user), also a pinned one, and mark its
        row deleted by `by`; the row stays for the history, without its prompt. The job that made it,
        and the refused job that one repeated, lose their prompt and the notes and errors that may quote it.
        None when it is not kept. DatabaseUnavailable when the row cannot be written, and then nothing is
        deleted."""
        entry = self.owned(owner, handle)
        if entry is None:
            return None
        await self._recorded(handle)
        async with self._db.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "UPDATE result SET expired_at = %s, expired_reason = 'deleted', deleted_by = %s, "
                "pinned_at = NULL, pinned_by = NULL, prompt = NULL "
                "WHERE handle = %s AND user_id = %s AND expired_at IS NULL RETURNING job_id",
                (utc(self._clock()), by, handle, entry.scope.user_id),
            )
            row = await cursor.fetchone()
            written = row is not None
            if row is not None and row[0] is not None:
                await connection.execute(
                    "UPDATE job SET arguments = arguments - 'prompt', result_note = NULL, "
                    "primary_error = NULL, error = CASE WHEN error IS NOT NULL THEN %(forgotten)s END "
                    "WHERE id = %(job)s "
                    "OR (user_id = %(user)s "
                    "AND id = (SELECT arguments->>'retry_of' FROM job WHERE id = %(job)s))",
                    {"job": row[0], "user": entry.scope.user_id, "forgotten": FORGOTTEN},
                )
        if handle in self._entries:
            self._forget(handle)
        if not written:  # evicted or expired meanwhile
            return None
        logger.info("deleted %s", handle)
        return entry

    async def forget_prompts(self, before: float) -> int:
        """Clear the prompts of the results whose files have been gone since before `before` (Unix time);
        the rows stay. Returns how many. DatabaseUnavailable when the database is away."""
        cleared = 0
        while True:
            async with self._db.connection() as connection:
                cursor = await connection.execute(
                    "UPDATE result SET prompt = NULL WHERE handle IN (SELECT handle FROM result "
                    "WHERE prompt IS NOT NULL AND expired_at < %s LIMIT %s)",
                    (utc(before), CLEAR_ROWS),
                )
            cleared += cursor.rowcount
            if cursor.rowcount < CLEAR_ROWS:
                return cleared

    async def _recorded(self, handle: str) -> None:
        """Write the result's row if it still waits for the database; DatabaseUnavailable when it cannot."""
        if handle in self._unrecorded:
            await self.flush()
            if handle in self._unrecorded:
                raise DatabaseUnavailable()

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
        """What the gateway reported all calls cost together, per tool and model: (tool, model, total): those
        of the results, and those that gave no result to keep. A result whose tool is not known counts under
        `unknown`. DatabaseUnavailable when it is away."""
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT coalesce(tool, 'unknown'), model, sum(cost) FROM ("
                "SELECT tool, model, cost FROM result WHERE cost IS NOT NULL "
                "UNION ALL SELECT tool, model, cost FROM unkept_spend) AS spent "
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
            if entry.expires_at <= now and not entry.pinned:
                self._drop(handle, "retention")
        for handle, expires_at in list(self._held.items()):
            if expires_at <= now:
                # The record stays: its row is written once the database takes it.
                del self._held[handle]
                self._remove(handle)

    async def flush(self) -> bool:
        """Write the rows that wait for the database; False when it is away. A row the database refuses keeps
        waiting (its record file stays), and the others are written."""
        async with self._flush_lock:
            try:
                for handle, (entry, provenance) in list(self._unrecorded.items()):
                    try:
                        await self._insert(entry, provenance)
                    except psycopg.Error as exc:
                        self._refuse(handle, exc)
                        continue
                    self._refused.discard(handle)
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
                if self._poster_sizes:
                    async with self._db.connection() as connection:
                        for handle, size in list(self._poster_sizes.items()):
                            await connection.execute(
                                "UPDATE result SET poster_bytes = %s WHERE handle = %s", (size, handle)
                            )
                            if self._poster_sizes.get(handle) == size:
                                del self._poster_sizes[handle]
            except DatabaseUnavailable:
                logger.warning("%d result rows wait for the database", self.unwritten)
                return False
        return True

    def _refuse(self, handle: str, exc: psycopg.Error) -> None:
        first = handle not in self._refused
        self._refused.add(handle)
        logger.error("the database refuses the row of %s", handle, exc_info=exc if first else None)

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
        if entry.expires_at <= self._clock() and not entry.pinned:
            self._drop(handle, "retention")
            return None
        return entry

    def _index(self, entry: StoredMedia) -> None:
        self._entries[entry.handle] = entry
        self._bytes += entry.disk_bytes
        self._last[entry.scope, entry.kind] = entry.handle

    def _drop(self, handle: str, reason: ExpiredReason) -> None:
        """Forget a result, delete its file and note that its row is to be marked expired."""
        self._forget(handle)
        self._marks[handle] = (reason, self._clock())

    def _forget(self, handle: str) -> None:
        """Forget a result and delete its file."""
        entry = self._entries.pop(handle)
        self._bytes -= entry.disk_bytes
        self._poster_sizes.pop(handle, None)
        if self._last.get((entry.scope, entry.kind)) == handle:
            del self._last[entry.scope, entry.kind]
            for other in reversed(self._entries.values()):
                if (other.scope, other.kind) == (entry.scope, entry.kind):
                    self._last[entry.scope, entry.kind] = other.handle
                    break
        self._poster_failed.discard(handle)
        self._remove(handle)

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
            for victim in (name, name + POSTER_SUFFIX) if _HANDLE.fullmatch(name) else (name,):
                try:
                    (self._dir / victim).unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("could not delete %s: %s", victim, exc)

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
                "height, created_at, expires_at, cost, pinned_at, poster_bytes FROM result "
                "WHERE expired_at IS NULL ORDER BY seq"
            )
            rows = await cursor.fetchall()
        live: set[str] = set()
        missing: list[str] = []
        for row in rows:
            entry = _entry_of(self._dir, row)
            # A TTL lowered since the result was made applies to it too.
            entry = replace(entry, expires_at=min(entry.expires_at, entry.created_at + self._ttl))
            if entry.expires_at <= now and not entry.pinned:
                self._remove(entry.handle)
                self._marks[entry.handle] = ("retention", now)
            elif not _complete(entry):
                missing.append(entry.handle)
                self._remove(entry.handle)
                self._marks[entry.handle] = ("missing", now)
            else:
                # The poster as it is on disk (made, or lost, while the row was not told).
                poster_size = self._poster_size(entry.handle)
                if poster_size != entry.poster_size:
                    self._poster_sizes[entry.handle] = poster_size
                self._index(replace(entry, poster_size=poster_size))
                live.add(entry.handle)
        if missing:
            # Many at once when the store volume was replaced while the database was kept.
            logger.warning(
                "%d results have no complete file any more and are marked expired: %s%s",
                len(missing),
                ", ".join(missing[:MISSING_LOGGED]),
                ", ..." if len(missing) > MISSING_LOGGED else "",
            )
        # A row the database does have rules its content (pins, expiry), whatever became of the record.
        for handle in live:
            self._held.pop(handle, None)
        self._expire_now()
        # Content that no live row names: an orphan, or the leftover of an expired result.
        for name in names:
            owner = name.removesuffix(POSTER_SUFFIX)
            if _HANDLE.fullmatch(owner) and owner not in {*live, *self._unrecorded, *self._held}:
                self._remove(name)
        # A byte limit lowered since the results were made applies to them too (pins stay).
        while self._max_bytes and self._bytes > self._max_bytes:
            if not self._evict_oldest("raise BOTTEGA_MCP_STORE_MAX_MB"):
                logger.warning("BOTTEGA_MCP_STORE_MAX_MB: %s", PINNED_FULL)
                break
        await self.flush()
        if self._entries:
            logger.info("kept %d results (%d bytes) from before the start", len(self._entries), self._bytes)
        # Pins are never undone for the limit: those over it stay, and new pins wait until they are below it.
        usage = await self.pin_usage()
        if usage.limit <= 0:
            logger.warning(
                "pinning is off: the store's budget of %s leaves no room beyond the %s kept for a new "
                "result; free disk space or raise BOTTEGA_MCP_STORE_MAX_MB",
                megabytes(usage.budget),
                megabytes(usage.reserved),
            )
        if usage.over:
            logger.warning(
                "pinned results take %s, more than the pin limit of %s: they are kept, and new pins are "
                "refused until pinned results are unpinned or deleted",
                megabytes(usage.pinned),
                megabytes(usage.limit),
            )

    def _poster_size(self, handle: str) -> int:
        """The size of the poster file of `handle` on disk (0: none)."""
        try:
            info = (self._dir / (handle + POSTER_SUFFIX)).lstat()
        except OSError:
            return 0
        return info.st_size if stat.S_ISREG(info.st_mode) else 0

    async def _import_records(self, names: set[str], now: float) -> None:
        """Insert the row of every record file that has none: results made before the database existed, and
        results whose rows the database did not take. The record file is removed once its row is written; one
        the database refuses stays for the next start, its content until the result's time is up."""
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
            expires_at = min(entry.expires_at, entry.created_at + self._ttl)
            expired = expires_at <= now
            try:
                await self._insert(entry, provenance)
            except psycopg.Error as exc:
                self._refuse(entry.handle, exc)
                self._held[entry.handle] = expires_at
                continue
            if missing or expired:
                self._remove(entry.handle)
                self._marks[entry.handle] = ("retention" if expired else "missing", now)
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
        pinned_at,
        poster_bytes,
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
        pinned=pinned_at is not None,
        poster_size=poster_bytes,
    )


def _row_of(row: Any) -> ResultRow:
    (
        handle,
        kind,
        user_id,
        chat_id,
        model,
        prompt,
        created_at,
        expires_at,
        expired_at,
        reason,
        size,
        cost,
        mime_type,
        width,
        height,
        pinned_at,
        deleted_by,
        tool,
        caller,
    ) = row
    return ResultRow(
        handle=handle,
        kind=kind,
        user_id=user_id,
        chat_id=chat_id,
        model=model,
        prompt=prompt,
        created_at=created_at.timestamp(),
        expires_at=expires_at.timestamp(),
        expired_at=epoch(expired_at),
        expired_reason=reason,
        size=size,
        cost=cost,
        mime_type=mime_type,
        width=width,
        height=height,
        pinned_at=epoch(pinned_at),
        deleted_by=deleted_by,
        tool=tool,
        caller=caller,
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
