"""generate_video: the videos API (create, wait, download), fallback, inputs, limits and links."""

from __future__ import annotations

import base64
import re

import httpx2
import pytest

from bottega_mcp import videos
from tests.mcp_client import McpClient
from tests.stubs import (
    ALICE_API_KEY,
    ALICE_FILE,
    ALICE_TOKEN,
    BOB_TOKEN,
    Behaviour,
    mp4,
)

PUBLIC_URL = "https://media.example.org"


@pytest.fixture
def started(stack):
    return stack.start(public_url=PUBLIC_URL)


@pytest.fixture
def alice(started):
    client = started.client(ALICE_TOKEN, chat_id="chat-1")
    client.initialize()
    return client


def video_handle(result) -> str:
    match = re.search(r"\bvid_[0-9a-f]{10}\b", result.text)
    assert match, result.text
    return match.group(0)


def models(stack) -> list[str]:
    return [str(call["model"]) for call in stack.gateway.video_calls("create")]


def link_path(result) -> str:
    match = re.search(re.escape(PUBLIC_URL) + r"(/images/\S+)", result.text)
    assert match, result.text
    return match.group(1)


# --- the tool --------------------------------------------------------------------------------------------


def test_tool_is_listed_with_its_arguments(started, alice):
    tools = {tool["name"]: tool for tool in alice.list_tools()}
    video = tools["generate_video"]
    schema = video["inputSchema"]
    assert schema["required"] == ["prompt"]
    assert set(schema["properties"]) == {"prompt", "image", "aspect", "seconds", "background"}
    assert "outputSchema" not in video
    assert "generate_image" in video["description"]
    assert "last" in video["description"]
    assert "/api/v1/files/" in video["description"]
    seconds = next(item for item in schema["properties"]["seconds"]["anyOf"] if item.get("type") == "integer")
    assert seconds["maximum"] == started.settings.video_max_seconds
    aspect = next(item for item in schema["properties"]["aspect"]["anyOf"] if "enum" in item)
    assert set(aspect["enum"]) == {"16:9", "9:16"}
    # the image tools are unchanged
    assert set(tools) == {
        "generate_image",
        "edit_image",
        "generate_video",
        "check_job",
        "cancel_job",
        "list_jobs",
        "delete_jobs",
        "list_results",
        "pin_result",
        "unpin_result",
        "delete_result",
        "retry_with_fallback",
        "gallery_link",
    }


def test_tool_is_not_offered_without_a_video_model(stack):
    stack.start(video_model=None, video_fallback_model=None)
    client = stack.client(ALICE_TOKEN)
    info = client.initialize()
    assert {tool["name"] for tool in client.list_tools()} == {
        "edit_image",
        "generate_image",
        "check_job",
        "cancel_job",
        "list_jobs",
        "delete_jobs",
        "list_results",
        "pin_result",
        "unpin_result",
        "delete_result",
        "retry_with_fallback",
    }
    assert "generate_video" not in info.get("instructions", "")
    result = client.call("generate_video", prompt="a wave")
    assert result.is_error
    assert stack.gateway.requests == []


# --- the videos API ----------------------------------------------------------------------------------------


def test_generate_creates_waits_and_downloads(started, alice):
    result = alice.call("generate_video", prompt="a paper boat on a river")
    assert not result.is_error, result.text
    assert [item["type"] for item in result.content] == ["text"]
    assert "\n" not in result.text
    handle = video_handle(result)
    assert f"Created video {handle} with video-default." in result.text
    [create] = started.gateway.video_calls("create")
    assert create["path"] == "/v1/videos"
    assert create["content_type"] == "application/json"
    assert create["model"] == "video-default"
    assert create["prompt"] == "a paper boat on a river"
    assert create["user"] == "user-alice"
    assert create["size"] is None
    assert create["seconds"] is None
    assert create["headers"]["authorization"] == "Bearer test-gateway-key"
    job_id = next(iter(started.gateway.jobs))
    statuses = started.gateway.video_calls("status")
    # the job reports in_progress twice before it completes
    assert len(statuses) == 3
    [content] = started.gateway.video_calls("content")
    # the opaque id reaches the gateway unchanged, escaped as one path segment
    assert {call["video_id"] for call in [*statuses, content]} == {job_id}


