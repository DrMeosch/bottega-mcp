from __future__ import annotations

import dataclasses
import pathlib
from collections.abc import Callable, Iterator

import pytest

from media_mcp.app import create_app
from media_mcp.config import Settings
from tests.mcp_client import McpClient
from tests.stubs import TEST_GATEWAY_KEY, GatewayStub, OpenWebUIStub, ServerThread


@dataclasses.dataclass
class Stack:
    """The stubs plus a running media-mcp server configured against them."""

    openwebui: OpenWebUIStub
    openwebui_url: str
    gateway: GatewayStub
    gateway_url: str
    servers: ServerThread
    store_dir: pathlib.Path
    url: str = ""
    settings: Settings | None = None
    _server: object = None
    _clients: list[McpClient] = dataclasses.field(default_factory=list)

    def start(self, **overrides: object) -> Stack:
        self.stop()
        values: dict[str, object] = {
            "gateway_url": self.gateway_url + "/v1",
            "gateway_api_key": TEST_GATEWAY_KEY,
            "default_model": "model-default",
            "quality_model": "model-quality",
            "mask_model": "model-mask",
            "mask_fallback_model": "model-mask-fallback",
            "fallback_model": "model-fallback",
            "video_model": "video-default",
            "video_fallback_model": "video-fallback",
            # Stub video jobs finish after a few status checks; poll fast.
            "video_poll_interval": 0.01,
            "video_timeout": 10.0,
            "openwebui_url": self.openwebui_url,
            "store_dir": str(self.store_dir),
            "store_min_free_bytes": 0,
            # Results are shown in full unless a test lowers these.
            "preview_max_side": 4096,
            "preview_max_bytes": 64 * 1024 * 1024,
        }
        values.update(overrides)
        self.settings = Settings(**values)  # type: ignore[arg-type]
        self.url, self._server = self.servers.serve(create_app(self.settings))
        return self

    def stop(self) -> None:
        for client in self._clients:
            client.close()
        self._clients.clear()
        if self._server is not None:
            self.servers.stop(self._server)  # type: ignore[arg-type]
            self._server = None

    def client(self, token: str | None, chat_id: str | None = None) -> McpClient:
        client = McpClient(self.url, token=token, chat_id=chat_id)
        self._clients.append(client)
        return client


@pytest.fixture(scope="session")
def servers() -> Iterator[ServerThread]:
    thread = ServerThread()
    yield thread
    thread.close()


@pytest.fixture(scope="session")
def stub_urls(servers: ServerThread) -> Iterator[tuple[OpenWebUIStub, str, GatewayStub, str]]:
    openwebui, gateway = OpenWebUIStub(), GatewayStub()
    openwebui_url, openwebui_server = servers.serve(openwebui.app())
    gateway_url, gateway_server = servers.serve(gateway.app())
    yield openwebui, openwebui_url, gateway, gateway_url
    servers.stop(openwebui_server)
    servers.stop(gateway_server)


@pytest.fixture
def stack(
    servers: ServerThread, stub_urls: tuple[OpenWebUIStub, str, GatewayStub, str], tmp_path: pathlib.Path
) -> Iterator[Stack]:
    openwebui, openwebui_url, gateway, gateway_url = stub_urls
    openwebui.reset()
    gateway.reset()
    stack = Stack(openwebui, openwebui_url, gateway, gateway_url, servers, tmp_path / "store")
    yield stack
    stack.stop()


@pytest.fixture
def started(stack: Stack) -> Stack:
    return stack.start()


StartFn = Callable[..., Stack]
