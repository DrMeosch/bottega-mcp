"""The two tools: schemas, inputs and results."""

from __future__ import annotations

import base64

import pytest

from tests.stubs import ALICE_FILE, ALICE_TEXT_FILE, ALICE_TOKEN, BOB_FILE, Behaviour


@pytest.fixture
def alice(started):
    client = started.client(ALICE_TOKEN, chat_id="chat-1")
    client.initialize()
    return client


def test_tool_list_describes_when_to_use_each_tool(alice):
    tools = {tool["name"]: tool for tool in alice.list_tools()}
    generate, edit = tools["generate_image"], tools["edit_image"]
    assert "edit_image" in generate["description"]
    assert "last" in edit["description"]
    assert "/api/v1/files/" in edit["description"]
    assert generate["inputSchema"]["required"] == ["prompt"]
    assert set(generate["inputSchema"]["properties"]) == {
        "prompt",
        "aspect",
        "quality",
        "reference_images",
        "background",
    }
    assert sorted(edit["inputSchema"]["required"]) == ["image", "prompt"]
    assert set(edit["inputSchema"]["properties"]) == {
        "prompt",
        "image",
        "reference_images",
        "mask",
        "background",
    }
    for tool in (generate, edit):
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert "outputSchema" not in tool


def test_generate_returns_an_image_and_one_text_line(started, alice):
    result = alice.call("generate_image", prompt="a red fox")
    assert not result.is_error
    assert [item["type"] for item in result.content] == ["image", "text"]
    assert result.images[0]["mimeType"] == "image/png"
    assert "\n" not in result.text
    assert result.handle.startswith("img_")
    assert "model-default" in result.text
    [call] = started.gateway.calls("/images/generations")
    assert call["path"] == "/v1/images/generations"
    assert call["model"] == "model-default"
    assert call["prompt"] == "a red fox"
    assert call["user"] == "user-alice"
    assert call["n"] == 1
    assert call["size"] is None


def test_aspect_is_sent_as_a_matching_size(started, alice):
    result = alice.call("generate_image", prompt="a banner", aspect="16:9")
    assert not result.is_error
    [call] = started.gateway.calls()
    width, height = (int(v) for v in call["size"].split("x"))
    assert width > height
    assert abs(width / height - 16 / 9) < 0.05
    assert result.image_size() == (width, height)


def test_unknown_aspect_is_rejected(started, alice):
    result = alice.call("generate_image", prompt="x", aspect="7:3")
    assert result.is_error
    assert started.gateway.requests == []


def test_high_quality_uses_the_quality_model(started, alice):
    result = alice.call("generate_image", prompt="a poster with the text HELLO", quality="high")
    assert not result.is_error
    assert started.gateway.requests[0]["model"] == "model-quality"
    assert "model-quality" in result.text


def test_high_quality_without_a_quality_model_uses_the_default(stack):
    stack.start(quality_model=None)
    client = stack.client(ALICE_TOKEN)
    assert not client.call("generate_image", prompt="x", quality="high").is_error
    assert stack.gateway.requests[0]["model"] == "model-default"


def test_generate_with_references_sends_them_as_images(started, alice):
    first = alice.call("generate_image", prompt="a mascot")
    result = alice.call(
        "generate_image",
        prompt="the mascot on a mug",
        reference_images=[first.handle, f"/api/v1/files/{ALICE_FILE}/content"],
    )
    assert not result.is_error
    call = started.gateway.calls("/images/edits")[0]
    assert call["image_field"] == "image[]"
    assert len(call["images"]) == 2
    assert call["mask"] is None
    assert call["user"] == "user-alice"


def test_edit_last_uses_the_previous_result(started, alice):
    first = alice.call("generate_image", prompt="a house", aspect="3:2")
    edited = alice.call("edit_image", prompt="add snow", image="last")
    assert not edited.is_error
    call = started.gateway.calls("/images/edits")[0]
    assert call["image_field"] == "image"
    assert call["images"] == [_image_of(first)]
    assert edited.handle != first.handle
    assert "model-default" in edited.text
    # `last` now points at the edit
    again = alice.call("edit_image", prompt="add a dog", image="last")
    assert started.gateway.calls("/images/edits")[1]["images"] == [_image_of(edited)]
    assert not again.is_error


def test_edit_by_handle(started, alice):
    first = alice.call("generate_image", prompt="a tree")
    alice.call("generate_image", prompt="a boat")
    result = alice.call("edit_image", prompt="autumn colours", image=first.handle)
    assert not result.is_error
    assert started.gateway.calls("/images/edits")[0]["images"] == [_image_of(first)]


@pytest.mark.parametrize(
    "reference",
    [
        f"/api/v1/files/{ALICE_FILE}/content",
        f"http://localhost:3000/api/v1/files/{ALICE_FILE}/content",
    ],
)
def test_edit_an_attached_file(started, alice, reference):
    result = alice.call("edit_image", prompt="make it blue", image=reference)
    assert not result.is_error, result.text
    [call] = started.gateway.calls("/images/edits")
    assert call["image_sizes"] == [(320, 200)]
    # the file is always fetched from the configured Open WebUI, whatever host the URL names
    assert any(r["path"] == f"/api/v1/files/{ALICE_FILE}/content" for r in started.openwebui.requests)


@pytest.mark.parametrize(
    ("reference", "message"),
    [
        (f"/api/v1/files/{BOB_FILE}/content", "not found"),
        ("/api/v1/files/does-not-exist/content", "not found"),
        (f"/api/v1/files/{ALICE_TEXT_FILE}/content", "not a readable image"),
        ("https://example.org/cat.png", "not an image reference"),
        ("img_0000000000", "not available"),
        ("last", "no earlier image"),
    ],
)
def test_bad_inputs_are_explained(started, alice, reference, message):
    result = alice.call("edit_image", prompt="x", image=reference)
    assert result.is_error
    assert message in result.text
    assert started.gateway.requests == []


def test_empty_prompt_is_rejected(started, alice):
    result = alice.call("generate_image", prompt="   ")
    assert result.is_error
    assert started.gateway.requests == []


def test_too_many_inputs_are_rejected(stack):
    stack.start(max_input_images=2)
    client = stack.client(ALICE_TOKEN)
    first = client.call("generate_image", prompt="x")
    result = client.call(
        "edit_image", prompt="y", image="last", reference_images=[first.handle, first.handle]
    )
    assert result.is_error
    assert "at most 2" in result.text
    assert stack.gateway.calls("/images/edits") == []


def test_result_that_is_only_a_url_is_unusable(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(as_url=True)
    result = alice.call("generate_image", prompt="x")
    assert "model-fallback" in result.text
    assert [c["model"] for c in started.gateway.calls("/images/generations")] == [
        "model-default",
        "model-fallback",
    ]


@pytest.mark.parametrize(
    "reference",
    [
        "LAST",
        f"/api/v1/files/{ALICE_FILE}",
        f"/api/v1/files/{ALICE_FILE}/content/",
        f"/api/v1/files/{ALICE_FILE}/content?v=1",
        f"/prefix/api/v1/files/{ALICE_FILE}/content",
    ],
)
def test_other_spellings_are_refused(started, alice, reference):
    assert not alice.call("generate_image", prompt="x").is_error
    result = alice.call("edit_image", prompt="x", image=reference)
    assert result.is_error
    assert "is not an image reference" in result.text
    assert started.gateway.calls("/images/edits") == []


def _image_of(result) -> bytes:
    """The image a result showed; small results are shown in full, not as a preview."""
    return base64.b64decode(result.images[0]["data"])
