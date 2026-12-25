from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import secrets
from collections.abc import Callable, Iterator
from urllib.parse import quote

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from starlette.applications import Starlette

from bottega_mcp.app import create_app
from bottega_mcp.config import Settings
from tests.db_proxy import Proxy
from tests.mcp_client import McpClient
from tests.stubs import TEST_GATEWAY_KEY, GatewayStub, OpenWebUIStub, ServerThread


@dataclasses.dataclass
class Stack:
    """The stubs plus a running bottega-mcp server configured against them."""

    openwebui: OpenWebUIStub
    openwebui_url: str
    gateway: GatewayStub
    gateway_url: str
    servers: ServerThread
    store_dir: pathlib.Path
    database_url: str
    url: str = ""
    settings: Settings | None = None
    app: Starlette | None = None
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
            "database_url": self.database_url,
            "store_dir": str(self.store_dir),
            "store_min_free_bytes": 0,
            # Results are shown in full unless a test lowers these.
            "preview_max_side": 4096,
            "preview_max_bytes": 64 * 1024 * 1024,
        }
        values.update(overrides)
        self.settings = Settings(**values)  # type: ignore[arg-type]
        self.app = create_app(self.settings)
        self.url, self._server = self.servers.serve(self.app)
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


# A PostgreSQL server for the tests that need the database: each test gets a schema of its own, dropped
# after it. Unset, those tests are skipped, except in CI, where they must run.
TEST_DATABASE_ENV = "BOTTEGA_MCP_TEST_DATABASE_URL"


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def database_server() -> str:
    url = os.environ.get(TEST_DATABASE_ENV, "").strip()
    if not url:
        if os.environ.get("CI"):
            pytest.fail(
                f"{TEST_DATABASE_ENV} must be set in CI: the database tests must not be skipped there"
            )
        pytest.skip(f"{TEST_DATABASE_ENV} is not set (a PostgreSQL URL for disposable test schemas)")
    return url


def with_schema(url: str, schema: str) -> str:
    """The URL with `schema` as the only schema its connections use."""
    return url + ("&" if "?" in url else "?") + "options=" + quote(f"-csearch_path={schema}")


@contextlib.contextmanager
def new_schema(server_url: str) -> Iterator[str]:
    """A URL whose connections use a new empty schema, dropped at the end."""
    schema = f"test_{secrets.token_hex(6)}"
    with psycopg.connect(server_url, autocommit=True) as connection:
        connection.execute(f"CREATE SCHEMA {schema}")
    try:
        yield with_schema(server_url, schema)
    finally:
        with psycopg.connect(server_url, autocommit=True) as connection:
            connection.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def database_url(database_server: str) -> Iterator[str]:
    with new_schema(database_server) as url:
        yield url


@pytest.fixture(scope="session")
def servers() -> Iterator[ServerThread]:
    thread = ServerThread()
    yield thread
    thread.close()


@pytest.fixture(scope="session")
def stub_urls(servers: ServerThread) -> Iterator[tuple[OpenWebUIStub, str, GatewayStub, str]]:
    openwebui, gateway = OpenWebUIStub(), GatewayStub()
    # A delayed answer nobody waits for any more (a cancelled call's) must not hold up the end of the run.
    openwebui_url, openwebui_server = servers.serve(openwebui.app(), graceful_seconds=1)
    gateway_url, gateway_server = servers.serve(gateway.app(), graceful_seconds=1)
    yield openwebui, openwebui_url, gateway, gateway_url
    servers.stop(openwebui_server)
    servers.stop(gateway_server)


@pytest.fixture
def stack(
    servers: ServerThread,
    stub_urls: tuple[OpenWebUIStub, str, GatewayStub, str],
    tmp_path: pathlib.Path,
    database_url: str,
) -> Iterator[Stack]:
    openwebui, openwebui_url, gateway, gateway_url = stub_urls
    openwebui.reset()
    gateway.reset()
    stack = Stack(openwebui, openwebui_url, gateway, gateway_url, servers, tmp_path / "store", database_url)
    yield stack
    stack.stop()


@pytest.fixture
def started(stack: Stack) -> Stack:
    return stack.start()


StartFn = Callable[..., Stack]


@pytest.fixture
def proxy(stack) -> Iterator[Proxy]:
    parts = conninfo_to_dict(stack.database_url)
    proxy = Proxy(str(parts.get("host") or "localhost"), int(parts.get("port") or 5432))
    stack.database_url = make_conninfo(stack.database_url, host="127.0.0.1", port=str(proxy.port))
    yield proxy
    proxy.close()
