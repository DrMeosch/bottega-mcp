"""A minimal MCP client over Streamable HTTP, speaking the initialize handshake like Open WebUI does."""

from __future__ import annotations

import base64
import io
import itertools
import json
from dataclasses import dataclass
from typing import Any

import httpx2
from PIL import Image

PROTOCOL_VERSION = "2025-06-18"


class McpError(Exception):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(error.get("message"))
        self.error = error


@dataclass
class ToolResult:
    is_error: bool
    content: list[dict[str, Any]]

    @property
    def text(self) -> str:
        return "\n".join(item["text"] for item in self.content if item["type"] == "text")

    @property
    def images(self) -> list[dict[str, Any]]:
        return [item for item in self.content if item["type"] == "image"]

    def image_size(self, index: int = 0) -> tuple[int, int]:
        data = base64.b64decode(self.images[index]["data"])
        with Image.open(io.BytesIO(data)) as image:
            return image.size

    @property
    def handle(self) -> str:
        for word in self.text.replace(".", " ").split():
            if word.startswith("img_"):
                return word
        raise AssertionError(f"no handle in {self.text!r}")


class McpClient:
    def __init__(
        self, base_url: str, *, token: str | None, chat_id: str | None = None, timeout: float = 30
    ) -> None:
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if chat_id is not None:
            headers["X-OpenWebUI-Chat-Id"] = chat_id
        self._http = httpx2.Client(base_url=base_url, headers=headers, timeout=timeout)
        self._ids = itertools.count(1)

    def post(self, payload: dict[str, Any], *, protocol: bool = True) -> httpx2.Response:
        headers = {"MCP-Protocol-Version": PROTOCOL_VERSION} if protocol else {}
        return self._http.post("/mcp", json=payload, headers=headers)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            payload["params"] = params
        response = self.post(payload, protocol=method != "initialize")
        response.raise_for_status()
        body = answer(response, payload["id"])
        if "error" in body:
            raise McpError(body["error"])
        return body["result"]

    def initialize(self) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
        )
        response = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert response.status_code == 202, response.text
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        return self.request("tools/list")["tools"]

    def call(self, name: str, **arguments: Any) -> ToolResult:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        return ToolResult(is_error=bool(result.get("isError")), content=result["content"])

    def close(self) -> None:
        self._http.close()


def answer(response: httpx2.Response, request_id: int) -> dict[str, Any]:
    """The JSON-RPC answer to request `request_id`, which the server sends as a stream of SSE events."""
    content_type = response.headers.get("content-type", "")
    assert content_type.startswith("text/event-stream"), f"not an SSE stream: {content_type}: {response.text}"
    messages = []
    for event in response.text.replace("\r\n", "\n").split("\n\n"):
        lines = event.split("\n")
        data = [line.removeprefix("data:").removeprefix(" ") for line in lines if line.startswith("data:")]
        if data:
            messages.append(json.loads("\n".join(data)))
    answers = [message for message in messages if message.get("id") == request_id]
    assert len(answers) == 1, f"expected one answer to request {request_id}: {messages}"
    return answers[0]
