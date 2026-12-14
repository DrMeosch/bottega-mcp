from __future__ import annotations

import pytest

from media_mcp.store import MediaStore, Scope, StoreFullError

ALICE = Scope("alice", "chat-1")
BOB = Scope("bob")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def put(store: MediaStore, scope: Scope, size: int = 10):
    return store.put(scope, b"x" * size, mime_type="image/png", width=1, height=1, model="m")


def put_video(store: MediaStore, scope: Scope, size: int = 10):
    return store.put(scope, b"v" * size, kind="video", mime_type="video/mp4", model="m")


def test_entries_expire_after_the_ttl():
    clock = Clock()
    store = MediaStore(ttl_seconds=60, max_bytes=1000, clock=clock)
    image = put(store, ALICE)
    clock.now += 59
    assert store.get(ALICE, image.handle) == image
    assert store.last(ALICE) == image
    clock.now += 2
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    put(store, BOB)
    assert len(store) == 1
    assert store.size_bytes == 10


def test_oldest_entries_are_evicted_to_stay_within_the_byte_limit():
    store = MediaStore(ttl_seconds=60, max_bytes=100, clock=Clock())
    first = put(store, ALICE, 40)
    second = put(store, BOB, 40)
    third = put(store, ALICE, 40)
    assert store.size_bytes == 80
    assert store.get(ALICE, first.handle) is None
    assert store.get(BOB, second.handle) == second
    assert store.last(ALICE) == third


def test_a_result_larger_than_the_store_is_refused():
    store = MediaStore(ttl_seconds=60, max_bytes=100)
    with pytest.raises(StoreFullError):
        put(store, ALICE, 101)
    assert len(store) == 0


def test_scope_must_match():
    store = MediaStore(ttl_seconds=60, max_bytes=100)
    image = put(store, ALICE)
    assert store.get(Scope("alice", "chat-2"), image.handle) is None
    assert store.get(Scope("alice"), image.handle) is None
    assert store.get(BOB, image.handle) is None
    assert store.get_unscoped(image.handle) == image


def test_handles_are_unique_and_opaque():
    store = MediaStore(ttl_seconds=60, max_bytes=10_000)
    handles = {put(store, ALICE, 1).handle for _ in range(500)}
    assert len(handles) == 500
    assert all(handle.startswith("img_") for handle in handles)


def test_videos_get_their_own_handles_and_their_own_last():
    store = MediaStore(ttl_seconds=60, max_bytes=10_000)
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


def test_videos_and_images_share_the_byte_limit():
    store = MediaStore(ttl_seconds=60, max_bytes=100)
    image = put(store, ALICE, 40)
    video = put_video(store, ALICE, 70)
    assert store.get(ALICE, image.handle) is None
    assert store.last(ALICE) is None
    assert store.last(ALICE, "video") == video
    assert store.size_bytes == 70
