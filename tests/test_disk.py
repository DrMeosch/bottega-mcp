"""Results live as files in the store directory: written there, served from there, kept across a restart
until they expire, and deleted on time."""

from __future__ import annotations

import base64
import errno
import re
import shutil
import stat
import time

import anyio
import httpx2
import psycopg
import pytest

from bottega_mcp.store import WRITE_MARGIN_BYTES
from tests.stubs import ALICE_FILE, ALICE_TOKEN, BOB_TOKEN, Behaviour, mp4
from tests.test_jobs import job_of, video_started

PUBLIC_URL = "https://media.example.org"


def link_path(result) -> str:
    match = re.search(re.escape(PUBLIC_URL) + r"(/images/\S+)", result.text)
    assert match, result.text
    return match.group(1)


def video_handle(result) -> str:
    match = re.search(r"\bvid_[0-9a-f]{10}\b", result.text)
    assert match, result.text
    return match.group(0)


def files(stack) -> dict[str, bytes]:
    """The content of every result in the store directory, by handle (metadata and the link key aside)."""
    return {
        path.name: path.read_bytes()
        for path in stack.store_dir.iterdir()
        if re.fullmatch(r"(img|vid)_[0-9a-f]{10}", path.name)
    }


def remove_store_dir(stack) -> None:
    shutil.rmtree(stack.store_dir)


@pytest.fixture
def linked(stack):
    return stack.start(public_url=PUBLIC_URL)


def test_an_image_result_is_an_owner_only_file(linked):
    result = linked.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert not result.is_error, result.text
    assert files(linked) == {result.handle: base64.b64decode(result.images[0]["data"])}
    for path in linked.store_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name
    assert stat.S_IMODE(linked.store_dir.stat().st_mode) == 0o700


def test_a_video_result_is_a_file_served_from_disk(linked):
    result = linked.client(ALICE_TOKEN).call("generate_video", prompt="x")
    handle = video_handle(result)
    assert files(linked) == {handle: mp4(4096, "video-default")}
    # what the link serves is what is on disk
    (linked.store_dir / handle).write_bytes(mp4(4096, "changed"))
    assert httpx2.get(linked.url + link_path(result)).content == mp4(4096, "changed")


def test_edits_read_the_image_file(linked):
    alice = linked.client(ALICE_TOKEN)
    image = alice.call("generate_image", prompt="x")
    assert not alice.call("edit_image", prompt="y", image=image.handle).is_error
    [edit] = linked.gateway.calls("/images/edits")
    assert edit["images"] == [(linked.store_dir / image.handle).read_bytes()]


def test_a_result_whose_file_is_gone_is_not_available(linked):
    alice = linked.client(ALICE_TOKEN)
    image = alice.call("generate_image", prompt="x", aspect="1:1")
    video = alice.call("generate_video", prompt="x")
    (linked.store_dir / image.handle).unlink()
    (linked.store_dir / video_handle(video)).unlink()
    for reference in (image.handle, "last"):
        result = alice.call("edit_image", prompt="y", image=reference)
        assert result.is_error
        assert "not available" in result.text
    assert httpx2.get(linked.url + link_path(video)).status_code == 404


def test_a_streamed_video_over_the_limit_is_cut_off_and_not_kept(stack):
    # No Content-Length: the limit holds while the bytes arrive, and the download stops there.
    limit = 256 * 1024
    stack.start(public_url=PUBLIC_URL, max_video_bytes=limit)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=32 * 1024 * 1024, chunked=True)
    stack.gateway.behaviours["video-fallback"] = Behaviour(video_bytes=limit, chunked=True)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert "fallback after video-default failed: the model returned a video that is too large" in result.text
    [too_large, fitting] = stack.gateway.jobs.values()
    assert too_large.sent < 8 * 1024 * 1024
    assert fitting.sent == limit
    # only the fallback's video is on disk: the cut-off download left nothing behind
    assert files(stack) == {video_handle(result): mp4(limit, "video-fallback")}


def test_a_failed_video_leaves_no_file(stack):
    stack.start(public_url=PUBLIC_URL, max_video_bytes=1024, video_fallback_model=None)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=4096, chunked=True)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert files(stack) == {}


@pytest.mark.parametrize(
    ("header", "part"),
    [
        (None, slice(None)),
        ("bytes=100000-700000", slice(100000, 700001)),
        ("bytes=262143-262144", slice(262143, 262145)),
        ("bytes=-300000", slice(-300000, None)),
    ],
)
def test_byte_ranges_of_a_large_video(stack, header, part):
    size = 1024 * 1024 + 7
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=size, chunked=True)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    response = httpx2.get(stack.url + link_path(result), headers={"Range": header} if header else {})
    expected = mp4(size, "video-default")[part]
    assert response.status_code == (200 if header is None else 206)
    assert response.headers["content-length"] == str(len(expected))
    assert response.content == expected


