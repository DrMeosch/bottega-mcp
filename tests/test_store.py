from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from media_mcp.store import MediaStore, Scope, StoreDirectoryError, StoreFullError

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


def new_store(
    directory: Path,
    *,
    max_bytes: int = 1000,
    min_free_bytes: int = 0,
    clock: Clock | None = None,
) -> MediaStore:
    return MediaStore(
        directory,
        ttl_seconds=60,
        max_bytes=max_bytes,
        min_free_bytes=min_free_bytes,
        clock=clock or Clock(),
    )


def put(store: MediaStore, scope: Scope, size: int = 10, *, fill: bytes = b"x"):
    with store.temp_file() as temp:
        temp.write_bytes(fill * size)
        return store.add(scope, temp, mime_type="image/png", width=1, height=1, model="m")


def put_video(store: MediaStore, scope: Scope, size: int = 10):
    with store.temp_file() as temp:
        temp.write_bytes(b"v" * size)
        return store.add(scope, temp, kind="video", mime_type="video/mp4", model="m")


def files(directory: Path) -> set[str]:
    return {path.name for path in directory.iterdir()}


def stored(*entries) -> set[str]:
    """The files of these results: content and metadata."""
    return {name for entry in entries for name in (entry.handle, f"{entry.handle}.json")}


def reopen(directory: Path, **options) -> MediaStore:
    """The store as the next process sees it."""
    return new_store(directory, **options)


# --- files -------------------------------------------------------------------------------------------------


def test_a_result_is_an_owner_only_file_named_by_its_handle_with_its_metadata(directory):
    store = new_store(directory)
    image = put(store, ALICE, 10, fill=b"a")
    assert image.path == directory / image.handle
    assert files(directory) == stored(image)
    for name in files(directory):
        assert stat.S_IMODE((directory / name).stat().st_mode) == 0o600
    assert image.size == 10
    assert store.read(image) == b"a" * 10
    with store.open(image) as file:
        assert file.read(3) == b"aaa"


def test_the_directory_is_created_owner_only(directory):
    new_store(directory)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_a_file_that_is_not_added_is_deleted(directory):
    store = new_store(directory)
    with store.temp_file() as temp:
        temp.write_bytes(b"partial")
        assert stat.S_IMODE(temp.stat().st_mode) == 0o600
        assert files(directory) == {temp.name}
    assert files(directory) == set()
    with pytest.raises(RuntimeError), store.temp_file() as temp:
        raise RuntimeError("download failed")
    assert files(directory) == set()
    assert len(store) == 0


def test_a_result_is_only_visible_once_complete(directory):
    store = new_store(directory)
    with store.temp_file() as temp:
        temp.write_bytes(b"half")
        # a file being written has no handle, so nothing can find it
        assert len(store) == 0
        image = store.add(ALICE, temp, mime_type="image/png", model="m")
        assert not temp.exists()
    assert store.read(image) == b"half"


def test_reading_a_deleted_result_fails_cleanly(directory):
    store = new_store(directory)
    image = put(store, ALICE)
    image.path.unlink()
    with pytest.raises(FileNotFoundError):
        store.read(image)


def test_an_open_file_stays_readable_after_eviction(directory):
    store = new_store(directory, max_bytes=100)
    first = put(store, ALICE, 60, fill=b"1")
    with store.open(first) as file:
        put(store, BOB, 60)
        assert not first.path.exists()
        assert file.read() == b"1" * 60


# --- expiry and eviction -----------------------------------------------------------------------------------


def test_entries_expire_after_the_ttl_and_their_files_are_deleted(directory):
    clock = Clock()
    store = new_store(directory, clock=clock)
    image = put(store, ALICE)
    clock.now += 59
    assert store.get(ALICE, image.handle) == image
    assert store.last(ALICE) == image
    clock.now += 2
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    assert not image.path.exists()
    bob = put(store, BOB)
    assert len(store) == 1
    assert store.size_bytes == 10
    assert files(directory) == stored(bob)


