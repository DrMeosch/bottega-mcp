"""A tool call that takes longer than the client's read timeout still reaches the client.

Open WebUI reads MCP answers with a 300 second read timeout, while a video can take longer. The server
answers a long call as an SSE stream that sends a keep-alive comment every 15 seconds while it runs. Here
the keep-alive comes every half second, so that a 2 second read timeout stands in for Open WebUI's 300
seconds and a 5 second generation for a long video.
"""

from __future__ import annotations

import math

import anyio
import httpx2
import mcp.server._streamable_http_modern as modern_transport
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sse_starlette import EventSourceResponse

from tests.mcp_client import McpClient
from tests.stubs import ALICE_TOKEN, Behaviour

# The read timeout of Open WebUI's MCP client, in seconds.
OPEN_WEBUI_READ_TIMEOUT = 300
READ_TIMEOUT = 2
GENERATION_SECONDS = 5


@pytest.fixture
def slow(stack, monkeypatch):
    # The SDK's keep-alive intervals: for the initialize handshake protocol, and for the 2026-07-28
    # protocol (which also waits this long before it starts the SSE stream).
    monkeypatch.setattr(EventSourceResponse, "DEFAULT_PING_INTERVAL", 0.5)
    monkeypatch.setattr(modern_transport, "_SSE_PING_INTERVAL", 0.5)
    started = stack.start()
    started.gateway.behaviours["model-default"] = Behaviour(delay=GENERATION_SECONDS)
    return started


def test_a_call_longer_than_the_read_timeout_gets_its_result(slow):
    client = McpClient(slow.url, token=ALICE_TOKEN, timeout=READ_TIMEOUT)
    try:
        result = client.call("generate_image", prompt="a lighthouse")
    finally:
        client.close()
    assert not result.is_error, result.text
    assert len(result.images) == 1
    assert result.handle.startswith("img_")


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_open_webuis_client_gets_the_result_of_a_long_call(slow, mode):
    """The official client, set up as Open WebUI sets it up, with its read timeout shortened."""

    async def run() -> tuple[bool, list[str]]:
        headers = {"Authorization": f"Bearer {ALICE_TOKEN}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=READ_TIMEOUT)) as http,
            Client(
                streamable_http_client(slow.url + "/mcp", http_client=http, max_sse_event_size=None),
                mode=mode,
                read_timeout_seconds=30,
            ) as client,
        ):
            result = await client.call_tool(
                "generate_image", {"prompt": "a lighthouse"}, read_timeout_seconds=math.inf
            )
            return bool(result.is_error), [item.type for item in result.content]

    is_error, kinds = anyio.run(run)
    assert not is_error
    assert kinds == ["image", "text"]


def test_keep_alive_comes_well_within_open_webuis_read_timeout():
    assert EventSourceResponse.DEFAULT_PING_INTERVAL <= OPEN_WEBUI_READ_TIMEOUT / 10
    assert modern_transport._SSE_PING_INTERVAL <= OPEN_WEBUI_READ_TIMEOUT / 10
