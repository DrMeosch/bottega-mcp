"""Handles and `last` are scoped per user, and per chat when Open WebUI forwards the chat id."""

from __future__ import annotations

import base64

from tests.stubs import ALICE_TOKEN, BOB_TOKEN


def test_another_user_cannot_use_a_handle(started):
    alice = started.client(ALICE_TOKEN)
    bob = started.client(BOB_TOKEN)
    handle = alice.call("generate_image", prompt="a secret").handle
    result = bob.call("edit_image", prompt="x", image=handle)
    assert result.is_error
    assert "not available" in result.text
    assert bob.call("edit_image", prompt="x", image="last").is_error
    assert not alice.call("edit_image", prompt="x", image=handle).is_error


def test_handles_are_scoped_per_chat(started):
    chat_a = started.client(ALICE_TOKEN, chat_id="chat-a")
    chat_b = started.client(ALICE_TOKEN, chat_id="chat-b")
    handle = chat_a.call("generate_image", prompt="a").handle
    assert chat_b.call("edit_image", prompt="x", image=handle).is_error
    assert chat_b.call("edit_image", prompt="x", image="last").is_error
    assert not chat_a.call("edit_image", prompt="x", image=handle).is_error


def test_last_is_per_chat(started):
    chat_a = started.client(ALICE_TOKEN, chat_id="chat-a")
    chat_b = started.client(ALICE_TOKEN, chat_id="chat-b")
    a = chat_a.call("generate_image", prompt="a")
    b = chat_b.call("generate_image", prompt="b")
    assert not chat_a.call("edit_image", prompt="x", image="last").is_error
    assert not chat_b.call("edit_image", prompt="x", image="last").is_error
    edits = started.gateway.calls("/images/edits")
    assert edits[0]["images"] == [_data(a)]
    assert edits[1]["images"] == [_data(b)]


def test_without_a_chat_id_handles_are_scoped_per_user(started):
    first = started.client(ALICE_TOKEN)
    second = started.client(ALICE_TOKEN)
    handle = first.call("generate_image", prompt="a").handle
    assert not second.call("edit_image", prompt="x", image=handle).is_error
    assert not second.call("edit_image", prompt="x", image="last").is_error
    # a chat-scoped client does not see the user-wide images
    assert started.client(ALICE_TOKEN, chat_id="chat-a").call("edit_image", prompt="x", image=handle).is_error


def test_chat_id_header_name_is_configurable(stack):
    stack.start(chat_id_header="X-Chat")
    client_a = stack.client(ALICE_TOKEN)
    client_a._http.headers["X-Chat"] = "chat-a"
    client_b = stack.client(ALICE_TOKEN)
    client_b._http.headers["X-Chat"] = "chat-b"
    handle = client_a.call("generate_image", prompt="a").handle
    assert client_b.call("edit_image", prompt="x", image=handle).is_error


def _data(result) -> bytes:
    return base64.b64decode(result.images[0]["data"])