def test_expire_deletes_expired_files_without_any_other_call(directory):
    clock = Clock()
    store = new_store(directory, clock=clock)
    old = put(store, ALICE)
    clock.now += 30
    young = put(store, BOB)
    clock.now += 31
    store.expire()
    assert files(directory) == stored(young)
    assert not old.path.exists()
    assert store.size_bytes == 10


def test_oldest_entries_are_evicted_to_stay_within_the_byte_limit(directory):
    store = new_store(directory, max_bytes=100)
    first = put(store, ALICE, 40)
    second = put(store, BOB, 40)
    third = put(store, ALICE, 40)
    assert store.size_bytes == 80
    assert store.get(ALICE, first.handle) is None
    assert not first.path.exists()
    assert store.get(BOB, second.handle) == second
    assert store.last(ALICE) == third
    assert files(directory) == stored(second, third)
    assert sum((directory / handle).stat().st_size for handle in (second.handle, third.handle)) <= 100


def test_evicting_a_result_that_has_not_expired_logs_a_warning(directory, caplog):
    clock = Clock()
    store = new_store(directory, max_bytes=100, clock=clock)
    first = put(store, ALICE, 60)
    clock.now += 10
    with caplog.at_level("WARNING", logger="media_mcp.store"):
        put(store, ALICE, 60)
    [record] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert first.handle in record.getMessage()
    assert "50 seconds" in record.getMessage()


def stub_free(monkeypatch, store, free):
    monkeypatch.setattr(
        "media_mcp.store.shutil.disk_usage", lambda _: type("Usage", (), {"free": free(store)})()
    )


def test_free_space_reserve_evicts_oldest_results_just_enough(directory, monkeypatch, caplog):
    store = new_store(directory, max_bytes=0, min_free_bytes=50)
    first = put(store, ALICE, 60)
    second = put(store, ALICE, 60)
    # Free space is 40 until the first result is gone, then 100: one deletion covers the shortfall of 10.
    stub_free(monkeypatch, store, lambda s: 40 if s.get(ALICE, first.handle) else 100)
    with caplog.at_level("WARNING", logger="media_mcp.store"):
        third = put(store, BOB, 60)
    assert store.get(ALICE, first.handle) is None
    assert store.get(ALICE, second.handle) == second
    assert store.get(BOB, third.handle) == third
    assert first.handle in caplog.text
    assert "MEDIA_MCP_STORE_MAX_MB" not in caplog.text


def test_unreachable_reserve_with_room_for_the_new_result_deletes_nothing(directory, monkeypatch, caplog):
    store = new_store(directory, max_bytes=0, min_free_bytes=10_000_000)
    kept = [put(store, ALICE, 60), put(store, BOB, 60)]
    stub_free(monkeypatch, store, lambda s: 1_000_000)
    with caplog.at_level("WARNING", logger="media_mcp.store"):
        new = put(store, ALICE, 60)
    assert all(store.get(entry.scope, entry.handle) == entry for entry in [*kept, new])
    assert "MEDIA_MCP_STORE_MIN_FREE_MB" in caplog.text


def test_make_room_deletes_the_oldest_results_only_as_far_as_needed(directory, monkeypatch):
    store = new_store(directory, max_bytes=0)
    first, second = put(store, ALICE, 5000), put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 10_000)
    assert store.make_room(10_000) is True
    assert store.get(ALICE, first.handle) is None
    assert store.get(ALICE, second.handle) == second


def test_make_room_deletes_nothing_when_the_file_fits(directory, monkeypatch):
    store = new_store(directory, max_bytes=0)
    kept = put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 1_000_000)
    assert store.make_room(10_000) is True
    assert store.get(ALICE, kept.handle) == kept


def test_make_room_reports_failure_only_when_there_was_nothing_to_delete(directory, monkeypatch):
    store = new_store(directory, max_bytes=0)
    put(store, ALICE, 5000)
    stub_free(monkeypatch, store, lambda s: 0)
    assert store.make_room(1_000_000) is True
    assert len(store) == 0
    assert store.make_room(1_000_000) is False