def test_without_a_public_url_video_generation_is_not_offered(stack, caplog):
    with caplog.at_level("WARNING"):
        stack.start(public_url=None)
    client = stack.client(ALICE_TOKEN)
    info = client.initialize()
    assert "generate_video" not in {tool["name"] for tool in client.list_tools()}
    assert "video" not in info.get("instructions", "").lower()
    assert "BOTTEGA_MCP_PUBLIC_URL" in caplog.text


@pytest.mark.parametrize(("aspect", "size"), [("16:9", "1280x720"), ("9:16", "720x1280")])
def test_aspect_and_seconds_are_sent(started, alice, aspect, size):
    result = alice.call("generate_video", prompt="x", aspect=aspect, seconds=4)
    assert not result.is_error, result.text
    [create] = started.gateway.video_calls("create")
    assert create["size"] == size
    assert create["seconds"] == "4"


@pytest.mark.parametrize(
    "arguments",
    [
        {"aspect": "1:1"},
        {"seconds": 0},
        {"seconds": "many"},
        {"prompt": "   "},
    ],
)
def test_bad_arguments_are_refused(started, alice, arguments):
    result = alice.call("generate_video", **{"prompt": "x", **arguments})
    assert result.is_error
    assert started.gateway.requests == []


def test_seconds_are_bounded_by_the_configuration(started, alice):
    too_long = started.settings.video_max_seconds + 1
    result = alice.call("generate_video", prompt="x", seconds=too_long)
    assert result.is_error
    assert started.gateway.requests == []
    assert not alice.call("generate_video", prompt="x", seconds=started.settings.video_max_seconds).is_error


# --- starting image ----------------------------------------------------------------------------------------


def test_last_image_is_the_starting_frame(started, alice):
    image = alice.call("generate_image", prompt="a lighthouse")
    result = alice.call("generate_video", prompt="waves crash against it", image="last")
    assert not result.is_error, result.text
    [create] = started.gateway.video_calls("create")
    assert create["content_type"].startswith("multipart/form-data")
    assert create["input_reference"] == base64.b64decode(image.images[0]["data"])
    assert create["input_reference_type"] == "image/png"
    assert (create["model"], create["prompt"], create["user"]) == (
        "video-default",
        "waves crash against it",
        "user-alice",
    )


def test_an_attached_file_is_the_starting_frame(started, alice):
    result = alice.call("generate_video", prompt="x", image=f"/api/v1/files/{ALICE_FILE}/content", seconds=6)
    assert not result.is_error, result.text
    [create] = started.gateway.video_calls("create")
    assert create["input_reference"][:8] == b"\x89PNG\r\n\x1a\n"
    assert create["seconds"] == "6"


def test_last_stays_the_last_image_after_a_video(started, alice):
    image = alice.call("generate_image", prompt="a cat")
    alice.call("generate_video", prompt="the cat jumps")
    edited = alice.call("edit_image", prompt="make it a tiger", image="last")
    assert not edited.is_error
    [edit] = started.gateway.calls("/images/edits")
    assert edit["images"] == [base64.b64decode(image.images[0]["data"])]


def test_a_video_is_not_an_image_input(started, alice):
    handle = video_handle(alice.call("generate_video", prompt="x"))
    started.gateway.reset()
    for result in (
        alice.call("generate_video", prompt="y", image=handle),
        alice.call("edit_image", prompt="y", image=handle),
        alice.call("generate_image", prompt="y", reference_images=[handle]),
    ):
        assert result.is_error
        assert "is a video" in result.text
    assert started.gateway.requests == []


def test_image_references_are_scoped(started, alice):
    image = alice.call("generate_image", prompt="a secret")
    bob = started.client(BOB_TOKEN)
    for reference in (image.handle, "last"):
        result = bob.call("generate_video", prompt="x", image=reference)
        assert result.is_error
    assert started.gateway.video_calls() == []
    other_chat = started.client(ALICE_TOKEN, chat_id="chat-2")
    assert other_chat.call("generate_video", prompt="x", image=image.handle).is_error
    assert started.gateway.video_calls() == []


