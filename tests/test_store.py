from __future__ import annotations

import pytest

from media_mcp.store import ImageStore, Scope, StoreFullError

ALICE = Scope("alice", "chat-1")
BOB = Scope("bob")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def put(store: ImageStore, scope: Scope, size: int = 10):
    return store.put(scope, b"x" * size, mime_type="image/png", width=1, height=1, model="m")


def test_entries_expire_after_the_ttl():
    clock = Clock()
    store = ImageStore(ttl_seconds=60, max_bytes=1000, clock=clock)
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
    store = ImageStore(ttl_seconds=60, max_bytes=100, clock=Clock())
    first = put(store, ALICE, 40)
    second = put(store, BOB, 40)
    third = put(store, ALICE, 40)
    assert store.size_bytes == 80
    assert store.get(ALICE, first.handle) is None
    assert store.get(BOB, second.handle) == second
    assert store.last(ALICE) == third


def test_an_image_larger_than_the_store_is_refused():
    store = ImageStore(ttl_seconds=60, max_bytes=100)
    with pytest.raises(StoreFullError):
        put(store, ALICE, 101)
    assert len(store) == 0


def test_scope_must_match():
    store = ImageStore(ttl_seconds=60, max_bytes=100)
    image = put(store, ALICE)
    assert store.get(Scope("alice", "chat-2"), image.handle) is None
    assert store.get(Scope("alice"), image.handle) is None
    assert store.get(BOB, image.handle) is None
    assert store.get_unscoped(image.handle) == image


def test_handles_are_unique_and_opaque():
    store = ImageStore(ttl_seconds=60, max_bytes=10_000)
    handles = {put(store, ALICE, 1).handle for _ in range(500)}
    assert len(handles) == 500
    assert all(handle.startswith("img_") for handle in handles)
