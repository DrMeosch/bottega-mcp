"""Open WebUI session auth: the forwarded token is validated, refused when bad, and kept private."""

from __future__ import annotations

import httpx2
import pytest

from tests.stubs import ALICE_FILE, ALICE_TOKEN, PENDING_TOKEN

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Basic YWxpY2U6cHc=", "Bearer not-a-valid-token", f"Bearer {PENDING_TOKEN}"],
)
def test_requests_without_a_valid_token_are_refused(started, authorization):
    headers = {"Accept": "application/json, text/event-stream"}
    if authorization is not None:
        headers["Authorization"] = authorization
    response = httpx2.post(started.url + "/mcp", json=INIT, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "error" in response.json()


def test_every_mcp_method_needs_the_token(started):
    client = started.client(None)
    for method in ("initialize", "tools/list", "tools/call"):
        response = client.post({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}})
        assert response.status_code == 401, method
    assert started.gateway.requests == []


def test_valid_token_is_accepted(started):
    client = started.client(ALICE_TOKEN)
    result = client.initialize()
    assert result["serverInfo"]["name"] == "media-mcp"
    assert {tool["name"] for tool in client.list_tools()} == {"generate_image", "edit_image"}


def test_token_is_checked_on_every_request(started):
    client = started.client(ALICE_TOKEN)
    client.initialize()
    client.list_tools()
    checks = [r for r in started.openwebui.requests if r["path"] == "/api/v1/auths/"]
    assert len(checks) == 3  # initialize, the initialized notification, tools/list


def test_a_revoked_token_is_refused_on_the_next_call(started):
    client = started.client(ALICE_TOKEN)
    client.initialize()
    assert not client.call("generate_image", prompt="x").is_error
    del started.openwebui.users[ALICE_TOKEN]
    assert client.post({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}).status_code == 401


def test_unreachable_openwebui_refuses(stack):
    stack.start(openwebui_url="http://127.0.0.1:9")
    response = stack.client(ALICE_TOKEN).post(INIT, protocol=False)
    assert response.status_code == 401


def test_token_goes_only_to_openwebui(started, caplog):
    client = started.client(ALICE_TOKEN, chat_id="chat-1")
    client.initialize()
    generated = client.call("generate_image", prompt="a lighthouse")
    edited = client.call("edit_image", prompt="at night", image=f"/api/v1/files/{ALICE_FILE}/content")
    assert not generated.is_error
    assert not edited.is_error
    assert {r["token"] for r in started.openwebui.requests} == {ALICE_TOKEN}
    for request in started.gateway.requests:
        assert ALICE_TOKEN.encode() not in request["raw"]
        assert all(ALICE_TOKEN not in value for value in request["headers"].values())
    assert ALICE_TOKEN not in caplog.text


def test_health_needs_no_token(started):
    response = httpx2.get(started.url + "/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