# --- failures and fallback ---------------------------------------------------------------------------------

FAILURES = [
    pytest.param(Behaviour(mode="http", status=402), "HTTP 402", id="create-402"),
    pytest.param(Behaviour(mode="http", status=400), "HTTP 400", id="create-400"),
    pytest.param(Behaviour(mode="failed"), "the video failed: stub failure for video-default", id="failed"),
    pytest.param(Behaviour(mode="empty"), "no video", id="empty"),
    pytest.param(Behaviour(mode="garbage"), "not a video", id="garbage"),
    pytest.param(Behaviour(poll_errors=5, poll_status=404), "HTTP 404", id="status-404"),
]


@pytest.mark.parametrize(("behaviour", "reason"), FAILURES)
def test_failure_falls_back_once_and_says_so(started, alice, behaviour, reason):
    started.gateway.behaviours["video-default"] = behaviour
    result = alice.call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert models(started) == ["video-default", "video-fallback"]
    assert "with video-fallback" in result.text
    assert "fallback after video-default failed" in result.text
    assert reason in result.text
    assert "\n" not in result.text


def test_a_job_that_never_finishes_times_out(stack):
    stack.start(public_url=PUBLIC_URL, video_timeout=0.5)
    stack.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert models(stack) == ["video-default", "video-fallback"]
    assert "no video after 0.5 seconds" in result.text
    assert len(stack.gateway.video_calls("status")) > 3


def test_a_gateway_that_stays_away_is_named_when_the_time_is_up(stack):
    stack.start(public_url=PUBLIC_URL, video_timeout=0.5)
    stack.gateway.behaviours["video-default"] = Behaviour(poll_errors=100_000, poll_status=503)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert models(stack) == ["video-default", "video-fallback"]
    assert "no video after 0.5 seconds (last: HTTP 503" in result.text


@pytest.mark.parametrize(
    "behaviour",
    [
        pytest.param(Behaviour(poll_errors=8, poll_status=503), id="status"),
        pytest.param(Behaviour(poll_errors=8, poll_status=200), id="not-json"),
        pytest.param(Behaviour(content_errors=8), id="download"),
    ],
)
def test_passing_errors_never_start_the_video_again(started, alice, behaviour):
    started.gateway.behaviours["video-default"] = behaviour
    result = alice.call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert models(started) == ["video-default"]
    assert "fallback" not in result.text


def test_both_failing_is_an_error_naming_both(started, alice):
    started.gateway.behaviours["video-default"] = Behaviour(mode="http", status=402)
    started.gateway.behaviours["video-fallback"] = Behaviour(mode="failed")
    result = alice.call("generate_video", prompt="x")
    assert result.is_error
    assert models(started) == ["video-default", "video-fallback"]
    assert "Video request failed: video-default: HTTP 402" in result.text
    assert "fallback video-fallback: the video failed" in result.text


@pytest.mark.parametrize("fallback", [None, "video-default"])
def test_no_fallback_when_none_is_configured(stack, fallback):
    stack.start(public_url=PUBLIC_URL, video_fallback_model=fallback)
    stack.gateway.behaviours["video-default"] = Behaviour(mode="failed")
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert models(stack) == ["video-default"]
    assert "the video failed" in result.text


def test_the_image_fallback_is_never_used_for_videos(stack):
    stack.start(public_url=PUBLIC_URL, video_fallback_model=None)
    stack.gateway.behaviours["video-default"] = Behaviour(mode="http", status=402)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert models(stack) == ["video-default"]
    assert stack.gateway.calls("/images/generations") == []


def test_gateway_auth_errors_are_not_echoed(stack):
    stack.start(public_url=PUBLIC_URL, gateway_api_key="wrong-key", video_fallback_model=None)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert "HTTP 401" in result.text
    assert "Invalid key" not in result.text


