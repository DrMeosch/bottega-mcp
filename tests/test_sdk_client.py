"""The official MCP client can use the server, with the initialize handshake and the newer protocol."""

from __future__ import annotations

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.stubs import ALICE_TOKEN


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_sdk_client(stack, mode):
    started = stack.start(public_url="https://media.example.org")

    async def run() -> tuple[set[str], list[str], bool, list[str]]:
        headers = {"Authorization": f"Bearer {ALICE_TOKEN}", "X-OpenWebUI-Chat-Id": "chat-sdk"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=30) as http,
            Client(streamable_http_client(started.url + "/mcp", http_client=http), mode=mode) as client,
        ):
            tools = await client.list_tools()
            generated = await client.call_tool("generate_image", {"prompt": "a cat"})
            edited = await client.call_tool("edit_image", {"prompt": "a hat", "image": "last"})
            video = await client.call_tool("generate_video", {"prompt": "the cat walks", "image": "last"})
            assert not video.is_error, video.content
            return (
                {tool.name for tool in tools.tools},
                [item.type for item in generated.content],
                bool(edited.is_error),
                [item.type for item in video.content],
            )

    names, kinds, edit_failed, video_kinds = anyio.run(run)
    assert names == {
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
    assert kinds == ["image", "text"]
    assert not edit_failed
    assert video_kinds == ["text"]
    creates = [call for call in started.gateway.requests if call.get("kind", "create") == "create"]
    assert [call["user"] for call in creates] == ["user-alice"] * 3
