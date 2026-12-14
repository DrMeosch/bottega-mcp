"""Results live as files in the store directory: written there, served from there, deleted on time."""

from __future__ import annotations

import base64
import re
import stat

import httpx2
import pytest

from tests.stubs import ALICE_TOKEN, BOB_TOKEN, Behaviour, mp4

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
    return {path.name: path.read_bytes() for path in stack.store_dir.iterdir()}


@pytest.fixture
def linked(stack):
    return stack.start(public_url=PUBLIC_URL)


def test_an_image_result_is_an_owner_only_file(linked):
    result = linked.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert not result.is_error, result.text
    assert files(linked) == {result.handle: base64.b64decode(result.images[0]["data"])}
    mode = (linked.store_dir / result.handle).stat().st_mode
    assert stat.S_IMODE(mode) == 0o600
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


def test_results_do_not_outlive_the_server(stack):
    stack.start(public_url=PUBLIC_URL)
    alice = stack.client(ALICE_TOKEN)
    alice.call("generate_image", prompt="x")
    alice.call("generate_video", prompt="x")
    assert len(files(stack)) == 2
    stack.stop()
    assert files(stack) == {}


def test_leftovers_are_deleted_at_startup(stack):
    stack.store_dir.mkdir(mode=0o700)
    (stack.store_dir / "img_0123456789").write_bytes(b"old result")
    (stack.store_dir / "vid_0123456789").write_bytes(b"old video")
    (stack.store_dir / "0123456789abcdef.part").write_bytes(b"interrupted")
    stack.start(public_url=PUBLIC_URL)
    assert files(stack) == {}
    result = stack.client(ALICE_TOKEN).call("edit_image", prompt="x", image="img_0123456789")
    assert result.is_error


def test_a_missing_store_directory_is_created_again(linked):
    alice = linked.client(ALICE_TOKEN)
    linked.store_dir.rmdir()
    result = alice.call("generate_image", prompt="x")
    assert not result.is_error, result.text
    assert stat.S_IMODE(linked.store_dir.stat().st_mode) == 0o700


@pytest.mark.parametrize("tool", ["generate_image", "generate_video"])
def test_a_store_that_cannot_be_written_is_a_clear_tool_error(linked, tool):
    alice = linked.client(ALICE_TOKEN)
    linked.store_dir.rmdir()
    linked.store_dir.write_bytes(b"not a directory")
    result = alice.call(tool, prompt="x")
    assert result.is_error
    assert "could not store the result" in result.text


def test_a_store_directory_replaced_by_a_symlink_is_not_used(linked, tmp_path):
    alice = linked.client(ALICE_TOKEN)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    linked.store_dir.rmdir()
    linked.store_dir.symlink_to(elsewhere)
    result = alice.call("generate_image", prompt="x")
    assert result.is_error
    assert "could not store the result" in result.text
    assert list(elsewhere.iterdir()) == []