def test_free_space_reserve_of_zero_is_off(directory, monkeypatch):
    store = new_store(directory, max_bytes=0, min_free_bytes=0)
    first = put(store, ALICE, 60)
    stub_free(monkeypatch, store, lambda s: 0)
    second = put(store, ALICE, 60)
    assert store.get(ALICE, first.handle) == first
    assert store.get(ALICE, second.handle) == second


def test_a_result_larger_than_the_store_is_refused(directory):
    store = new_store(directory, max_bytes=100)
    kept = put(store, BOB, 50)
    with pytest.raises(StoreFullError):
        put(store, ALICE, 101)
    assert len(store) == 1
    # nothing was evicted for it, and its file is gone
    assert files(directory) == stored(kept)


# --- startup -----------------------------------------------------------------------------------------------


def test_results_of_an_earlier_process_are_kept_until_they_expire(directory):
    clock = Clock()
    old = new_store(directory, clock=clock)
    image = put(old, ALICE, fill=b"i")
    video = put_video(old, BOB)
    newer = put(old, ALICE, fill=b"n")
    clock.now += 30
    store = reopen(directory, clock=clock)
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
    store.expire()
    assert files(directory) == set()


def test_the_link_key_is_kept_owner_only_across_a_restart(directory):
    key = new_store(directory).link_key()
    assert len(key) == 32
    assert stat.S_IMODE((directory / "link-signing.key").stat().st_mode) == 0o600
    assert reopen(directory).link_key() == key


def test_a_damaged_link_key_is_replaced(directory):
    store = new_store(directory)
    (directory / "link-signing.key").write_bytes(b"short")
    key = store.link_key()
    assert len(key) == 32
    assert reopen(directory).link_key() == key


def test_expired_results_and_orphans_are_deleted_at_startup(directory):
    clock = Clock()
    old = new_store(directory, clock=clock)
    expired = put(old, ALICE)
    clock.now += 30
    kept = put_video(old, BOB)
    no_content = put(old, ALICE)
    no_content.path.unlink()
    no_meta = put(old, BOB)
    (directory / f"{no_meta.handle}.json").unlink()
    damaged = put(old, BOB)
    (directory / f"{damaged.handle}.json").write_text("{")
    wrong_size = put(old, BOB)
    wrong_size.path.write_bytes(b"other")
    old.link_key()
    with old.temp_file() as temp:
        temp.write_bytes(b"interrupted download")
        foreign = directory / "operator-notes.txt"
        foreign.write_text("not ours")
        clock.now += 31
        store = reopen(directory, clock=clock)
        # only results that are complete and not expired stay; anything that is not ours is left alone
        assert files(directory) == stored(kept) | {"link-signing.key", foreign.name}
    assert store.get(ALICE, expired.handle) is None
    assert store.get_unscoped(kept.handle) == kept
    assert (len(store), store.size_bytes) == (1, 10)


def test_metadata_of_another_result_is_not_trusted(directory):
    old = new_store(directory)
    image = put(old, ALICE)
    other = put(old, BOB)
    # metadata copied over from another result: its handle does not match the file name
    (directory / f"{image.handle}.json").write_bytes((directory / f"{other.handle}.json").read_bytes())
    store = reopen(directory)
    assert store.get_unscoped(image.handle) is None
    assert files(directory) == stored(other)


def test_a_lower_ttl_applies_to_kept_results(directory):
    clock = Clock()
    image = put(new_store(directory, clock=clock), ALICE)
    clock.now += 20
    store = MediaStore(directory, ttl_seconds=30, max_bytes=1000, clock=clock)
    assert store.get(ALICE, image.handle) is not None
    clock.now += 11
    assert store.get(ALICE, image.handle) is None
    MediaStore(directory, ttl_seconds=10, max_bytes=1000, clock=clock)
    assert files(directory) == set()


def test_a_lower_byte_limit_evicts_the_oldest_kept_results(directory):
    clock = Clock()
    old = new_store(directory, clock=clock)
    first = put(old, ALICE, 40)
    clock.now += 1
    second = put(old, BOB, 40)
    clock.now += 1
    third = put_video(old, ALICE, 40)
    store = reopen(directory, max_bytes=90, clock=clock)
    assert files(directory) == stored(second, third)
    assert store.get(ALICE, first.handle) is None
    assert store.last(ALICE) is None
    assert store.size_bytes == 80


