"""Video capabilities beyond a prompt and a starting frame: a last frame, reference images, extending and
remixing a video. Each is offered only when its setting names models, and reaches the gateway in the form
LiteLLM passes on to Veo (or, for remix, the OpenAI videos API)."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import psycopg
import pytest

from tests.mcp_client import McpClient, ToolResult
from tests.stubs import ALICE_FILE, ALICE_TOKEN, BOB_TOKEN, Behaviour
from tests.test_disk import MIB, FullDisk

PUBLIC_URL = "https://media.example.org"
VIDEO_HANDLE = re.compile(r"\bvid_[0-9a-f]{10}\b")
JOB_ID = re.compile(r"\bjob_[A-Za-z0-9_-]{22}\b")
PNG_HEAD = b"\x89PNG\r\n\x1a\n"
ATTACHED = f"/api/v1/files/{ALICE_FILE}/content"

# Model names of this test's configuration (the defaults name none).
FRAMES = ("video-frames", "video-frames-fallback")
REFERENCES = ("video-references",)
CAPABILITIES = {
    "video_last_frame_models": FRAMES,
    "video_reference_models": REFERENCES,
    "video_max_reference_images": 3,
    "video_extend_models": ("video-default",),
    "video_remix_models": ("video-default",),
}


def start(stack, **overrides: Any):
    return stack.start(**{"public_url": PUBLIC_URL, **CAPABILITIES, **overrides})


@pytest.fixture
def full(stack):
    return start(stack)


@pytest.fixture
def alice(full) -> McpClient:
    return connect(full, ALICE_TOKEN)


def connect(stack, token: str, chat_id: str | None = "chat-1") -> McpClient:
    client = stack.client(token, chat_id=chat_id)
    client.initialize()
    return client


def handle_of(result: ToolResult) -> str:
    assert not result.is_error, result.text
    match = VIDEO_HANDLE.search(result.text)
    assert match, result.text
    return match.group(0)


def error_of(result: ToolResult) -> str:
    assert result.is_error, result.text
    return re.sub(r"^Error executing tool \w+: ", "", result.text)


def query(stack, sql: str, *params: object) -> list[tuple[Any, ...]]:
    with psycopg.connect(stack.database_url, autocommit=True) as connection:
        cursor = connection.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def gateway_id(stack, handle: str) -> str:
    [(video_id,)] = query(stack, "SELECT gateway_video_id FROM result WHERE handle = %s", handle)
    return video_id


def eventually(check, seconds: float = 15):
    deadline = time.monotonic() + seconds
    while not (value := check()):
        if time.monotonic() > deadline:
            raise AssertionError(f"not within {seconds} seconds")
        time.sleep(0.05)
    return value


def input_files(stack) -> list[str]:
    return sorted(path.name for path in stack.store_dir.iterdir() if path.name.startswith("frame_"))


# --- offered only when configured ------------------------------------------------------------------------


def test_without_capability_models_nothing_new_is_offered(stack):
    stack.start(public_url=PUBLIC_URL)
    alice = connect(stack, ALICE_TOKEN)
    tools = {tool["name"]: tool for tool in alice.list_tools()}
    assert "extend_video" not in tools
    assert "remix_video" not in tools
    properties = tools["generate_video"]["inputSchema"]["properties"]
    assert "last_frame" not in properties
    assert "reference_images" not in properties
    assert "last_frame" not in tools["generate_video"]["description"]
    assert "reference_images" not in tools["generate_video"]["description"]


@pytest.mark.parametrize(
    ("arguments", "setting"),
    [
        ({"image": "last", "last_frame": "last"}, "BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS"),
        ({"reference_images": [ATTACHED]}, "BOTTEGA_MCP_VIDEO_REFERENCE_MODELS"),
    ],
)
def test_an_argument_not_configured_is_refused_naming_its_setting(stack, arguments, setting):
    stack.start(public_url=PUBLIC_URL)
    alice = connect(stack, ALICE_TOKEN)
    assert not alice.call("generate_image", prompt="a cat").is_error
    message = error_of(alice.call("generate_video", prompt="x", **arguments))
    assert "does not offer" in message
    assert setting in message
    assert stack.gateway.video_calls() == []


@pytest.mark.parametrize("tool", ["extend_video", "remix_video"])
def test_a_tool_not_configured_is_not_listed_and_not_run(stack, tool):
    stack.start(public_url=PUBLIC_URL)
    alice = connect(stack, ALICE_TOKEN)
    handle = handle_of(alice.call("generate_video", prompt="x"))
    assert tool not in {item["name"] for item in alice.list_tools()}
    assert alice.call(tool, video=handle, prompt="y").is_error
    assert len(stack.gateway.video_calls("create")) == 1
    assert stack.gateway.video_calls("edit") == stack.gateway.video_calls("remix") == []


def test_configured_capabilities_are_listed(full, alice):
    info_tools = {tool["name"]: tool for tool in alice.list_tools()}
    generate = info_tools["generate_video"]
    properties = generate["inputSchema"]["properties"]
    assert {"last_frame", "reference_images"} <= set(properties)
    references = next(item for item in properties["reference_images"]["anyOf"] if item.get("type") == "array")
    assert references["maxItems"] == full.settings.video_max_reference_images
    assert "last_frame" in generate["description"]
    for tool in ("extend_video", "remix_video"):
        schema = info_tools[tool]["inputSchema"]
        assert schema["required"] == ["video", "prompt"]
        assert set(schema["properties"]) == {"video", "prompt", "background"}
        assert "last_video" in info_tools[tool]["description"]


def test_without_a_public_url_extend_and_remix_are_not_offered(stack):
    start(stack, public_url=None)
    alice = connect(stack, ALICE_TOKEN)
    assert not {"generate_video", "extend_video", "remix_video"} & {t["name"] for t in alice.list_tools()}


def test_the_instructions_name_the_offered_tools(stack):
    start(stack)
    instructions = stack.client(ALICE_TOKEN).initialize().get("instructions", "")
    assert "extend_video" in instructions
    assert "remix_video" in instructions
    start(stack, video_extend_models=(), video_remix_models=())
    instructions = stack.client(ALICE_TOKEN).initialize().get("instructions", "")
    assert "extend_video" not in instructions
    assert "remix_video" not in instructions


# --- first and last frame --------------------------------------------------------------------------------


def test_first_and_last_frame_go_in_the_veo_instance(full, alice):
    first = alice.call("generate_image", prompt="a closed bud", aspect="16:9")
    result = alice.call(
        "generate_video",
        prompt="the bud opens",
        image=first.handle,
        last_frame=ATTACHED,
        seconds=8,
        aspect="16:9",
    )
    handle = handle_of(result)
    assert f"Created video {handle} with {FRAMES[0]}." in result.text
    [create] = full.gateway.video_calls("create")
    assert create["content_type"] == "application/json"
    assert (create["model"], create["prompt"], create["seconds"], create["size"]) == (
        FRAMES[0],
        "the bud opens",
        "8",
        "1280x720",
    )
    assert create["user"] == "user-alice"
    assert create["input_reference"] is None
    instance = create["instances"]
    assert set(instance) == {"image", "lastFrame"}
    assert instance["image"]["mimeType"] == "image/png"
    assert instance["image"]["bytesBase64Encoded"][:8] == PNG_HEAD
    assert instance["lastFrame"]["mimeType"] == "image/png"
    assert instance["lastFrame"]["bytesBase64Encoded"][:8] == PNG_HEAD
    assert instance["image"]["bytesBase64Encoded"] != instance["lastFrame"]["bytesBase64Encoded"]
    # the job records references, never image data
    [(arguments,)] = query(full, "SELECT arguments FROM job WHERE tool = 'generate_video'")
    assert arguments["image"] == first.handle
    assert arguments["last_frame"] == f"file:{ALICE_FILE}"
    assert input_files(full) == []


def test_a_last_frame_needs_a_first_frame(full, alice):
    message = error_of(alice.call("generate_video", prompt="x", last_frame=ATTACHED))
    assert "last_frame needs image" in message
    assert full.gateway.video_calls() == []


def test_a_last_frame_video_falls_back_to_the_second_last_frame_model(full, alice):
    full.gateway.behaviours[FRAMES[0]] = Behaviour(mode="failed")
    result = alice.call("generate_video", prompt="x", image=ATTACHED, last_frame=ATTACHED)
    assert not result.is_error, result.text
    assert f"with {FRAMES[1]} (fallback after {FRAMES[0]} failed" in result.text
    first, second = full.gateway.video_calls("create")
    assert [first["model"], second["model"]] == list(FRAMES)
    assert first["instances"] == second["instances"]
    # never the plain video model, which may not take a last frame
    assert full.settings.video_model not in {call["model"] for call in full.gateway.video_calls("create")}


def test_a_last_frame_model_without_a_fallback_has_none(stack):
    start(stack, video_last_frame_models=FRAMES[:1])
    alice = connect(stack, ALICE_TOKEN)
    stack.gateway.behaviours[FRAMES[0]] = Behaviour(mode="failed")
    assert alice.call("generate_video", prompt="x", image=ATTACHED, last_frame=ATTACHED).is_error
    assert [call["model"] for call in stack.gateway.video_calls("create")] == [FRAMES[0]]


# --- reference images ------------------------------------------------------------------------------------


def test_reference_images_go_in_the_veo_instance(full, alice):
    character = alice.call("generate_image", prompt="a fox", aspect="1:1")
    result = alice.call(
        "generate_video", prompt="the fox runs", reference_images=[character.handle, ATTACHED]
    )
    handle = handle_of(result)
    assert f"with {REFERENCES[0]}." in result.text
    [create] = full.gateway.video_calls("create")
    assert create["model"] == REFERENCES[0]
    assert create["content_type"] == "application/json"
    references = create["instances"]["referenceImages"]
    assert set(create["instances"]) == {"referenceImages"}
    assert [item["referenceType"] for item in references] == ["asset", "asset"]
    assert all(item["image"]["bytesBase64Encoded"][:8] == PNG_HEAD for item in references)
    assert all(item["image"]["mimeType"] == "image/png" for item in references)
    [(arguments,)] = query(full, "SELECT arguments FROM job WHERE tool = 'generate_video'")
    assert arguments["reference_images"] == [character.handle, f"file:{ALICE_FILE}"]
    assert query(full, "SELECT model FROM result WHERE handle = %s", handle) == [(REFERENCES[0],)]


def test_reference_images_are_limited_by_the_configuration(stack):
    start(stack, video_max_reference_images=2)
    alice = connect(stack, ALICE_TOKEN)
    [tool] = [tool for tool in alice.list_tools() if tool["name"] == "generate_video"]
    references = tool["inputSchema"]["properties"]["reference_images"]["anyOf"]
    assert next(item for item in references if item.get("type") == "array")["maxItems"] == 2
    message = error_of(alice.call("generate_video", prompt="x", reference_images=[ATTACHED] * 3))
    assert message == "Too many reference_images: at most 2 per video."
    assert stack.gateway.video_calls() == []
    assert not alice.call("generate_video", prompt="x", reference_images=[ATTACHED] * 2).is_error


@pytest.mark.parametrize("frames", [{"image": ATTACHED}, {"image": ATTACHED, "last_frame": ATTACHED}])
def test_reference_images_are_not_combined_with_frames(full, alice, frames):
    message = error_of(alice.call("generate_video", prompt="x", reference_images=[ATTACHED], **frames))
    assert "cannot be combined" in message
    assert full.gateway.video_calls() == []


def test_reference_images_are_scoped_like_any_image_input(full, alice):
    image = alice.call("generate_image", prompt="a fox")
    bob = connect(full, BOB_TOKEN)
    for reference in (image.handle, "last", ATTACHED):
        assert bob.call("generate_video", prompt="x", reference_images=[reference]).is_error
    assert full.gateway.video_calls() == []


def test_a_video_handle_is_no_reference_image(full, alice):
    handle = handle_of(alice.call("generate_video", prompt="x"))
    assert alice.call("generate_video", prompt="y", reference_images=[handle]).is_error
    assert len(full.gateway.video_calls("create")) == 1


# --- extend -------------------------------------------------------------------------------------------------


def test_extend_continues_the_gateway_video_into_a_new_result(full, alice):
    source = handle_of(alice.call("generate_video", prompt="a kite rises"))
    result = alice.call("extend_video", video="last_video", prompt="the kite loops")
    extended = handle_of(result)
    assert extended != source
    assert f"Extended video {extended} with video-default." in result.text
    assert f"{PUBLIC_URL}/images/{extended}?" in result.text
    [edit] = full.gateway.video_calls("edit")
    assert edit["path"] == "/v1/videos/edits"
    assert edit["content_type"] == "application/json"
    assert edit["source_id"] == gateway_id(full, source)
    assert edit["body"]["video"] == {"id": gateway_id(full, source)}
    assert (edit["model"], edit["prompt"], edit["user"]) == ("video-default", "the kite loops", "user-alice")
    # the new video is a result like any other: its own gateway id, job, prompt and link; the source stays
    assert gateway_id(full, extended) not in (None, gateway_id(full, source))
    results = json.loads(alice.call("list_results").text)["results"]
    assert [item["handle"] for item in results] == [extended, source]
    assert results[0]["prompt"] == "the kite loops"
    assert results[0]["link"]
    [(arguments,)] = query(full, "SELECT arguments FROM job WHERE tool = 'extend_video'")
    assert arguments == {"video": source, "prompt": "the kite loops"}
    # `last_video` is now the extended one
    assert not alice.call("extend_video", video="last_video", prompt="again").is_error
    assert full.gateway.video_calls("edit")[1]["source_id"] == gateway_id(full, extended)


@pytest.mark.parametrize("tool", ["extend_video", "remix_video"])
def test_a_video_made_from_a_video_is_kept_like_a_generated_one(full, alice, tool):
    full.gateway.behaviours["video-default"] = Behaviour(cost="0.5")
    source = handle_of(alice.call("generate_video", prompt="a kite rises"))
    made = handle_of(alice.call(tool, video=source, prompt="the kite loops"))
    row = (
        "SELECT user_id, chat_id, kind, model, cost, expires_at - created_at, job_id IS NOT NULL"
        " FROM result WHERE handle = %s"
    )
    [made_row], [source_row] = query(full, row, made), query(full, row, source)
    assert made_row == source_row


def test_extend_by_handle_in_the_background(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    started = alice.call("extend_video", video=source, prompt="y", background=True)
    job_id = JOB_ID.search(started.text)
    assert job_id, started.text
    checked = alice.call("check_job", job_id=job_id.group(0), wait_seconds=30)
    assert checked.content[0]["text"] == f"Job {job_id.group(0)} (extend_video) succeeded."
    assert "Extended video vid_" in checked.text


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("last", "is an image"),
        ("img_0123456789", "is an image"),
        ("a video", "not a video reference"),
        ("vid_0123456789", "is not available"),
    ],
)
def test_extend_needs_a_video_of_this_server(full, alice, reference, expected):
    assert expected in error_of(alice.call("extend_video", video=reference, prompt="y"))
    assert full.gateway.video_calls() == []


def test_without_an_earlier_video_last_video_is_explained(full, alice):
    assert "no earlier video" in error_of(alice.call("extend_video", video="last_video", prompt="y"))


def test_extend_is_scoped_to_the_owner_and_chat(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    for client in (connect(full, BOB_TOKEN), connect(full, ALICE_TOKEN, chat_id="chat-2")):
        assert "is not available" in error_of(client.call("extend_video", video=source, prompt="y"))
        assert "no earlier video" in error_of(client.call("extend_video", video="last_video", prompt="y"))
    assert full.gateway.video_calls("edit") == []


def test_an_expired_video_cannot_be_extended(stack):
    start(stack)
    alice = connect(stack, ALICE_TOKEN)
    source = handle_of(alice.call("generate_video", prompt="x"))
    stack.stop()
    start(stack, store_ttl_seconds=1)
    time.sleep(1.1)
    alice = connect(stack, ALICE_TOKEN)
    assert "is not available" in error_of(alice.call("extend_video", video=source, prompt="y"))
    assert stack.gateway.video_calls("edit") == []


def test_a_video_kept_across_a_restart_can_be_extended(stack):
    start(stack)
    source = handle_of(connect(stack, ALICE_TOKEN).call("generate_video", prompt="yesterday"))
    stack.stop()
    start(stack)
    result = connect(stack, ALICE_TOKEN).call("extend_video", video=source, prompt="today")
    assert not result.is_error, result.text
    [edit] = stack.gateway.video_calls("edit")
    assert edit["source_id"] == gateway_id(stack, source)


def test_a_video_whose_gateway_id_is_unknown_cannot_be_extended(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    query(full, "UPDATE result SET gateway_video_id = NULL WHERE handle = %s", source)
    message = error_of(alice.call("extend_video", video=source, prompt="y"))
    assert f"Video {source} cannot be extended: the gateway's id of it is not known" in message
    assert full.gateway.video_calls("edit") == []


def test_a_video_the_gateway_no_longer_has_is_a_clear_error(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    full.gateway.jobs.clear()
    message = error_of(alice.call("extend_video", video=source, prompt="y"))
    assert "video-default" in message
    assert "404" in message
    [edit] = full.gateway.video_calls("edit")
    assert edit["source_id"] == gateway_id(full, source)


def test_a_video_of_a_model_that_cannot_extend_is_refused_naming_the_setting(full, alice):
    full.gateway.behaviours["video-default"] = Behaviour(mode="failed")
    source = alice.call("generate_video", prompt="x")
    assert "with video-fallback" in source.text
    message = error_of(alice.call("extend_video", video=handle_of(source), prompt="y"))
    assert "was made with video-fallback" in message
    assert "BOTTEGA_MCP_VIDEO_EXTEND_MODELS" in message
    assert full.gateway.video_calls("edit") == []


def test_a_failed_extension_does_not_fall_back(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    full.gateway.behaviours["video-default"] = Behaviour(mode="failed")
    message = error_of(alice.call("extend_video", video=source, prompt="y"))
    assert "video-default" in message
    assert len(full.gateway.video_calls("edit")) == 1
    assert len(full.gateway.video_calls("create")) == 1


def test_an_extension_running_at_a_restart_is_finished_by_the_next_start(full, alice):
    source = handle_of(alice.call("generate_video", prompt="x"))
    full.gateway.behaviours["video-default"] = Behaviour(seconds=2)
    job_id = JOB_ID.search(alice.call("extend_video", video=source, prompt="y", background=True).text)
    assert job_id
    job_id = job_id.group(0)
    video_id = eventually(lambda: query(full, "SELECT gateway_video_id FROM job WHERE id = %s", job_id)[0][0])
    full.stop()
    assert query(full, "SELECT state FROM job WHERE id = %s", job_id) == [("running",)]

    start(full)
    alice = connect(full, ALICE_TOKEN)
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert checked.content[0]["text"] == f"Job {job_id} (extend_video) succeeded."
    extended = handle_of(checked)
    # never started twice: one extension, downloaded once by the next start
    assert len(full.gateway.video_calls("edit")) == 1
    assert gateway_id(full, extended) == video_id


# --- remix --------------------------------------------------------------------------------------------------


def test_remix_uses_the_remix_endpoint_of_the_gateway_video(full, alice):
    source = handle_of(alice.call("generate_video", prompt="a city by day"))
    result = alice.call("remix_video", video=source, prompt="at night")
    remixed = handle_of(result)
    assert f"Remixed video {remixed} with video-default." in result.text
    [remix] = full.gateway.video_calls("remix")
    video_id = gateway_id(full, source)
    # the opaque id reaches the gateway unchanged, as one path segment
    assert remix["source_id"] == video_id
    assert remix["path"].endswith("/remix")
    assert (remix["prompt"], remix["user"]) == ("at night", "user-alice")
    assert remixed != source


def test_a_gateway_without_remix_for_the_model_is_a_clear_error(full, alice):
    full.gateway.behaviours["video-default"] = Behaviour(endpoints=("edits",))
    source = handle_of(alice.call("generate_video", prompt="x"))
    message = error_of(alice.call("remix_video", video=source, prompt="y"))
    assert "remix is not supported" in message
    assert len(full.gateway.video_calls("create")) == 1


# --- input files: kept for a restart, written like results ----------------------------------------------


def test_a_resumed_last_frame_video_falls_back_with_both_frames(full, alice):
    full.gateway.behaviours[FRAMES[0]] = Behaviour(mode="stuck")
    image = alice.call("generate_image", prompt="an end")
    job_id = JOB_ID.search(
        alice.call(
            "generate_video", prompt="x", image=ATTACHED, last_frame=image.handle, background=True
        ).text
    )
    assert job_id
    job_id = job_id.group(0)
    video_id = eventually(lambda: query(full, "SELECT gateway_video_id FROM job WHERE id = %s", job_id)[0][0])
    frame = f"frame_{job_id}"
    assert input_files(full) == [frame, f"{frame}.last_frame"]
    full.stop()
    full.gateway.jobs[video_id].behaviour = Behaviour(mode="failed")

    start(full)
    alice = connect(full, ALICE_TOKEN)
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not checked.is_error, checked.text
    assert f"fallback after {FRAMES[0]} failed" in checked.text
    first, fallback = full.gateway.video_calls("create")
    assert fallback["model"] == FRAMES[1]
    assert fallback["instances"] == first["instances"]
    assert input_files(full) == []


def test_reference_input_files_are_kept_while_the_job_runs(full, alice):
    full.gateway.behaviours[REFERENCES[0]] = Behaviour(mode="stuck")
    job_id = JOB_ID.search(
        alice.call("generate_video", prompt="x", reference_images=[ATTACHED, ATTACHED], background=True).text
    )
    assert job_id
    frame = f"frame_{job_id.group(0)}"
    eventually(lambda: query(full, "SELECT gateway_video_id FROM job WHERE id = %s", job_id.group(0))[0][0])
    assert input_files(full) == [f"{frame}.reference-1", f"{frame}.reference-2"]
    assert not alice.call("cancel_job", job_id=job_id.group(0)).is_error
    eventually(lambda: input_files(full) == [])


def test_every_input_file_makes_room_on_a_full_disk(stack, monkeypatch):
    start(stack)
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=MIB, chunked=True)
    alice = connect(stack, ALICE_TOKEN)
    old = [handle_of(alice.call("generate_video", prompt=str(n))) for n in range(4)]
    used = sum(path.stat().st_size for path in stack.store_dir.iterdir())
    FullDisk(stack, monkeypatch, used, refuse_writes=False)
    stack.gateway.behaviours[REFERENCES[0]] = Behaviour(mode="stuck")
    started = alice.call("generate_video", prompt="new", reference_images=[ATTACHED] * 3, background=True)
    job_id = JOB_ID.search(started.text)
    assert job_id, started.text
    try:
        eventually(
            lambda: query(stack, "SELECT gateway_video_id FROM job WHERE id = %s", job_id.group(0))[0][0]
        )
        assert old[0] not in {path.name for path in stack.store_dir.iterdir()}
    finally:
        alice.call("cancel_job", job_id=job_id.group(0))
