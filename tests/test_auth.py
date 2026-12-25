"""Open WebUI session auth: the forwarded token is validated, refused when bad, and kept private."""

from __future__ import annotations

import base64
import json

import httpx2
import pytest

from tests.stubs import (
    ALICE_API_KEY,
    ALICE_AUTOMATION_TOKEN,
    ALICE_FILE,
    ALICE_ID,
    ALICE_SUBAGENT_TOKEN,
    ALICE_TOKEN,
    BOB_TOKEN,
    PENDING_TOKEN,
    make_token,
)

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


def _with_payload(token: str, **changes: object) -> str:
    """The token with its payload changed and its signature kept (so the signature no longer matches)."""
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims.update(changes)
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{encoded}.{signature}"


def _post_init(started, authorization: str | None) -> httpx2.Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if authorization is not None:
        headers["Authorization"] = authorization
    return httpx2.post(started.url + "/mcp", json=INIT, headers=headers)


@pytest.mark.parametrize(
    "authorization",
    [
        pytest.param(None, id="no-header"),
        pytest.param("", id="empty"),
        pytest.param("Bearer", id="bearer-without-token"),
        pytest.param("Basic YWxpY2U6cHc=", id="basic"),
        pytest.param("Bearer not-a-valid-token", id="not-a-jwt"),
        pytest.param(f"Bearer {PENDING_TOKEN}", id="pending-account"),
        pytest.param(f"Bearer {make_token(ALICE_ID, key=b'another-key')}", id="wrong-signature"),
        pytest.param(f"Bearer {make_token(ALICE_ID, expires_in=-60)}", id="expired"),
        pytest.param(f"Bearer {make_token(ALICE_ID, 'password-reset')}", id="unknown-token-type"),
        pytest.param(f"Bearer {make_token('user-deleted')}", id="unknown-user"),
        pytest.param(f"Bearer {_with_payload(BOB_TOKEN, id=ALICE_ID)}", id="forged-user-id"),
        pytest.param(f"Bearer {make_token('../users/user-alice')}", id="user-id-with-a-path"),
        pytest.param(f"Bearer {ALICE_API_KEY}", id="api-key"),
    ],
)
def test_requests_without_a_valid_token_are_refused(started, authorization):
    response = _post_init(started, authorization)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "error" in response.json()


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(ALICE_TOKEN, id="session"),
        pytest.param(ALICE_SUBAGENT_TOKEN, id="subagent"),
        pytest.param(ALICE_AUTOMATION_TOKEN, id="automation"),
        pytest.param(make_token(ALICE_ID, None), id="legacy-without-type"),
    ],
)
def test_every_token_type_open_webui_forwards_is_accepted(started, token):
    client = started.client(token)
    assert client.initialize()["serverInfo"]["name"] == "bottega-mcp"
    result = client.call("edit_image", prompt="at night", image=f"/api/v1/files/{ALICE_FILE}/content")
    assert not result.is_error
    assert [call["user"] for call in started.gateway.requests] == [ALICE_ID]


def test_sub_agent_and_automation_turns_act_as_the_same_user(started):
    created = started.client(ALICE_TOKEN, chat_id="chat-1").call("generate_image", prompt="a lighthouse")
    assert not created.is_error
    for token in (ALICE_SUBAGENT_TOKEN, ALICE_AUTOMATION_TOKEN):
        edited = started.client(token, chat_id="chat-1").call("edit_image", prompt="at night", image="last")
        assert not edited.is_error, edited.text
    assert started.client(BOB_TOKEN, chat_id="chat-1").call("edit_image", prompt="x", image="last").is_error


def test_a_pending_account_is_named_in_the_refusal(started):
    response = _post_init(started, f"Bearer {PENDING_TOKEN}")
    assert response.status_code == 401
    assert "account is not active" in response.json()["error"]


def test_an_answer_for_another_user_is_refused(started):
    started.openwebui.users[ALICE_ID] = {"id": "user-someone-else", "role": "user", "name": "Alice"}
    response = _post_init(started, f"Bearer {ALICE_TOKEN}")
    assert response.status_code == 401
    assert response.json()["error"] == "the token could not be checked"


def test_api_keys_are_refused_without_a_call_to_open_webui(started):
    response = _post_init(started, f"Bearer {ALICE_API_KEY}")
    assert response.status_code == 401
    assert started.openwebui.requests == []


JOB_TOOLS = {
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


def test_every_mcp_method_needs_the_token(started):
    client = started.client(None)
    for method in ("initialize", "tools/list", "tools/call"):
        response = client.post({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}})
        assert response.status_code == 401, method
    assert started.gateway.requests == []


def test_valid_token_is_accepted(stack):
    client = stack.start(public_url="https://media.example.org").client(ALICE_TOKEN)
    result = client.initialize()
    assert result["serverInfo"]["name"] == "bottega-mcp"
    assert {tool["name"] for tool in client.list_tools()} == {
        "generate_image",
        "edit_image",
        "generate_video",
        *JOB_TOOLS,
        "gallery_link",
    }


def test_token_is_checked_on_every_request(started):
    client = started.client(ALICE_TOKEN)
    client.initialize()
    client.list_tools()
    checks = [r for r in started.openwebui.requests if r["path"] == f"/api/v1/users/{ALICE_ID}/info"]
    assert len(checks) == 3  # initialize, the initialized notification, tools/list
    assert all(check["token"] == ALICE_TOKEN for check in checks)


def test_a_revoked_token_is_refused_on_the_next_call(started):
    client = started.client(ALICE_TOKEN)
    client.initialize()
    assert not client.call("generate_image", prompt="x").is_error
    started.openwebui.revoke(ALICE_TOKEN)
    assert client.post({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}).status_code == 401


def test_unreachable_openwebui_refuses(stack):
    stack.start(openwebui_url="http://127.0.0.1:9")
    response = stack.client(ALICE_TOKEN).post(INIT, protocol=False)
    # Not a 401: the token may be fine, and the client may send it again.
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert "www-authenticate" not in response.headers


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