def test_eviction_after_a_restart_follows_creation_order_when_the_clock_stepped_back(directory):
    clock = Clock()
    old = new_store(directory, max_bytes=100, clock=clock)
    first = put(old, ALICE, 40)
    clock.now -= 10
    second = put(old, BOB, 40)
    store = reopen(directory, max_bytes=100, clock=clock)
    third = put(store, ALICE, 40)
    assert store.get(ALICE, first.handle) is None
    assert files(directory) == stored(second, third)


def test_expire_deletes_a_result_that_is_older_in_time_but_newer_in_creation(directory):
    clock = Clock()
    store = new_store(directory, clock=clock)
    first = put(store, ALICE)
    clock.now -= 30
    second = put(store, BOB)
    clock.now = first.created_at + 70
    assert second.expires_at < clock.now < first.expires_at + 100
    clock.now = second.expires_at + 1
    store.expire()
    assert files(directory) == stored(first)


def test_the_link_key_file_is_written_back_when_a_result_is_stored(directory):
    store = new_store(directory)
    key = store.link_key()
    (directory / "link-signing.key").unlink()
    put(store, ALICE)
    assert reopen(directory).link_key() == key


def test_a_result_written_after_a_restart_keeps_the_others(directory):
    clock = Clock()
    image = put(new_store(directory, clock=clock), ALICE)
    store = reopen(directory, clock=clock)
    clock.now += 1
    newer = put(store, ALICE)
    assert store.last(ALICE) == newer
    assert store.get(ALICE, image.handle) == image
    assert json.loads((directory / f"{newer.handle}.json").read_text())["handle"] == newer.handle


def test_the_directory_must_be_absolute():
    with pytest.raises(StoreDirectoryError, match="absolute"):
        MediaStore("relative/store", ttl_seconds=60, max_bytes=100)


def test_the_directory_must_not_be_a_link_or_a_file(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(StoreDirectoryError, match="not a directory"):
        new_store(link)
    plain = tmp_path / "file"
    plain.write_text("x")
    with pytest.raises(StoreDirectoryError):
        new_store(plain)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_directory_that_cannot_be_created_is_reported(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        with pytest.raises(StoreDirectoryError, match="locked"):
            new_store(locked / "store")
    finally:
        locked.chmod(0o700)


# --- scoping -----------------------------------------------------------------------------------------------


def test_scope_must_match(directory):
    store = new_store(directory, max_bytes=100)
    image = put(store, ALICE)
    assert store.get(Scope("alice", "chat-2"), image.handle) is None
    assert store.get(Scope("alice"), image.handle) is None
    assert store.get(BOB, image.handle) is None
    assert store.get_unscoped(image.handle) == image


def test_handles_are_unique_and_opaque(directory):
    store = new_store(directory, max_bytes=10_000)
    handles = {put(store, ALICE, 1).handle for _ in range(500)}
    assert len(handles) == 500
    assert all(handle.startswith("img_") for handle in handles)
    assert files(directory) == {name for handle in handles for name in (handle, f"{handle}.json")}


def test_videos_get_their_own_handles_and_their_own_last(directory):
    store = new_store(directory, max_bytes=10_000)
    image = put(store, ALICE)
    video = put_video(store, ALICE)
    assert video.handle.startswith("vid_")
    assert (video.kind, video.width, video.height) == ("video", None, None)
    # `last` of images is still the image: a video never stands in for an image
    assert store.last(ALICE) == image
    assert store.last(ALICE, "video") == video
    assert store.get(ALICE, video.handle) == video
    assert store.get(BOB, video.handle) is None
    assert store.last(BOB, "video") is None


def test_videos_and_images_share_the_byte_limit(directory):
    store = new_store(directory, max_bytes=100)
    image = put(store, ALICE, 40)
    video = put_video(store, ALICE, 70)
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    assert store.last(ALICE, "video") == video
    assert store.size_bytes == 70
    assert files(directory) == stored(video)