@pytest.mark.parametrize("token", [None, ALICE_API_KEY, "not-a-token"])
def test_callers_without_a_valid_token_are_refused(started, token):
    client = McpClient(started.url, token=token)
    response = client.post(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "generate_video", "arguments": {"prompt": "x"}},
        }
    )
    client.close()
    assert response.status_code == 401
    assert started.gateway.requests == []


# --- limits ------------------------------------------------------------------------------------------------


def test_a_video_over_the_size_limit_is_refused(stack):
    stack.start(public_url=PUBLIC_URL, max_video_bytes=2048)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=4096)
    stack.gateway.behaviours["video-fallback"] = Behaviour(video_bytes=2048)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert "fallback after video-default failed: the model returned a video that is too large" in result.text
    assert "with video-fallback" in result.text


def test_a_video_larger_than_the_store_is_not_kept(stack):
    # Only reachable when the store is smaller than the video limit; the configuration refuses that.
    stack.start(public_url=PUBLIC_URL, store_max_bytes=1024, max_video_bytes=4096, video_fallback_model=None)
    result = stack.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert result.is_error
    assert "too large to keep" in result.text


# --- download links ----------------------------------------------------------------------------------------


@pytest.fixture
def linked(stack):
    return stack.start(public_url=PUBLIC_URL)


def test_video_link_when_a_public_url_is_set(linked):
    result = linked.client(ALICE_TOKEN).call("generate_video", prompt="x")
    assert not result.is_error, result.text
    assert "Video link for the user: " + PUBLIC_URL + "/images/vid_" in result.text
    handle = video_handle(result)
    response = httpx2.get(linked.url + link_path(result))
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"] == f'inline; filename="{handle}.mp4"'
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.content == mp4(4096, "video-default")


@pytest.mark.parametrize(
    ("header", "status", "content_range", "part"),
    [
        ("bytes=0-99", 206, "bytes 0-99/4096", slice(0, 100)),
        ("bytes=4000-", 206, "bytes 4000-4095/4096", slice(4000, None)),
        ("bytes=-10", 206, "bytes 4086-4095/4096", slice(4086, None)),
        ("bytes=100-99999", 206, "bytes 100-4095/4096", slice(100, None)),
        ("bytes=5000-", 416, "bytes */4096", None),
        ("bytes=10-5", 200, None, slice(None)),
        ("bytes=0-1,5-6", 200, None, slice(None)),
        ("items=0-1", 200, None, slice(None)),
    ],
)
def test_download_serves_byte_ranges(linked, header, status, content_range, part):
    result = linked.client(ALICE_TOKEN).call("generate_video", prompt="x")
    response = httpx2.get(linked.url + link_path(result), headers={"Range": header})
    assert response.status_code == status
    assert response.headers.get("content-range") == content_range
    if part is not None:
        assert response.content == mp4(4096, "video-default")[part]


def test_video_link_needs_a_valid_signature(linked):
    path = link_path(linked.client(ALICE_TOKEN).call("generate_video", prompt="x"))
    handle = path.split("/")[2].split("?")[0]
    for bad in (
        f"/images/{handle}",
        path.replace("sig=", "sig=0"),
        re.sub(r"exp=\d+", "exp=1", path),
    ):
        assert httpx2.get(linked.url + bad).status_code == 404, bad


def test_image_links_get_a_file_extension(stack):
    stack.start(public_url=PUBLIC_URL, preview_max_side=100)
    stack.gateway.behaviours["model-default"] = Behaviour(size=(300, 200))
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    response = httpx2.get(stack.url + link_path(result))
    assert response.status_code == 200
    assert response.headers["content-disposition"] == f'inline; filename="{result.handle}.png"'


@pytest.mark.parametrize(
    ("data", "mime_type"),
    [
        (mp4(64), "video/mp4"),
        (b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00", "video/quicktime"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01", "video/webm"),
        (b"", None),
        (b"<html>", None),
        (b"\x00\x00\x00\x18ftyp", None),
    ],
)
def test_video_types_are_recognised_by_their_first_bytes(data, mime_type):
    assert videos.mime_type(data) == mime_type
