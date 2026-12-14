from __future__ import annotations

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


def new_store(directory: Path, *, max_bytes: int = 1000, clock: Clock | None = None) -> MediaStore:
    return MediaStore(directory, ttl_seconds=60, max_bytes=max_bytes, clock=clock or Clock())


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


# --- files -------------------------------------------------------------------------------------------------


def test_a_result_is_one_owner_only_file_named_by_its_handle(directory):
    store = new_store(directory)
    image = put(store, ALICE, 10, fill=b"a")
    assert image.path == directory / image.handle
    assert files(directory) == {image.handle}
    assert stat.S_IMODE(image.path.stat().st_mode) == 0o600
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
    assert files(directory) == {bob.handle}


def test_expire_deletes_expired_files_without_any_other_call(directory):
    clock = Clock()
    store = new_store(directory, clock=clock)
    old = put(store, ALICE)
    clock.now += 30
    young = put(store, BOB)
    clock.now += 31
    store.expire()
    assert files(directory) == {young.handle}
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
    assert files(directory) == {second.handle, third.handle}
    assert sum(path.stat().st_size for path in directory.iterdir()) <= 100


def test_a_result_larger_than_the_store_is_refused(directory):
    store = new_store(directory, max_bytes=100)
    kept = put(store, BOB, 50)
    with pytest.raises(StoreFullError):
        put(store, ALICE, 101)
    assert len(store) == 1
    # nothing was evicted for it, and its file is gone
    assert files(directory) == {kept.handle}


def test_clear_deletes_every_file(directory):
    store = new_store(directory)
    put(store, ALICE)
    put_video(store, BOB)
    store.clear()
    assert len(store) == 0
    assert store.size_bytes == 0
    assert files(directory) == set()


# --- startup -----------------------------------------------------------------------------------------------


def test_files_of_an_earlier_process_are_deleted_at_startup(directory):
    old = new_store(directory)
    image = put(old, ALICE)
    video = put_video(old, BOB)
    with old.temp_file() as temp:
        temp.write_bytes(b"interrupted download")
        foreign = directory / "operator-notes.txt"
        foreign.write_text("not ours")
        store = new_store(directory)
        # results, and files that were being written, are gone; anything else is left alone
        assert files(directory) == {foreign.name}
    assert store.get(ALICE, image.handle) is None
    assert store.get_unscoped(video.handle) is None
    assert len(store) == 0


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
    assert files(directory) == handles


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
    assert files(directory) == {video.handle}