def test_scoping_is_unchanged_on_disk(linked):
    alice = linked.client(ALICE_TOKEN, chat_id="chat-1")
    image = alice.call("generate_image", prompt="x")
    for client in (linked.client(BOB_TOKEN), linked.client(ALICE_TOKEN, chat_id="chat-2")):
        for reference in (image.handle, "last"):
            assert client.call("edit_image", prompt="y", image=reference).is_error
    assert linked.gateway.calls("/images/edits") == []


def test_results_survive_a_restart_until_they_expire(stack):
    stack.start(public_url=PUBLIC_URL)
    alice = stack.client(ALICE_TOKEN, chat_id="chat-1")
    image = alice.call("generate_image", prompt="x")
    video = alice.call("generate_video", prompt="x")
    before = files(stack)
    stack.stop()
    assert files(stack) == before
    stack.start(public_url=PUBLIC_URL)
    # links made before the restart still work
    response = httpx2.get(stack.url + link_path(video))
    assert response.status_code == 200
    assert response.content == mp4(4096, "video-default")
    # handles and `last` resolve in the same scope, and only there
    alice = stack.client(ALICE_TOKEN, chat_id="chat-1")
    for reference in (image.handle, "last"):
        assert not alice.call("edit_image", prompt="y", image=reference).is_error
    assert [call["images"] for call in stack.gateway.calls("/images/edits")] == [[before[image.handle]]] * 2
    for client in (stack.client(BOB_TOKEN), stack.client(ALICE_TOKEN, chat_id="chat-2")):
        assert client.call("edit_image", prompt="y", image=image.handle).is_error


def test_results_expire_after_a_restart(stack):
    stack.start(public_url=PUBLIC_URL)
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    stack.stop()
    # a shorter retention on the next start applies to the results already kept
    stack.start(public_url=PUBLIC_URL, store_ttl_seconds=1)
    time.sleep(1.1)
    assert stack.client(ALICE_TOKEN).call("edit_image", prompt="y", image=result.handle).is_error
    stack.stop()
    stack.start(public_url=PUBLIC_URL)
    assert files(stack) == {}


def test_a_configured_link_key_signs_links_across_a_restart(stack):
    key = "k" * 40
    stack.start(public_url=PUBLIC_URL, link_signing_key=key)
    video = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert not (stack.store_dir / "link-signing.key").exists()
    stack.stop()
    stack.start(public_url=PUBLIC_URL, link_signing_key=key)
    assert httpx2.get(stack.url + link_path(video)).status_code == 200
    stack.stop()
    # another key, another signature: the old link no longer opens
    stack.start(public_url=PUBLIC_URL, link_signing_key="o" * 40)
    assert httpx2.get(stack.url + link_path(video)).status_code == 404


def test_expired_results_and_orphans_are_deleted_at_startup(stack):
    stack.start(public_url=PUBLIC_URL)
    kept = stack.client(ALICE_TOKEN).call("generate_image", prompt="kept")
    expired = stack.client(ALICE_TOKEN).call("generate_image", prompt="expired")
    stack.stop()
    with psycopg.connect(stack.database_url, autocommit=True) as connection:
        connection.execute(
            "UPDATE result SET expires_at = now() - interval '1 second' WHERE handle = %s", (expired.handle,)
        )
    leftovers = {
        "img_0123456789": b"content without metadata",
        "vid_0123456789.json": b"{}",
        "img_abcdefabcd.json": b"not json",
        "0123456789abcdef.part": b"interrupted",
    }
    for name, data in leftovers.items():
        (stack.store_dir / name).write_bytes(data)
    foreign = stack.store_dir / "operator-notes.txt"
    foreign.write_text("not ours")
    stack.start(public_url=PUBLIC_URL)
    names = {path.name for path in stack.store_dir.iterdir()}
    assert names == {kept.handle, "link-signing.key", foreign.name}
    alice = stack.client(ALICE_TOKEN)
    assert not alice.call("edit_image", prompt="x", image=kept.handle).is_error
    assert alice.call("edit_image", prompt="x", image="img_0123456789").is_error


def test_a_missing_store_directory_is_created_again(linked):
    alice = linked.client(ALICE_TOKEN)
    remove_store_dir(linked)
    result = alice.call("generate_image", prompt="x")
    assert not result.is_error, result.text
    assert stat.S_IMODE(linked.store_dir.stat().st_mode) == 0o700


