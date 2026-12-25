"""The result store: files in a directory, indexed by rows of the database (a disposable schema)."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import anyio
import psycopg
import pytest

from bottega_mcp import posters
from bottega_mcp import store as store_module
from bottega_mcp.db import Database, DatabaseUnavailable
from bottega_mcp.store import (
    MIB,
    POSTER_SUFFIX,
    MediaStore,
    PinLimitError,
    PinUsage,
    Provenance,
    Scope,
    StoreDirectoryError,
    StoreFullError,
    largest_result_bytes,
    megabytes,
    pin_refusal,
)

pytestmark = pytest.mark.anyio

ALICE = Scope("alice", "chat-1")
BOB = Scope("bob")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
async def db(database_url: str) -> AsyncIterator[Database]:
    database = Database(database_url)
    await database.open()
    yield database
    await database.close()


async def new_store(
    directory: Path,
    db: Database,
    *,
    max_bytes: int = 1000,
    min_free_bytes: int = 0,
    ttl: float = 60,
    clock: Clock | None = None,
    pin_max_bytes: int = 0,
    headroom_bytes: int = 0,
) -> MediaStore:
    """The store as a process sees it after its start."""
    store = MediaStore(
        directory,
        db=db,
        ttl_seconds=ttl,
        max_bytes=max_bytes,
        min_free_bytes=min_free_bytes,
        clock=clock or Clock(),
        pin_max_bytes=pin_max_bytes,
        headroom_bytes=headroom_bytes,
    )
    await store.load()
    return store


async def put(store: MediaStore, scope: Scope, size: int = 10, *, fill: bytes = b"x", **provenance):
    with store.temp_file() as temp:
        temp.write_bytes(fill * size)
        return await store.add(
            scope,
            temp,
            mime_type="image/png",
            width=1,
            height=1,
            model="m",
            provenance=Provenance(**provenance),
        )


async def put_video(store: MediaStore, scope: Scope, size: int = 10):
    with store.temp_file() as temp:
        temp.write_bytes(b"v" * size)
        return await store.add(scope, temp, kind="video", mime_type="video/mp4", model="m")


def files(directory: Path) -> set[str]:
    return {path.name for path in directory.iterdir()}


def stored(*entries) -> set[str]:
    """The files of these results: their content (their rows are in the database)."""
    return {entry.handle for entry in entries}


async def rows(db: Database) -> dict[str, dict]:
    async with db.connection() as connection:
        connection.row_factory = psycopg.rows.dict_row
        cursor = await connection.execute("SELECT * FROM result ORDER BY seq")
        found = {row["handle"]: row for row in await cursor.fetchall()}
        connection.row_factory = psycopg.rows.tuple_row
    return found


async def expired(db: Database) -> dict[str, str]:
    """The handles of the rows marked expired, with the reason."""
    return {handle: row["expired_reason"] for handle, row in (await rows(db)).items() if row["expired_at"]}


# --- files and rows ------------------------------------------------------------------------------------


async def test_a_result_is_an_owner_only_file_and_a_row(directory, db):
    store = await new_store(directory, db)
    image = await put(store, ALICE, 10, fill=b"a", prompt="a red fox", job_id="job_x", cost=Decimal("0.04"))
    assert image.path == directory / image.handle
    assert files(directory) == stored(image)
    for name in files(directory):
        assert stat.S_IMODE((directory / name).stat().st_mode) == 0o600
    assert image.size == 10
    assert store.read(image) == b"a" * 10
    with store.open(image) as file:
        assert file.read(3) == b"aaa"
    row = (await rows(db))[image.handle]
    assert row["user_id"] == "alice"
    assert row["chat_id"] == "chat-1"
    assert row["kind"] == "image"
    assert row["model"] == "m"
    assert row["prompt"] == "a red fox"
    assert row["size_bytes"] == 10
    assert row["file_name"] == image.handle
    assert row["mime_type"] == "image/png"
    assert row["cost"] == Decimal("0.04")
    assert row["job_id"] == "job_x"
    assert row["created_at"].timestamp() == image.created_at
    assert row["expires_at"].timestamp() == image.expires_at
    assert row["expired_at"] is None


async def test_the_directory_is_created_owner_only(directory, db):
    await new_store(directory, db)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


async def test_a_file_that_is_not_added_is_deleted(directory, db):
    store = await new_store(directory, db)
    with store.temp_file() as temp:
        temp.write_bytes(b"partial")
        assert stat.S_IMODE(temp.stat().st_mode) == 0o600
        assert files(directory) == {temp.name}
    assert files(directory) == set()
    with pytest.raises(RuntimeError), store.temp_file() as temp:
        raise RuntimeError("download failed")
    assert files(directory) == set()
    assert len(store) == 0


async def test_a_result_is_only_visible_once_complete(directory, db):
    store = await new_store(directory, db)
    with store.temp_file() as temp:
        temp.write_bytes(b"half")
        # a file being written has no handle, so nothing can find it
        assert len(store) == 0
        image = await store.add(ALICE, temp, mime_type="image/png", model="m")
        assert not temp.exists()
    assert store.read(image) == b"half"


async def test_reading_a_deleted_result_fails_cleanly(directory, db):
    store = await new_store(directory, db)
    image = await put(store, ALICE)
    image.path.unlink()
    with pytest.raises(FileNotFoundError):
        store.read(image)


async def test_an_open_file_stays_readable_after_eviction(directory, db):
    store = await new_store(directory, db, max_bytes=100)
    first = await put(store, ALICE, 60, fill=b"1")
    with store.open(first) as file:
        await put(store, BOB, 60)
        assert not first.path.exists()
        assert file.read() == b"1" * 60


# --- expiry and eviction: files go, rows stay ------------------------------------------------------------


async def test_entries_expire_after_the_ttl_and_keep_their_rows(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    image = await put(store, ALICE)
    clock.now += 59
    assert store.get(ALICE, image.handle) == image
    assert store.last(ALICE) == image
    clock.now += 2
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    assert not image.path.exists()
    bob = await put(store, BOB)
    assert len(store) == 1
    assert store.size_bytes == 10
    assert files(directory) == stored(bob)
    assert await expired(db) == {image.handle: "retention"}
    assert set(await rows(db)) == {image.handle, bob.handle}


async def test_expire_deletes_expired_files_without_any_other_call(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    old = await put(store, ALICE)
    clock.now += 30
    young = await put(store, BOB)
    clock.now += 31
    await store.expire()
    assert files(directory) == stored(young)
    assert not old.path.exists()
    assert store.size_bytes == 10
    assert await expired(db) == {old.handle: "retention"}


async def test_oldest_entries_are_evicted_to_stay_within_the_byte_limit(directory, db, caplog):
    store = await new_store(directory, db, max_bytes=100)
    first = await put(store, ALICE, 40)
    second = await put(store, BOB, 40)
    third = await put(store, ALICE, 40)
    assert store.size_bytes == 80
    assert store.get(ALICE, first.handle) is None
    assert not first.path.exists()
    assert store.get(BOB, second.handle) == second
    assert store.last(ALICE) == third
    assert files(directory) == stored(second, third)
    assert await expired(db) == {first.handle: "evicted"}
    # one warning per result deleted before its time
    assert [r.levelname for r in caplog.records if first.handle in r.getMessage()] == ["WARNING"]


async def test_evicting_a_result_that_has_not_expired_logs_a_warning(directory, db, caplog):
    clock = Clock()
    store = await new_store(directory, db, max_bytes=100, clock=clock)
    first = await put(store, ALICE, 60)
    clock.now += 10
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        await put(store, ALICE, 60)
    [record] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert first.handle in record.getMessage()
    assert "50 seconds" in record.getMessage()


def stub_free(monkeypatch, store, free):
    monkeypatch.setattr(
        "bottega_mcp.store.shutil.disk_usage", lambda _: type("Usage", (), {"free": free(store)})()
    )


async def test_free_space_reserve_evicts_oldest_results_just_enough(directory, db, monkeypatch, caplog):
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=50)
    first = await put(store, ALICE, 60)
    second = await put(store, ALICE, 60)
    # Free space is 40 until the first result is gone, then 100: one deletion covers the shortfall of 10.
    stub_free(monkeypatch, store, lambda s: 40 if s.get(ALICE, first.handle) else 100)
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        third = await put(store, BOB, 60)
    assert store.get(ALICE, first.handle) is None
    assert store.get(ALICE, second.handle) == second
    assert store.get(BOB, third.handle) == third
    assert first.handle in caplog.text
    assert "BOTTEGA_MCP_STORE_MAX_MB" not in caplog.text
    # The evicted result keeps its row, marked as evicted.
    kept = await rows(db)
    assert kept[first.handle]["expired_reason"] == "evicted"
    assert kept[second.handle]["expired_at"] is None


async def test_unreachable_reserve_with_room_for_the_new_result_deletes_nothing(
    directory, db, monkeypatch, caplog
):
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=10_000_000)
    kept = [await put(store, ALICE, 60), await put(store, BOB, 60)]
    stub_free(monkeypatch, store, lambda s: 1_000_000)
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        new = await put(store, ALICE, 60)
    assert all(store.get(entry.scope, entry.handle) == entry for entry in [*kept, new])
    assert "BOTTEGA_MCP_STORE_MIN_FREE_MB" in caplog.text


async def test_make_room_deletes_the_oldest_results_only_as_far_as_needed(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=0)
    first, second = await put(store, ALICE, 5000), await put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 10_000)
    assert store.make_room(10_000) == 1
    assert store.get(ALICE, first.handle) is None
    assert store.get(ALICE, second.handle) == second
    await store.flush()
    assert (await rows(db))[first.handle]["expired_reason"] == "evicted"


async def test_make_room_deletes_nothing_when_the_file_fits(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=0)
    kept = await put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 1_000_000)
    assert store.make_room(10_000) == 0
    assert store.get(ALICE, kept.handle) == kept


async def test_make_room_deletes_nothing_when_every_result_together_cannot_cover_the_shortfall(
    directory, db, monkeypatch
):
    store = await new_store(directory, db, max_bytes=0)
    kept = await put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 0)
    assert store.make_room(1_000_000) == 0
    assert store.get(ALICE, kept.handle) == kept


async def test_free_space_reserve_of_zero_is_off(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=0)
    first = await put(store, ALICE, 60)
    stub_free(monkeypatch, store, lambda s: 0)
    second = await put(store, ALICE, 60)
    assert store.get(ALICE, first.handle) == first
    assert store.get(ALICE, second.handle) == second


async def test_a_result_larger_than_the_store_is_refused(directory, db):
    store = await new_store(directory, db, max_bytes=100)
    kept = await put(store, BOB, 50)
    with pytest.raises(StoreFullError):
        await put(store, ALICE, 101)
    assert len(store) == 1
    # nothing was evicted for it, and its file is gone
    assert files(directory) == stored(kept)
    assert set(await rows(db)) == {kept.handle}


# --- startup -------------------------------------------------------------------------------------------


async def test_results_of_an_earlier_process_are_kept_until_they_expire(directory, db):
    clock = Clock()
    old = await new_store(directory, db, clock=clock)
    image = await put(old, ALICE, fill=b"i")
    video = await put_video(old, BOB)
    newer = await put(old, ALICE, fill=b"n")
    clock.now += 30
    store = await new_store(directory, db, clock=clock)
    assert store.get(ALICE, image.handle) == image
    assert store.get(BOB, image.handle) is None
    assert store.get_unscoped(video.handle) == video
    assert store.last(ALICE) == newer
    assert store.last(BOB, "video") == video
    assert store.read(image) == b"i" * 10
    assert (len(store), store.size_bytes) == (3, 30)
    # they still expire at the time they were given
    clock.now += 31
    assert store.get(ALICE, image.handle) is None
    await store.expire()
    assert files(directory) == set()
    assert set(await expired(db)) == {image.handle, video.handle, newer.handle}


async def test_the_link_key_is_kept_owner_only_across_a_restart(directory, db):
    key = (await new_store(directory, db)).link_key()
    assert len(key) == 32
    assert stat.S_IMODE((directory / "link-signing.key").stat().st_mode) == 0o600
    assert (await new_store(directory, db)).link_key() == key


async def test_a_damaged_link_key_is_replaced(directory, db):
    store = await new_store(directory, db)
    (directory / "link-signing.key").write_bytes(b"short")
    key = store.link_key()
    assert len(key) == 32
    assert (await new_store(directory, db)).link_key() == key


async def test_expired_missing_and_orphaned_results_are_cleaned_at_startup(directory, db):
    clock = Clock()
    old = await new_store(directory, db, clock=clock)
    gone_in_time = await put(old, ALICE)
    clock.now += 30
    kept = await put_video(old, BOB)
    no_content = await put(old, ALICE)
    no_content.path.unlink()
    wrong_size = await put(old, BOB)
    wrong_size.path.write_bytes(b"other")
    old.link_key()
    orphan = directory / "img_0123456789"
    orphan.write_bytes(b"no row names this")
    with old.temp_file() as temp:
        temp.write_bytes(b"interrupted download")
        foreign = directory / "operator-notes.txt"
        foreign.write_text("not ours")
        clock.now += 31
        store = await new_store(directory, db, clock=clock)
        # only results that are complete and not expired stay; anything that is not ours is left alone
        assert files(directory) == stored(kept) | {"link-signing.key", foreign.name}
    assert store.get(ALICE, gone_in_time.handle) is None
    assert store.get_unscoped(kept.handle) == kept
    assert (len(store), store.size_bytes) == (1, 10)
    # the rows stay, marked with why their files are gone
    assert await expired(db) == {
        gone_in_time.handle: "retention",
        no_content.handle: "missing",
        wrong_size.handle: "missing",
    }


async def test_a_fresh_volume_with_the_same_database_marks_every_file_gone(directory, db, tmp_path):
    clock = Clock()
    old = await new_store(directory, db, clock=clock)
    image = await put(old, ALICE)
    video = await put_video(old, BOB)
    store = await new_store(tmp_path / "fresh", db, clock=clock)
    assert len(store) == 0
    assert store.last(ALICE) is None
    assert await expired(db) == {image.handle: "missing", video.handle: "missing"}
    # and a new result goes on as usual
    assert (await put(store, ALICE)).handle not in (image.handle, video.handle)


async def test_a_lower_ttl_applies_to_kept_results(directory, db):
    clock = Clock()
    image = await put(await new_store(directory, db, clock=clock), ALICE)
    clock.now += 20
    store = await new_store(directory, db, ttl=30, clock=clock)
    assert store.get(ALICE, image.handle) is not None
    clock.now += 11
    assert store.get(ALICE, image.handle) is None
    await new_store(directory, db, ttl=10, clock=clock)
    assert files(directory) == set()


async def test_a_lower_byte_limit_evicts_the_oldest_kept_results(directory, db):
    clock = Clock()
    old = await new_store(directory, db, clock=clock)
    first = await put(old, ALICE, 40)
    clock.now += 1
    second = await put(old, BOB, 40)
    clock.now += 1
    third = await put_video(old, ALICE, 40)
    store = await new_store(directory, db, max_bytes=90, clock=clock)
    assert files(directory) == stored(second, third)
    assert store.get(ALICE, first.handle) is None
    assert store.last(ALICE) is None
    assert store.size_bytes == 80
    assert await expired(db) == {first.handle: "evicted"}


async def test_eviction_after_a_restart_follows_creation_order_when_the_clock_stepped_back(directory, db):
    clock = Clock()
    old = await new_store(directory, db, max_bytes=100, clock=clock)
    first = await put(old, ALICE, 40)
    clock.now -= 10
    second = await put(old, BOB, 40)
    store = await new_store(directory, db, max_bytes=100, clock=clock)
    third = await put(store, ALICE, 40)
    assert store.get(ALICE, first.handle) is None
    assert files(directory) == stored(second, third)


async def test_expire_deletes_a_result_that_is_older_in_time_but_newer_in_creation(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    first = await put(store, ALICE)
    clock.now -= 30
    second = await put(store, BOB)
    clock.now = second.expires_at + 1
    await store.expire()
    assert files(directory) == stored(first)


async def test_the_link_key_file_is_written_back_when_a_result_is_stored(directory, db):
    store = await new_store(directory, db)
    key = store.link_key()
    (directory / "link-signing.key").unlink()
    await put(store, ALICE)
    assert (await new_store(directory, db)).link_key() == key


async def test_a_result_written_after_a_restart_keeps_the_others(directory, db):
    clock = Clock()
    image = await put(await new_store(directory, db, clock=clock), ALICE)
    store = await new_store(directory, db, clock=clock)
    clock.now += 1
    newer = await put(store, ALICE)
    assert store.last(ALICE) == newer
    assert store.get(ALICE, image.handle) == image


# --- the upgrade: results from before the database -----------------------------------------------------


def write_sidecar(directory: Path, name: str, content: bytes, **fields) -> None:
    """A result as the file-only store wrote it: the content, and its record `<handle>.json`."""
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / name).write_bytes(content)
    record = {
        "handle": name,
        "user_id": "alice",
        "chat_id": "chat-1",
        "size": len(content),
        "mime_type": "image/png",
        "model": "old-model",
        "created_at": 1000.0,
        "expires_at": 1060.0,
        "sequence": 1,
        "width": 2,
        "height": 3,
        **fields,
    }
    (directory / f"{name}.json").write_text(json.dumps(record))


async def test_results_of_the_file_only_store_are_imported_once(directory, db):
    clock = Clock()
    write_sidecar(directory, "img_00000000a1", b"first", sequence=1)
    write_sidecar(directory, "vid_00000000b2", b"video", sequence=2, user_id="bob", chat_id=None,
                  mime_type="video/mp4", width=None, height=None)  # fmt: skip
    write_sidecar(directory, "img_00000000c3", b"third", sequence=3)
    store = await new_store(directory, db, clock=clock)
    # the handles resolve as before, in the same scopes, and `last` is the newest
    image = store.get(ALICE, "img_00000000a1")
    assert image is not None
    assert (image.model, image.width, image.height, image.created_at) == ("old-model", 2, 3, 1000.0)
    assert store.get_unscoped("vid_00000000b2").scope == BOB
    assert store.last(ALICE).handle == "img_00000000c3"
    assert store.read(image) == b"first"
    # each has a row (no prompt: the old store did not keep it), and the records are gone
    found = await rows(db)
    assert set(found) == {"img_00000000a1", "vid_00000000b2", "img_00000000c3"}
    assert found["img_00000000a1"]["prompt"] is None
    assert files(directory) == {"img_00000000a1", "vid_00000000b2", "img_00000000c3"}
    # a second start imports nothing again
    again = await new_store(directory, db, clock=clock)
    assert len(again) == 3
    assert len(await rows(db)) == 3


async def test_an_import_never_deletes_a_live_result_and_marks_the_rest(directory, db):
    clock = Clock()
    write_sidecar(directory, "img_00000000a1", b"live", created_at=1000.0, expires_at=1060.0)
    write_sidecar(directory, "img_00000000b2", b"old", created_at=900.0, expires_at=960.0)
    write_sidecar(directory, "img_00000000c3", b"gone")
    (directory / "img_00000000c3").unlink()
    write_sidecar(directory, "img_00000000d4", b"damaged")
    (directory / "img_00000000d4.json").write_text("{")
    write_sidecar(directory, "img_00000000e5", b"copied", handle="img_00000000a1")
    store = await new_store(directory, db, clock=clock)
    assert files(directory) == {"img_00000000a1"}
    assert store.get(ALICE, "img_00000000a1") is not None
    assert await expired(db) == {"img_00000000b2": "retention", "img_00000000c3": "missing"}
    # an unreadable record, or one that names another result, is deleted with its content, as before
    assert "img_00000000d4" not in await rows(db)
    assert "img_00000000e5" not in await rows(db)


async def test_a_handle_imported_or_expired_is_never_given_again(directory, db):
    write_sidecar(directory, "img_00000000a1", b"x", expires_at=500.0)
    store = await new_store(directory, db)
    assert await expired(db) == {"img_00000000a1": "retention"}
    assert store.get_unscoped("img_00000000a1") is None


# --- the database away ---------------------------------------------------------------------------------


class AwayDatabase(Database):
    """A database that does not answer while `away` is set."""

    away = False

    def connection(self, *args, **kwargs):
        if self.away:
            from bottega_mcp.db import DatabaseUnavailable

            raise DatabaseUnavailable()
        return super().connection(*args, **kwargs)


async def test_a_result_made_while_the_database_is_away_is_recorded_later(directory, database_url):
    db = AwayDatabase(database_url)
    await db.open()
    try:
        clock = Clock()
        store = await new_store(directory, db, clock=clock, max_bytes=100)
        first = await put(store, ALICE, 40)
        db.away = True
        image = await put(store, ALICE, 40, prompt="while away")
        evicting = await put(store, BOB, 40)
        # usable at once, and its record waits next to it
        assert store.get(ALICE, image.handle) == image
        assert store.unwritten == 3
        assert (directory / f"{image.handle}.json").exists()
        assert not await store.flush()
        db.away = False
        assert await store.flush()
        assert store.unwritten == 0
        assert not (directory / f"{image.handle}.json").exists()
        found = await rows(db)
        assert found[image.handle]["prompt"] == "while away"
        assert evicting.handle in found
        assert await expired(db) == {first.handle: "evicted"}
    finally:
        await db.close()


async def test_a_result_whose_row_was_never_written_is_recorded_by_the_next_start(directory, database_url):
    db = AwayDatabase(database_url)
    await db.open()
    try:
        store = await new_store(directory, db)
        db.away = True
        image = await put(store, ALICE, prompt="lost row")
        db.away = False
        # the process ends here, before its maintenance wrote the row
        again = await new_store(directory, db)
        assert again.get(ALICE, image.handle) == image
        assert (await rows(db))[image.handle]["prompt"] == "lost row"
        assert files(directory) == stored(image)
    finally:
        await db.close()


# --- list_results --------------------------------------------------------------------------------------


async def test_find_pages_a_users_results_newest_first_also_expired_ones(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    made = []
    for index in range(5):
        clock.now += 1
        made.append(
            await put(store, ALICE if index != 2 else Scope("alice", "other-chat"), prompt=f"p{index}")
        )
    await put(store, BOB)
    clock.now += 100
    await store.expire()
    page = await store.find("alice", limit=2)
    assert [row.handle for row in page] == [made[4].handle, made[3].handle]
    assert all(row.expired_at is not None for row in page)
    page = await store.find("alice", limit=2, before=page[-1].handle)
    assert [row.handle for row in page] == [made[2].handle, made[1].handle]
    assert page[0].chat_id == "other-chat"
    page = await store.find("alice", limit=2, before=page[-1].handle)
    assert [row.handle for row in page] == [made[0].handle]
    assert await store.find("alice", kind="video") == []
    # another user's handle as the cursor finds nothing of it
    assert await store.find("bob", before=made[4].handle) == []


# --- the directory -------------------------------------------------------------------------------------


async def test_the_directory_must_be_absolute(db):
    with pytest.raises(StoreDirectoryError, match="absolute"):
        MediaStore("relative/store", db=db, ttl_seconds=60, max_bytes=100)


async def test_the_directory_must_not_be_a_link_or_a_file(tmp_path, db):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(StoreDirectoryError, match="not a directory"):
        await new_store(link, db)
    plain = tmp_path / "file"
    plain.write_text("x")
    with pytest.raises(StoreDirectoryError):
        await new_store(plain, db)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
async def test_a_directory_that_cannot_be_created_is_reported(tmp_path, db):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        with pytest.raises(StoreDirectoryError, match="locked"):
            await new_store(locked / "store", db)
    finally:
        locked.chmod(0o700)


# --- scoping -------------------------------------------------------------------------------------------


async def test_scope_must_match(directory, db):
    store = await new_store(directory, db, max_bytes=100)
    image = await put(store, ALICE)
    assert store.get(Scope("alice", "chat-2"), image.handle) is None
    assert store.get(Scope("alice"), image.handle) is None
    assert store.get(BOB, image.handle) is None
    assert store.get_unscoped(image.handle) == image


async def test_handles_are_unique_and_opaque(directory, db):
    store = await new_store(directory, db, max_bytes=10_000)
    handles = {(await put(store, ALICE, 1)).handle for _ in range(200)}
    assert len(handles) == 200
    assert all(handle.startswith("img_") for handle in handles)
    assert files(directory) == handles


async def test_videos_get_their_own_handles_and_their_own_last(directory, db):
    store = await new_store(directory, db, max_bytes=10_000)
    image = await put(store, ALICE)
    video = await put_video(store, ALICE)
    assert video.handle.startswith("vid_")
    assert (video.kind, video.width, video.height) == ("video", None, None)
    # `last` of images is still the image: a video never stands in for an image
    assert store.last(ALICE) == image
    assert store.last(ALICE, "video") == video
    assert store.get(ALICE, video.handle) == video
    assert store.get(BOB, video.handle) is None
    assert store.last(BOB, "video") is None


async def test_videos_and_images_share_the_byte_limit(directory, db):
    store = await new_store(directory, db, max_bytes=100)
    image = await put(store, ALICE, 40)
    video = await put_video(store, ALICE, 70)
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    assert store.last(ALICE, "video") == video
    assert store.size_bytes == 70
    assert files(directory) == stored(video)


# --- pins and deletes ----------------------------------------------------------------------------------


async def test_a_pinned_result_outlives_its_ttl_until_it_is_unpinned(directory, db):
    clock = Clock()
    store = await new_store(directory, db, ttl=60, clock=clock)
    kept, lost = await put(store, ALICE), await put(store, ALICE)
    pinned = await store.pin("alice", kept.handle, by="alice")
    assert pinned is not None
    assert pinned.pinned
    assert pinned.expires_at == kept.expires_at
    assert (await rows(db))[kept.handle]["pinned_by"] == "alice"
    clock.now += 1000
    await store.expire()
    assert store.get(ALICE, kept.handle) == pinned
    assert store.get(ALICE, lost.handle) is None
    assert await expired(db) == {lost.handle: "retention"}
    kept_row = await store.row("alice", kept.handle)
    assert kept_row is not None
    assert kept_row.pinned
    assert not kept_row.lapsed(clock.now)
    # unpinned, it has its original expiry again; that has passed, so the next sweep deletes it
    unpinned = await store.unpin("alice", kept.handle, by="alice")
    assert unpinned is not None
    assert not unpinned.pinned
    assert unpinned.expires_at == kept.expires_at
    assert (await rows(db))[kept.handle]["pinned_at"] is None
    await store.expire()
    assert files(directory) == set()
    assert await expired(db) == {lost.handle: "retention", kept.handle: "retention"}


async def test_unpinning_before_the_expiry_keeps_the_result_until_then(directory, db):
    clock = Clock()
    store = await new_store(directory, db, ttl=60, clock=clock)
    image = await put(store, ALICE)
    await store.pin("alice", image.handle, by="alice")
    clock.now += 30
    await store.unpin("alice", image.handle, by="alice")
    await store.expire()
    assert store.get(ALICE, image.handle) is not None
    clock.now += 31
    await store.expire()
    assert store.get(ALICE, image.handle) is None


async def test_pins_belong_to_the_owner(directory, db):
    store = await new_store(directory, db)
    image = await put(store, ALICE)
    assert await store.pin("bob", image.handle, by="bob") is None
    assert await store.delete("bob", image.handle, by="bob") is None
    assert await store.row("bob", image.handle) is None
    assert await store.pin("alice", "img_0000000000", by="alice") is None
    assert not store.get(ALICE, image.handle).pinned  # type: ignore[union-attr]
    assert (await rows(db))[image.handle]["pinned_at"] is None
    # an owner of None (an admin) reaches every user's results
    assert (await store.pin(None, image.handle, by="admin")).pinned  # type: ignore[union-attr]
    assert (await rows(db))[image.handle]["pinned_by"] == "admin"


async def test_a_pinned_result_is_never_evicted_for_the_byte_limit(directory, db, caplog):
    # A pin limit as large as the store, with no room kept for a new result: pins can fill it.
    store = await new_store(directory, db, max_bytes=30, pin_max_bytes=30)
    first, second, third = await put(store, ALICE), await put(store, ALICE), await put(store, ALICE)
    await store.pin("alice", first.handle, by="alice")
    fourth = await put(store, ALICE)
    # the oldest result that is not pinned made room
    assert store.get(ALICE, first.handle) is not None
    assert store.get(ALICE, second.handle) is None
    await store.pin("alice", third.handle, by="alice")
    await store.pin("alice", fourth.handle, by="alice")
    # only pins are left: the new result fails with the disk error, and no pin is deleted
    with pytest.raises(OSError, match="unpin or delete") as failure:
        await put(store, ALICE)
    assert failure.value.errno == errno.ENOSPC
    assert {entry.handle for entry in (first, third, fourth)} == files(directory) - {"link-signing.key"}
    assert store.size_bytes == 30
    assert await expired(db) == {second.handle: "evicted"}
    # once one is unpinned, it makes room again
    await store.unpin("alice", first.handle, by="alice")
    await put(store, ALICE)
    assert store.get(ALICE, first.handle) is None


async def test_make_room_and_the_reserve_never_delete_a_pin(directory, db, monkeypatch, caplog):
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=50)
    pinned, other = await put(store, ALICE, 60), await put(store, ALICE, 60)
    await store.pin("alice", pinned.handle, by="alice")
    stub_free(monkeypatch, store, lambda s: 0)
    stub_free(monkeypatch, store, lambda s: 4096 + 1_000 - 50)
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        assert store.make_room(1_000) == 1
        assert "pinned results hold the room" not in caplog.text  # no pin is in the way of the first
        stub_free(monkeypatch, store, lambda s: 0)
        assert store.make_room(1_000) == 0
    assert "pinned results hold the room" in caplog.text
    assert store.get(ALICE, pinned.handle) is not None
    assert store.get(ALICE, other.handle) is None
    # the reserve cannot be restored by deleting what is not pinned: the new result is kept, the pin too
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        new = await put(store, BOB, 60)
    assert store.get(BOB, new.handle) == new
    assert store.get(ALICE, pinned.handle) is not None
    assert "BOTTEGA_MCP_STORE_MIN_FREE_MB" in caplog.text
    # pinned bytes count
    assert store.size_bytes == 120


async def test_pins_survive_a_restart_with_a_lower_ttl_and_byte_limit(directory, db, caplog):
    clock = Clock()
    old = await new_store(directory, db, max_bytes=100, ttl=60, clock=clock)
    pinned, other = await put(old, ALICE, 40), await put(old, ALICE, 40)
    newest = await put(old, ALICE, 10)
    await old.pin("alice", pinned.handle, by="alice")
    clock.now += 30
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        store = await new_store(directory, db, max_bytes=45, ttl=10, clock=clock)
    kept = store.get(ALICE, pinned.handle)
    assert kept is not None
    assert kept.pinned
    assert store.get(ALICE, other.handle) is None
    assert store.get(ALICE, newest.handle) is None
    assert store.size_bytes == 40
    await store.flush()
    assert set(await expired(db)) == {other.handle, newest.handle}


async def test_only_pins_over_a_lowered_byte_limit_are_kept_with_a_warning(directory, db, caplog):
    old = await new_store(directory, db, max_bytes=100, pin_max_bytes=100)
    pinned = await put(old, ALICE, 60)
    await old.pin("alice", pinned.handle, by="alice")
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        store = await new_store(directory, db, max_bytes=50)
    assert store.get(ALICE, pinned.handle) is not None
    assert "unpin or delete" in caplog.text


async def test_delete_removes_the_file_and_keeps_the_row(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    image, pinned = await put(store, ALICE, prompt="a lighthouse"), await put(store, ALICE)
    await store.pin("alice", pinned.handle, by="alice")
    clock.now += 5
    for entry in (image, pinned):
        deleted = await store.delete("alice", entry.handle, by="alice")
        assert deleted is not None
        assert deleted.handle == entry.handle
        assert store.get(ALICE, entry.handle) is None
        assert not (directory / entry.handle).exists()
        assert await store.delete("alice", entry.handle, by="alice") is None
        assert await store.pin("alice", entry.handle, by="alice") is None
    assert files(directory) == {"link-signing.key"} or files(directory) == set()
    assert store.size_bytes == 0
    found = await rows(db)
    for entry in (image, pinned):
        assert found[entry.handle]["expired_reason"] == "deleted"
        assert found[entry.handle]["deleted_by"] == "alice"
        assert found[entry.handle]["expired_at"] is not None
        assert found[entry.handle]["pinned_at"] is None
    history = {row.handle: row for row in await store.find("alice")}
    assert history[image.handle].deleted
    assert history[image.handle].prompt is None
    assert history[image.handle].lapsed(clock.now)
    assert not history[image.handle].pinned
    # the deletion survives a restart
    store = await new_store(directory, db, clock=clock)
    assert store.get(ALICE, image.handle) is None
    assert (await rows(db))[image.handle]["expired_reason"] == "deleted"


async def test_a_pin_or_delete_while_the_database_is_away_changes_nothing(directory, database_url):
    from bottega_mcp.db import DatabaseUnavailable

    db = AwayDatabase(database_url)
    await db.open()
    try:
        store = await new_store(directory, db)
        db.away = True
        image = await put(store, ALICE, prompt="while away")
        with pytest.raises(DatabaseUnavailable):
            await store.pin("alice", image.handle, by="alice")
        with pytest.raises(DatabaseUnavailable):
            await store.delete("alice", image.handle, by="alice")
        kept = store.get(ALICE, image.handle)
        assert kept is not None
        assert not kept.pinned
        assert (directory / image.handle).exists()
        db.away = False
        # the row that waited is written first, then pinned
        assert (await store.pin("alice", image.handle, by="alice")).pinned  # type: ignore[union-attr]
        found = (await rows(db))[image.handle]
        assert found["prompt"] == "while away"
        assert found["pinned_at"] is not None
    finally:
        await db.close()


async def test_find_pages_towards_newer_results(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock)
    made = []
    for _ in range(5):
        clock.now += 1
        made.append(await put(store, ALICE))
    newer = await store.find("alice", limit=2, after=made[0].handle)
    assert [row.handle for row in newer] == [made[2].handle, made[1].handle]
    newer = await store.find("alice", limit=2, after=made[2].handle)
    assert [row.handle for row in newer] == [made[4].handle, made[3].handle]
    assert await store.find("alice", after=made[4].handle) == []
    assert await store.find("bob", after=made[0].handle) == []


async def test_a_result_that_cannot_fit_even_after_deleting_every_unpinned_one_deletes_none(directory, db):
    # Pins that took the room a new result needs (a pin limit that keeps none for it).
    store = await new_store(directory, db, max_bytes=100, pin_max_bytes=100)
    pinned = await put(store, ALICE, 90)
    await store.pin("alice", pinned.handle, by="alice")
    small = await put(store, ALICE, 5)
    with pytest.raises(OSError, match="unpin or delete") as failure:
        await put(store, ALICE, 20)
    assert failure.value.errno == errno.ENOSPC
    assert store.get(ALICE, small.handle) == small
    assert await expired(db) == {}


async def test_a_pin_racing_an_eviction_during_the_flush_does_not_bring_the_result_back(
    directory, db, monkeypatch
):
    store = await new_store(directory, db, max_bytes=30)
    waiting = await put(store, ALICE, 10)
    store._unrecorded[waiting.handle] = (waiting, Provenance())  # its row is still unwritten
    flushing = store.flush

    async def evict_meanwhile() -> bool:
        store._evict_oldest("test")
        return await flushing()

    monkeypatch.setattr(store, "flush", evict_meanwhile)
    assert await store.pin("alice", waiting.handle, by="alice") is None
    assert store.get(ALICE, waiting.handle) is None
    assert store.size_bytes == 0


async def test_a_poster_that_cannot_be_written_is_still_returned_and_never_fails(directory, db, monkeypatch):
    store = await new_store(directory, db)
    video = await put(store, ALICE)

    async def frame(_path):
        return b"jpeg"

    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("bottega_mcp.store.posters.extract", frame)
    monkeypatch.setattr(store, "_write_atomically", full)
    assert await store.poster(video) == b"jpeg"
    assert await store.poster(video) is None  # not tried again


# --- the pin limit -------------------------------------------------------------------------------------


async def pinned_bytes(db: Database) -> int:
    async with db.connection() as connection:
        cursor = await connection.execute(
            "SELECT coalesce(sum(size_bytes + poster_bytes), 0)::bigint FROM result "
            "WHERE pinned_at IS NOT NULL AND expired_at IS NULL"
        )
        return (await cursor.fetchone())[0]


def stub_poster(monkeypatch, size: int) -> None:
    async def frame(_path):
        return b"j" * size

    monkeypatch.setattr("bottega_mcp.store.posters.extract", frame)


async def test_the_default_pin_limit_with_a_cap_is_a_share_of_the_cap_less_the_room_of_a_new_result(
    directory, db
):
    store = await new_store(directory, db, max_bytes=1000)
    assert store.pin_limit() == 500
    # never the room the largest new result needs
    store = await new_store(directory, db, max_bytes=1000, headroom_bytes=900)
    assert store.pin_limit() == 100
    store = await new_store(directory, db, max_bytes=1000, headroom_bytes=2000)
    assert store.pin_limit() == 0
    # a configured limit replaces the share, under the same bound
    store = await new_store(directory, db, max_bytes=1000, pin_max_bytes=700, headroom_bytes=200)
    assert store.pin_limit() == 700
    store = await new_store(directory, db, max_bytes=1000, pin_max_bytes=900, headroom_bytes=200)
    assert store.pin_limit() == 800


async def test_the_default_pin_limit_without_a_cap_follows_the_free_space(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=100)
    await put(store, ALICE, 50)
    free = {"bytes": 10_000}
    stub_free(monkeypatch, store, lambda s: free["bytes"])
    # the results plus the free space, less the reserve
    assert store.pin_limit() == (50 + 10_000 - 100) // 2
    free["bytes"] = 1_000
    assert store.pin_limit() == (50 + 1_000 - 100) // 2
    # the room of the largest new result stays out of it
    store = await new_store(directory, db, max_bytes=0, min_free_bytes=100, headroom_bytes=900)
    stub_free(monkeypatch, store, lambda s: free["bytes"])
    assert store.pin_limit() == 50 + 1_000 - 100 - 900
    free["bytes"] = 500
    assert store.pin_limit() == 0
    # a volume whose free space cannot be read lets no new pin in
    store = await new_store(directory, db, max_bytes=0)

    def unreadable(_):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr("bottega_mcp.store.shutil.disk_usage", unreadable)
    assert store.pin_limit() == store.size_bytes // 2


async def test_a_pin_over_the_limit_is_refused_and_changes_nothing(directory, db):
    store = await new_store(directory, db, max_bytes=100)
    limit = store.pin_limit()
    first, second, third = await put(store, ALICE, 20), await put(store, BOB, 20), await put(store, ALICE, 20)
    assert (await store.pin("alice", first.handle, by="alice")).pinned  # type: ignore[union-attr]
    assert (await store.pin(None, second.handle, by="admin-account:root")).pinned  # type: ignore[union-attr]
    assert 40 + 20 > limit >= 40
    with pytest.raises(PinLimitError) as refused:
        await store.pin("alice", third.handle, by="alice")
    assert refused.value.usage.pinned == 40
    assert refused.value.usage.limit == limit
    assert refused.value.needed == 20
    assert "Unpin or delete a pinned result first" in str(refused.value)
    assert not store.get(ALICE, third.handle).pinned  # type: ignore[union-attr]
    assert (await rows(db))[third.handle]["pinned_at"] is None
    assert await pinned_bytes(db) == 40
    # pins of every user count, admin pins too
    usage = await store.pin_usage("alice")
    assert (usage.pinned, usage.own, usage.limit) == (40, 20, limit)
    assert not usage.over
    # pinning a pinned result again is no change, and unpinning is always allowed
    assert (await store.pin("alice", first.handle, by="alice")).pinned  # type: ignore[union-attr]
    assert not (await store.unpin(None, second.handle, by="admin-account:root")).pinned  # type: ignore[union-attr]
    assert (await store.pin("alice", third.handle, by="alice")).pinned  # type: ignore[union-attr]
    assert await pinned_bytes(db) == 40


async def test_the_pin_limit_holds_across_a_restart(directory, db):
    old = await new_store(directory, db, max_bytes=100)
    first, second = await put(old, ALICE, 40), await put(old, ALICE, 20)
    await old.pin("alice", first.handle, by="alice")
    store = await new_store(directory, db, max_bytes=100)
    assert (await store.pin_usage()).pinned == 40
    with pytest.raises(PinLimitError):
        await store.pin("alice", second.handle, by="alice")


async def test_pins_over_a_lowered_limit_are_kept_and_new_pins_wait_until_they_are_under_it(
    directory, db, caplog
):
    old = await new_store(directory, db, max_bytes=100, pin_max_bytes=100)
    first, second, third = await put(old, ALICE, 30), await put(old, ALICE, 30), await put(old, ALICE, 10)
    await old.pin("alice", first.handle, by="alice")
    await old.pin("alice", second.handle, by="alice")
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        store = await new_store(directory, db, max_bytes=100, pin_max_bytes=40)
    assert "more than the pin limit" in caplog.text
    assert store.get(ALICE, first.handle).pinned  # type: ignore[union-attr]
    assert store.get(ALICE, second.handle).pinned  # type: ignore[union-attr]
    usage = await store.pin_usage()
    assert (usage.pinned, usage.limit, usage.over) == (60, 40, True)
    with pytest.raises(PinLimitError):
        await store.pin("alice", third.handle, by="alice")
    # a pinned result pinned again is no change, even over the limit
    assert (await store.pin("alice", first.handle, by="alice")).pinned  # type: ignore[union-attr]
    # unpinning works, and once under the limit, a pin that fits is taken again
    assert not (await store.unpin("alice", second.handle, by="alice")).pinned  # type: ignore[union-attr]
    assert (await store.pin("alice", third.handle, by="alice")).pinned  # type: ignore[union-attr]
    assert not (await store.pin_usage()).over


async def test_pins_at_the_same_time_never_cross_the_limit_together(tmp_path, db, monkeypatch):
    # Two servers on one database: the check and the pin are one step for each, under one lock.
    one = await new_store(tmp_path / "one", db, max_bytes=100)
    two = await new_store(tmp_path / "two", db, max_bytes=100)
    first, second = await put(one, ALICE, 30), await put(two, BOB, 30)
    for store in (one, two):
        reading = store._pin_usage

        async def slow(*args, reading=reading, **kwargs):
            usage = await reading(*args, **kwargs)
            await anyio.sleep(0.2)  # the other pin reads meanwhile, unless it waits for this one
            return usage

        monkeypatch.setattr(store, "_pin_usage", slow)
    outcomes: list[object] = []

    async def pin(store, owner, handle):
        try:
            outcomes.append(await store.pin(owner, handle, by=owner))
        except PinLimitError as exc:
            outcomes.append(exc)

    async with anyio.create_task_group() as group:
        group.start_soon(pin, one, "alice", first.handle)
        group.start_soon(pin, two, "bob", second.handle)
    assert sorted(type(outcome).__name__ for outcome in outcomes) == ["PinLimitError", "StoredMedia"]
    assert await pinned_bytes(db) == 30


async def test_a_full_volume_shrinks_the_limit_keeps_pins_and_still_stores_new_results(
    directory, db, monkeypatch, caplog
):
    # Without a cap: a volume of `capacity` bytes, which the files of the store and `other` files fill.
    capacity, reserve, headroom = 1_000, 100, 200
    other = {"bytes": 0}

    def free(_store):
        return capacity - other["bytes"] - sum(path.stat().st_size for path in directory.iterdir())

    store = await new_store(directory, db, max_bytes=0, min_free_bytes=reserve, headroom_bytes=headroom)
    stub_free(monkeypatch, store, free)
    kept = await put(store, ALICE, 300)
    limit = store.pin_limit()
    assert limit == (store.size_bytes + free(store) - reserve) // 2
    await store.pin("alice", kept.handle, by="alice")
    unpinned = [await put(store, ALICE, 100) for _ in range(3)]
    # results that are not pinned can be deleted: they leave the limit as it was
    assert store.pin_limit() == limit
    # something else fills the volume: the limit shrinks under the pin, which stays
    other["bytes"] = 350
    assert store.pin_limit() < 300
    usage = await store.pin_usage()
    assert usage.over
    with pytest.raises(PinLimitError):
        await store.pin("alice", unpinned[-1].handle, by="alice")
    # a new result of the largest size still stores: results that are not pinned make room
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        new = await put(store, BOB, headroom)
    assert store.get(BOB, new.handle) == new
    assert store.get(ALICE, kept.handle).pinned  # type: ignore[union-attr]
    assert free(store) >= reserve
    assert "result store is full" in caplog.text


async def test_the_largest_video_still_stores_with_its_poster_when_pins_are_at_the_limit(
    directory, db, monkeypatch
):
    max_image, max_video = MIB, 2 * MIB
    headroom = largest_result_bytes(max_image, max_video)
    cap = 3 * headroom
    # the largest pin limit the configuration allows
    store = await new_store(
        directory, db, max_bytes=cap, pin_max_bytes=cap - headroom, headroom_bytes=headroom
    )
    assert store.pin_limit() == cap - headroom
    pinned = await put(store, ALICE, cap - headroom)
    await store.pin("alice", pinned.handle, by="alice")
    small = await put(store, ALICE, 10)
    with pytest.raises(PinLimitError):
        await store.pin("alice", small.handle, by="alice")
    stub_poster(monkeypatch, posters.MAX_POSTER_BYTES)
    video = await put_video(store, BOB, max_video)
    assert await store.poster(video) == b"j" * posters.MAX_POSTER_BYTES
    assert (directory / (video.handle + POSTER_SUFFIX)).exists()
    assert store.size_bytes <= cap
    assert store.get(ALICE, pinned.handle).pinned  # type: ignore[union-attr]
    # and the largest image after it
    image = await put(store, ALICE, max_image)
    assert store.get(ALICE, image.handle) == image
    assert store.size_bytes <= cap


async def test_a_poster_counts_in_the_store_and_in_the_pins(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=100)
    video = await put_video(store, ALICE, 10)
    stub_poster(monkeypatch, 7)
    assert await store.poster(video) == b"j" * 7
    assert store.size_bytes == 17
    assert (await rows(db))[video.handle]["poster_bytes"] == 7
    await store.pin("alice", video.handle, by="alice")
    assert (await store.pin_usage()).pinned == 17
    # a poster the row does not know of is counted at the start, and the row corrected
    async with db.connection() as connection:
        await connection.execute("UPDATE result SET poster_bytes = 0")
    store = await new_store(directory, db, max_bytes=100)
    assert store.size_bytes == 17
    assert (await rows(db))[video.handle]["poster_bytes"] == 7
    # and one that is gone is not
    (directory / (video.handle + POSTER_SUFFIX)).unlink()
    store = await new_store(directory, db, max_bytes=100)
    assert store.size_bytes == 10
    assert (await rows(db))[video.handle]["poster_bytes"] == 0


async def test_a_poster_makes_room_under_the_cap_but_never_by_deleting_its_video(directory, db, monkeypatch):
    store = await new_store(directory, db, max_bytes=20)
    video = await put_video(store, ALICE, 10)
    image = await put(store, ALICE, 10)
    stub_poster(monkeypatch, 5)
    assert await store.poster(video) == b"j" * 5
    assert store.get(ALICE, image.handle) is None
    assert store.get(ALICE, video.handle) is not None
    assert store.size_bytes == 15
    assert await expired(db) == {image.handle: "evicted"}
    # a poster that would take pins over their limit, or that only pins and its own video leave no room
    # for, is shown without being kept
    (directory / (video.handle + POSTER_SUFFIX)).unlink()
    store = await new_store(directory, db, max_bytes=20, pin_max_bytes=10)
    await store.pin("alice", video.handle, by="alice")
    other = await put_video(store, BOB, 10)
    stub_poster(monkeypatch, 8)
    for entry in (store.get(ALICE, video.handle), other):
        assert await store.poster(entry) == b"j" * 8  # type: ignore[arg-type]
        assert not (directory / (entry.handle + POSTER_SUFFIX)).exists()  # type: ignore[union-attr]
    assert store.get(BOB, other.handle) is not None
    assert store.size_bytes == 20
    assert (await store.pin_usage()).pinned == 10


def test_the_refusal_names_what_pins_take_and_what_to_do():
    message = pin_refusal(PinUsage(pinned=300 * MIB, limit=320 * MIB), 25 * MIB)
    assert message == (
        "Not pinned: pins are at their limit. Pinned results take 300 MB of 320 MB, and this one takes "
        "25.0 MB. Unpin or delete a pinned result first."
    )
    assert megabytes(1234 * MIB) == "1,234 MB"
    assert megabytes(MIB // 2) == "0.5 MB"
    assert megabytes(99 * MIB + MIB // 2) == "99.5 MB"
    # small sizes are never shown as nothing
    assert megabytes(0) == "0 MB"
    assert megabytes(760) == "under 0.1 MB"
    assert megabytes(MIB // 10) == "0.1 MB"


async def test_each_refusal_says_what_would_help(directory, db):
    # at the limit: unpinning helps
    store = await new_store(directory, db, max_bytes=100)
    first, second = await put(store, ALICE, 25), await put(store, ALICE, 25)
    assert store.pin_limit() == 50
    await store.pin("alice", first.handle, by="alice")
    big = await put(store, ALICE, 30)
    await store.pin("alice", second.handle, by="alice")
    with pytest.raises(PinLimitError, match=r"pins are at their limit.*Unpin or delete") as at_limit:
        await store.pin("alice", big.handle, by="alice")
    assert at_limit.value.usage.pinned == 50
    # larger than the whole limit: unpinning cannot help
    store = await new_store(directory, db, max_bytes=100, pin_max_bytes=20)
    with pytest.raises(PinLimitError) as too_big:
        await store.pin("alice", big.handle, by="alice")
    assert str(too_big.value) == (
        "Not pinned: this result (under 0.1 MB) is larger than the pin limit (under 0.1 MB) and cannot be "
        "pinned."
    )
    # a limit of nothing: the budget and the room kept for a new result are named
    store = await new_store(directory, db, max_bytes=100 * MIB, headroom_bytes=150 * MIB)
    assert store.pin_limit() == 0
    usage = await store.pin_usage()
    assert (usage.budget, usage.reserved) == (100 * MIB, 150 * MIB)
    refusal = pin_refusal(usage, 5 * MIB)
    assert "pinning is off right now" in refusal
    assert "budget is 100 MB" in refusal
    assert "150 MB of it is kept for the largest new result" in refusal
    assert "BOTTEGA_MCP_STORE_MAX_MB" in refusal
    assert "Unpin" not in refusal
    assert "delete" not in refusal


async def test_the_start_warns_when_pinning_is_off(directory, db, caplog):
    with caplog.at_level("WARNING", logger="bottega_mcp.store"):
        await new_store(directory, db, max_bytes=100 * MIB, headroom_bytes=150 * MIB)
    assert "pinning is off" in caplog.text


async def test_an_unpin_that_waits_for_its_transaction_does_not_resurrect_a_deleted_result(directory, db):
    store = await new_store(directory, db, max_bytes=1000)
    kept = await put(store, ALICE, 40)
    other = await put(store, ALICE, 30)
    await store.pin("alice", kept.handle, by="alice")
    real = store._db.connection
    armed = {"on": True}

    @contextlib.asynccontextmanager
    async def delayed(*args, **kwargs):
        async with real(*args, **kwargs) as connection:
            if armed["on"]:
                armed["on"] = False
                await store.delete("alice", kept.handle, by="alice")
            yield connection

    store._db.connection = delayed  # type: ignore[method-assign]
    assert await store.unpin("alice", kept.handle, by="alice") is None
    assert store.get(ALICE, kept.handle) is None
    assert store.size_bytes == store.get(ALICE, other.handle).disk_bytes == 30  # type: ignore[union-attr]


async def test_an_unpin_that_waits_for_its_transaction_keeps_a_poster_counted_meanwhile(directory, db):
    store = await new_store(directory, db, max_bytes=1000)
    kept = await put(store, ALICE, 40)
    await store.pin("alice", kept.handle, by="alice")
    real = store._db.connection
    armed = {"on": True}

    @contextlib.asynccontextmanager
    async def delayed(*args, **kwargs):
        async with real(*args, **kwargs) as connection:
            if armed["on"]:
                armed["on"] = False
                store._count_poster(store.get(ALICE, kept.handle), 7)  # type: ignore[arg-type]
            yield connection

    store._db.connection = delayed  # type: ignore[method-assign]
    unpinned = await store.unpin("alice", kept.handle, by="alice")
    assert unpinned is not None
    assert not unpinned.pinned
    assert unpinned.poster_size == 7
    assert store.get(ALICE, kept.handle).poster_size == 7  # type: ignore[union-attr]
    assert store.size_bytes == 47


async def test_a_fresh_install_pins_up_to_a_share_of_the_room_and_keeps_the_room_of_a_new_result(
    directory, db, monkeypatch
):
    from bottega_mcp.config import Settings
    from tests.test_config import example_env

    settings = Settings.from_env(example_env())
    reserve, headroom = settings.store_min_free_bytes, settings.largest_result_bytes
    store = await new_store(
        directory,
        db,
        max_bytes=settings.store_max_bytes,
        min_free_bytes=reserve,
        pin_max_bytes=settings.pin_max_bytes,
        headroom_bytes=headroom,
    )
    # an empty volume with room for a few of the largest results
    free = reserve + 4 * headroom
    stub_free(monkeypatch, store, lambda s: free)
    limit = store.pin_limit()
    assert 0 < limit <= free - reserve - headroom
    # a volume with no more than the room of one new result: no pin may take it
    free = reserve + headroom
    assert store.pin_limit() == 0


async def test_a_row_the_database_refuses_does_not_hold_up_the_others(directory, db):
    store = await new_store(directory, db)
    refused = await put(store, ALICE, prompt="a\0b")
    kept = await put(store, BOB, prompt="plain")
    assert set(await rows(db)) == {kept.handle}
    # the refused one is usable, and its record waits next to it
    assert store.get(ALICE, refused.handle) == refused
    assert files(directory) == {refused.handle, refused.handle + ".json", kept.handle}
    with pytest.raises(DatabaseUnavailable):
        await store.delete("alice", refused.handle, by="alice")
    # the next start goes on without it, and keeps both its files
    again = await new_store(directory, db)
    assert again.get(BOB, kept.handle) is not None
    assert files(directory) == {refused.handle, refused.handle + ".json", kept.handle}


async def test_a_refused_result_goes_when_its_time_is_up_and_keeps_its_record(directory, db):
    clock = Clock()
    write_sidecar(directory, "img_00000000a1", b"old", prompt="a\0b", created_at=900.0, expires_at=960.0)
    write_sidecar(directory, "img_00000000b2", b"young", prompt="a\0b")
    store = await new_store(directory, db, clock=clock)
    # the expired one has only its record left, the other one both files until its own time is up
    assert files(directory) == {"img_00000000a1.json", "img_00000000b2", "img_00000000b2.json"}
    await store.expire()
    assert "img_00000000b2" in files(directory)
    clock.now = 1060.0
    await store.expire()
    assert files(directory) == {"img_00000000a1.json", "img_00000000b2.json"}
    # once the database takes the records, their rows say why the files are gone
    for name in ("img_00000000a1", "img_00000000b2"):
        record = directory / f"{name}.json"
        record.write_text(json.dumps({**json.loads(record.read_text()), "prompt": "plain"}))
    await new_store(directory, db, clock=clock)
    assert files(directory) == set()
    assert await expired(db) == {"img_00000000a1": "retention", "img_00000000b2": "retention"}


async def test_a_refused_record_never_takes_the_file_of_a_pinned_result(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock, ttl=60)
    pinned = await put(store, ALICE)
    assert await store.pin("alice", pinned.handle, by="alice")
    # its record was left behind, and the database refuses it now
    write_sidecar(directory, pinned.handle, store.read(pinned), prompt="a\0b", expires_at=clock.now + 60)
    clock.now += 61
    again = await new_store(directory, db, clock=clock, ttl=60)
    await again.expire()
    assert again.get(ALICE, pinned.handle) is not None
    assert pinned.handle in files(directory)


async def test_last_goes_back_to_the_one_before_a_deleted_result(directory, db):
    clock = Clock()
    store = await new_store(directory, db, clock=clock, ttl=60)
    first = await put(store, ALICE)
    clock.now += 30
    second = await put(store, ALICE)
    video = await put_video(store, ALICE)
    other = await put(store, BOB)
    newest = await put(store, ALICE)
    assert await store.delete("alice", newest.handle, by="alice")
    assert store.last(ALICE) == second
    assert store.last(ALICE, "video") == video
    assert store.last(BOB) == other
    # and not to one whose time is up
    clock.now += 31
    assert await store.delete("alice", second.handle, by="alice")
    assert store.last(ALICE) is None
    assert store.get(ALICE, first.handle) is None


# --- prompts ------------------------------------------------------------------------------------------------


async def test_old_prompts_are_cleared_and_the_rows_stay(directory, db, monkeypatch):
    monkeypatch.setattr(store_module, "CLEAR_ROWS", 2)  # in several statements
    clock = Clock()
    store = await new_store(directory, db, clock=clock, ttl=60)
    old = [await put(store, ALICE, prompt=f"old {number}", cost=Decimal(1)) for number in range(5)]
    pinned = await put(store, ALICE, prompt="pinned")
    assert await store.pin("alice", pinned.handle, by="alice")
    clock.now += 100
    await store.expire()  # their files are gone now
    recent = await put(store, ALICE, prompt="recent")
    assert await store.forget_prompts(clock.now - 1) == 0
    assert await store.forget_prompts(clock.now + 1) == 5
    assert await store.forget_prompts(clock.now + 1) == 0
    found = {handle: row["prompt"] for handle, row in (await rows(db)).items()}
    assert found == {
        **dict.fromkeys((entry.handle for entry in old), None),
        pinned.handle: "pinned",
        recent.handle: "recent",
    }
    assert await store.spend() == [("unknown", "m", Decimal(5))]