@pytest.mark.parametrize("tool", ["generate_image", "generate_video"])
def test_a_store_that_cannot_be_written_is_a_clear_tool_error(linked, tool):
    alice = linked.client(ALICE_TOKEN)
    remove_store_dir(linked)
    linked.store_dir.write_bytes(b"not a directory")
    result = alice.call(tool, prompt="x")
    assert result.is_error
    assert "could not store the result" in result.text


def test_a_store_directory_replaced_by_a_symlink_is_not_used(linked, tmp_path):
    alice = linked.client(ALICE_TOKEN)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    remove_store_dir(linked)
    linked.store_dir.symlink_to(elsewhere)
    result = alice.call("generate_image", prompt="x")
    assert result.is_error
    assert "could not store the result" in result.text
    assert list(elsewhere.iterdir()) == []


MIB = 1024 * 1024


class FullDisk:
    """A volume of `capacity` bytes: the free space reported to the store is what the files in the store
    directory leave, and a download write fails with ENOSPC when it would not fit (unless `refuse_writes` is
    off: then only the reported free space is low, as on a volume that fills up between the check and the
    write)."""

    def __init__(self, stack, monkeypatch, capacity: int, refuse_writes: bool = True) -> None:
        self.stack = stack
        self.capacity = capacity

        def usage(_):
            return type("Usage", (), {"free": self.free()})()

        monkeypatch.setattr("bottega_mcp.store.shutil.disk_usage", usage)
        if not refuse_writes:
            return
        real_open = anyio.open_file
        disk = self

        class Guard:
            def __init__(self, file) -> None:
                self.file = file

            async def __aenter__(self):
                await self.file.__aenter__()
                return self

            async def __aexit__(self, *exc):
                return await self.file.__aexit__(*exc)

            async def write(self, chunk: bytes) -> None:
                if disk.free() < len(chunk):
                    raise OSError(errno.ENOSPC, "No space left on device")
                return await self.file.write(chunk)

        async def guarded_open(path, mode="r", *args, **kwargs):
            return Guard(await real_open(path, mode, *args, **kwargs))

        monkeypatch.setattr("bottega_mcp.gateway.anyio.open_file", guarded_open)

    def free(self) -> int:
        return self.capacity - sum(path.stat().st_size for path in self.stack.store_dir.iterdir())


def test_a_video_that_does_not_fit_deletes_only_the_oldest_results_it_needs(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    old = [video_handle(alice.call("generate_video", prompt=str(n))) for n in range(3)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + 2 * MIB)
    result = alice.call("generate_video", prompt="new")
    assert not result.is_error, result.text
    assert set(files(stack)) == {old[1], old[2], video_handle(result)}


def test_a_video_that_fits_deletes_nothing(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * MIB, chunked=True)
    FullDisk(stack, monkeypatch, 64 * MIB)
    alice = stack.client(ALICE_TOKEN)
    handles = {video_handle(alice.call("generate_video", prompt=str(n))) for n in range(3)}
    assert set(files(stack)) == handles


def test_a_video_is_refused_when_deleting_everything_does_not_make_room(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * MIB, chunked=True)
    FullDisk(stack, monkeypatch, 2 * MIB)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert "could not store" in result.text
    assert files(stack) == {}


def test_a_filling_disk_keeps_pinned_videos_refuses_new_pins_and_still_stores_new_videos(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL, max_image_bytes=MIB, max_video_bytes=4 * MIB)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    pinned = video_handle(alice.call("generate_video", prompt="keep"))
    other = video_handle(alice.call("generate_video", prompt="other"))
    assert not alice.call("pin_result", handle=pinned).is_error
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + 2 * MIB)
    # the result that is not pinned makes room
    made = alice.call("generate_video", prompt="new")
    assert not made.is_error, made.text
    assert set(files(stack)) == {pinned, video_handle(made)}
    # the volume is nearly full: pinning the new video too would take the room the next one needs
    refused = alice.call("pin_result", handle=video_handle(made))
    assert refused.is_error
    assert "Unpin or delete a pinned result first" in refused.text
    # so the next video still stores, in the room of the one that is not pinned, and the pin stays
    again = alice.call("generate_video", prompt="one more")
    assert not again.is_error, again.text
    assert set(files(stack)) == {pinned, video_handle(again)}
    assert other not in files(stack)


def test_an_image_that_does_not_fit_deletes_only_the_oldest_results_it_needs(stack, monkeypatch):
    stack.start()
    alice = stack.client(ALICE_TOKEN)
    first = alice.call("generate_image", prompt="a", aspect="1:1")
    size = len(base64.b64decode(first.images[0]["data"]))
    second = alice.call("generate_image", prompt="b", aspect="1:1")
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + size + WRITE_MARGIN_BYTES - size // 2)
    third = alice.call("generate_image", prompt="c", aspect="1:1")
    assert not third.is_error, third.text
    assert set(files(stack)) == {second.handle, third.handle}


def test_a_video_much_larger_than_the_free_space_deletes_only_the_old_results_it_needs(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    old = [video_handle(alice.call("generate_video", prompt=str(n))) for n in range(4)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + MIB)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=9 * MIB, chunked=True)
    result = alice.call("generate_video", prompt="big")
    assert not result.is_error, result.text
    assert set(files(stack)) == {old[3], video_handle(result)}


def test_a_video_far_larger_than_the_free_space_deletes_only_the_old_results_it_needs(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=2 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    old = [video_handle(alice.call("generate_video", prompt=str(n))) for n in range(12)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + MIB // 2)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=10 * MIB, chunked=True)
    result = alice.call("generate_video", prompt="big")
    assert not result.is_error, result.text
    assert set(files(stack)) == {*old[5:], video_handle(result)}


def test_a_full_disk_in_the_middle_of_a_video_download_does_not_download_it_again(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=2 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    alice.call("generate_video", prompt="old")
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + MIB)
    before = len(stack.gateway.video_calls("content"))
    result = alice.call("generate_video", prompt="new")
    assert not result.is_error, result.text
    assert len(stack.gateway.video_calls("content")) - before == 1
    assert len(stack.gateway.video_calls("create")) == 2


def test_the_video_kept_after_a_full_disk_in_the_middle_is_complete(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=2 * MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    alice.call("generate_video", prompt="old")
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used + MIB)
    result = alice.call("generate_video", prompt="new")
    assert not result.is_error, result.text
    assert files(stack)[video_handle(result)] == mp4(2 * MIB, "video-default")


def start_stuck_video_with_frame(stack, alice) -> str:
    """Start a background video from an attached image on a model that never finishes, so the only write
    that can need room is the frame file; return when the gateway has the job."""
    stack.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    result = alice.call(
        "generate_video", prompt="new", image=f"/api/v1/files/{ALICE_FILE}/content", background=True
    )
    job_id = job_of(result)
    video_started(stack, job_id)
    return job_id


def test_a_start_frame_on_a_full_disk_deletes_the_oldest_results_it_needs(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    old = [video_handle(alice.call("generate_video", prompt=str(n))) for n in range(3)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used, refuse_writes=False)
    job_id = start_stuck_video_with_frame(stack, alice)
    try:
        assert old[0] not in files(stack)
        assert old[2] in files(stack)
    finally:
        alice.call("cancel_job", job_id=job_id)


def test_a_start_frame_keeps_the_free_space_reserve(stack, monkeypatch):
    reserve = WRITE_MARGIN_BYTES + MIB
    stack.start(public_url=PUBLIC_URL, store_min_free_bytes=reserve)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=MIB, chunked=True)
    alice = stack.client(ALICE_TOKEN)
    old = [video_handle(alice.call("generate_video", prompt=str(n))) for n in range(3)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    # The frame fits without deleting anything, but writing it leaves less than the reserve free.
    FullDisk(stack, monkeypatch, used + reserve, refuse_writes=False)
    job_id = start_stuck_video_with_frame(stack, alice)
    try:
        assert old[0] not in files(stack)
        assert old[2] in files(stack)
    finally:
        alice.call("cancel_job", job_id=job_id)


def test_a_start_frame_that_cannot_be_stored_is_a_clear_error_that_names_no_path(stack, monkeypatch):
    stack.start(public_url=PUBLIC_URL)
    alice = stack.client(ALICE_TOKEN)
    FullDisk(stack, monkeypatch, 0)
    result = alice.call("generate_video", prompt="x", image=f"/api/v1/files/{ALICE_FILE}/content")
    assert result.is_error
    assert result.text.endswith("The server could not store the input images (the disk may be full).")
    assert str(stack.store_dir) not in result.text
    assert "frame_" not in result.text
    assert stack.gateway.video_calls("create") == []
    assert [path.name for path in stack.store_dir.iterdir() if path.name.startswith("frame_")] == []
    with psycopg.connect(stack.database_url) as connection:
        assert connection.execute("SELECT state FROM job").fetchall() == [("failed",)]
