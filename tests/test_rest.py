"""The REST routes: each client role, each refusal, the status of each kind of error, and what a result
carries (its cost, its link, never the file itself)."""

from __future__ import annotations

import json
import logging

import httpx2
import psycopg
import pytest

from bottega_mcp.rest import MAX_BODY_BYTES
from bottega_mcp.store import PinUsage, pin_refusal
from tests.rest_support import (
    ADMIN_TOKEN,
    ALICE_PERSONAL_TOKEN,
    JWT_SECRET,
    REST_SETTINGS,
    SERVICE_TOKEN,
    RestClient,
    forwarded_jwt,
    text_of,
)
from tests.stubs import ALICE_ID, ALICE_TOKEN, BOB_ID, BOB_TOKEN, Behaviour

TOOL_URL = "/api/v1/tools/{}"


@pytest.fixture
def rest(stack):
    started = stack.start(**REST_SETTINGS)
    clients: list[RestClient] = []

    def client(token: str | None, **kwargs) -> RestClient:
        made = RestClient(started.url, token, **kwargs)
        clients.append(made)
        return made

    yield started, client
    for made in clients:
        made.close()


def rows(database_url: str, sql: str) -> list[tuple]:
    with psycopg.connect(database_url) as connection:
        return connection.execute(sql).fetchall()


# --- roles ---------------------------------------------------------------------------------------------


def test_a_service_token_acts_for_the_user_open_webui_forwards(rest):
    started, client = rest
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.04")
    service = client(SERVICE_TOKEN, jwt=forwarded_jwt(ALICE_ID), chat_id="chat-7")
    body = service.ok("generate_image", prompt="a red fox")

    result = body["result"]
    assert result["handle"].startswith("img_")
    assert result["cost"] == pytest.approx(0.04)
    assert result["model"] == "model-default"
    assert result["link"].startswith(REST_SETTINGS["public_url"] + "/images/" + result["handle"])
    assert body["job"] == {"job_id": result["job_id"], "tool": "generate_image", "state": "succeeded"}
    assert [block["type"] for block in body["content"]] == ["image", "text"]
    assert "0.04" in text_of(body)
    [job] = service.ok("list_jobs")["data"]["jobs"]
    assert job["cost"] == pytest.approx(0.04)
    [item] = service.ok("list_results")["data"]["results"]
    assert item["cost"] == pytest.approx(0.04)
    [call] = started.gateway.calls("/images/generations")
    assert call["user"] == ALICE_ID

    [(user, chat, tool, caller, cost)] = rows(
        started.database_url, "SELECT user_id, chat_id, tool, caller, cost FROM result"
    )
    assert (user, chat, tool, caller) == (ALICE_ID, "chat-7", "generate_image", "service:openwebui")
    assert float(cost) == pytest.approx(0.04)
    [(job_user, job_caller)] = rows(started.database_url, "SELECT user_id, caller FROM job")
    assert (job_user, job_caller) == (ALICE_ID, "service:openwebui")

    # Alice sees it over MCP, as her own result; Bob does not.
    alice = started.client(ALICE_TOKEN)
    alice.initialize()
    assert result["handle"] in alice.call("list_results").text
    bob = started.client(BOB_TOKEN)
    bob.initialize()
    assert result["handle"] not in bob.call("list_results").text


def test_a_result_without_a_reported_cost_says_null(rest):
    _, client = rest
    body = client(ALICE_PERSONAL_TOKEN).ok("generate_image", prompt="a fox")
    assert body["result"]["cost"] is None
    assert "Cost" not in text_of(body)
    [item] = client(ALICE_PERSONAL_TOKEN).ok("list_results")["data"]["results"]
    assert item["cost"] is None


def test_a_service_token_without_the_user_header_is_refused_clearly(rest):
    started, client = rest
    response = client(SERVICE_TOKEN).call("generate_image", prompt="a fox")
    assert response.status_code == 403
    assert "X-OpenWebUI-User-Jwt" in response.json()["error"]
    assert started.gateway.requests == []
    assert client(SERVICE_TOKEN).call("list_results").status_code == 403


def test_a_personal_token_acts_for_its_own_user_whatever_header_it_sends(rest):
    started, client = rest
    personal = client(ALICE_PERSONAL_TOKEN, jwt=forwarded_jwt(BOB_ID))
    handle = personal.ok("generate_image", prompt="a fox")["result"]["handle"]
    assert rows(started.database_url, "SELECT user_id, caller FROM result") == [
        (ALICE_ID, "user:alice-laptop")
    ]
    assert [item["handle"] for item in personal.ok("list_results")["data"]["results"]] == [handle]
    # Bob's forwarded identity got nothing.
    bob = client(SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID))
    assert bob.ok("list_results")["data"]["results"] == []


def test_only_an_admin_may_name_another_user(rest):
    _, client = rest
    for token, jwt in ((ALICE_PERSONAL_TOKEN, None), (SERVICE_TOKEN, forwarded_jwt(ALICE_ID))):
        for tool in ("list_results", "list_jobs"):
            response = client(token, jwt=jwt).call(tool, user=BOB_ID)
            assert response.status_code == 403, (token, tool)
            assert "admin" in response.json()["error"]
        response = client(token, jwt=jwt).call("delete_jobs", job_ids=["x"], user=BOB_ID)
        assert response.status_code == 403
    # Naming oneself is fine.
    assert client(ALICE_PERSONAL_TOKEN).call("list_results", user=ALICE_ID).status_code == 200


def test_an_admin_sees_and_manages_every_users_results_and_jobs(rest):
    _, client = rest
    alice_handle = client(ALICE_PERSONAL_TOKEN).ok("generate_image", prompt="alice's fox")["result"]["handle"]
    bob = client(SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID))
    bob_body = bob.ok("generate_image", prompt="bob's owl")
    bob_handle, bob_job = bob_body["result"]["handle"], bob_body["job"]["job_id"]

    admin = client(ADMIN_TOKEN)
    everyone = admin.ok("list_results")["data"]["results"]
    assert {(item["handle"], item["user"], item["caller"]) for item in everyone} == {
        (alice_handle, ALICE_ID, "user:alice-laptop"),
        (bob_handle, BOB_ID, "service:openwebui"),
    }
    assert all("link" in item for item in everyone)
    [only_bob] = admin.ok("list_results", user=BOB_ID)["data"]["results"]
    assert only_bob["handle"] == bob_handle
    jobs = admin.ok("list_jobs")["data"]["jobs"]
    assert {job["user"] for job in jobs} == {ALICE_ID, BOB_ID}
    assert all("cost" in job and job["cost"] is None for job in jobs)
    assert [job["job_id"] for job in admin.ok("list_jobs", user=BOB_ID)["data"]["jobs"]] == [bob_job]

    # A user's own items carry no user or caller fields.
    [own] = client(ALICE_PERSONAL_TOKEN).ok("list_results")["data"]["results"]
    assert "user" not in own
    assert "caller" not in own

    checked = admin.ok("check_job", job_id=bob_job, wait_seconds=0)
    assert checked["result"]["handle"] == bob_handle
    deleted = admin.ok("delete_jobs", job_ids=[bob_job])
    assert deleted["data"] == {"deleted": [bob_job], "kept": []}
    assert bob.ok("list_jobs")["data"]["jobs"] == []


def test_a_pin_over_the_limit_is_refused_over_rest_with_a_conflict(stack):
    started = stack.start(**REST_SETTINGS, pin_max_bytes=1)
    alice = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    admin = RestClient(started.url, ADMIN_TOKEN)
    try:
        handle = alice.ok("generate_image", prompt="a fox to keep")["result"]["handle"]
        [(size,)] = rows(started.database_url, "SELECT size_bytes FROM result")
        usage = PinUsage(pinned=0, limit=1)
        for client in (admin, alice):
            refused = client.call("pin_result", handle=handle)
            assert refused.status_code == 409
            assert refused.json() == {"error": f"Error executing tool pin_result: {pin_refusal(usage, size)}"}
        assert rows(started.database_url, "SELECT pinned_at FROM result") == [(None,)]
        # unpinning is always allowed
        assert admin.ok("unpin_result", handle=handle)["data"]["pinned"] is False
        operation = httpx2.get(started.url + "/openapi.json").json()["paths"]["/api/v1/tools/pin_result"]
        assert "409" in operation["post"]["responses"]
    finally:
        alice.close()
        admin.close()


def test_pins_over_rest_reach_only_the_callers_own_results_except_for_an_admin(rest):
    started, client = rest
    alice = client(ALICE_PERSONAL_TOKEN)
    handle = alice.ok("generate_image", prompt="a fox to keep")["result"]["handle"]
    bob = client(SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID))

    refused = bob.call("pin_result", handle=handle)
    assert refused.status_code == 404
    assert handle in refused.json()["error"]
    assert bob.call("pin_result", handle="not-a-handle").status_code == 400

    pinned = alice.ok("pin_result", handle=handle)
    assert pinned["data"] == {"handle": handle, "pinned": True}
    [item] = alice.ok("list_results")["data"]["results"]
    assert item["pinned"] is True

    # An admin acts on any user's result.
    admin = client(ADMIN_TOKEN)
    unpinned = admin.ok("unpin_result", handle=handle)
    assert unpinned["data"]["pinned"] is False
    [item] = alice.ok("list_results")["data"]["results"]
    assert item["pinned"] is False
    assert rows(started.database_url, "SELECT pinned_at, pinned_by FROM result") == [(None, None)]

    admin.ok("pin_result", handle=handle)
    assert rows(started.database_url, "SELECT pinned_by FROM result") == [("admin:ops",)]
    # A gallery link names one user: an admin acting for no user has none.
    assert admin.call("gallery_link").status_code == 403
    assert alice.ok("gallery_link")["data"]["gallery"].startswith(REST_SETTINGS["public_url"])


def test_an_admin_needs_a_forwarded_user_to_make_a_result(rest):
    started, client = rest
    response = client(ADMIN_TOKEN).call("generate_image", prompt="a fox")
    assert response.status_code == 403
    assert started.gateway.requests == []
    body = client(ADMIN_TOKEN, jwt=forwarded_jwt(BOB_ID)).ok("generate_image", prompt="a fox")
    assert rows(started.database_url, "SELECT user_id, caller FROM result") == [(BOB_ID, "admin:ops")]
    assert body["result"]["handle"]


def test_a_cancel_from_another_user_finds_no_job(rest):
    started, client = rest
    started.gateway.behaviours["model-default"] = Behaviour(delay=2.0)
    job = client(ALICE_PERSONAL_TOKEN).ok("generate_image", prompt="a fox", background=True)["job"]
    bob = client(SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID))
    response = bob.call("cancel_job", job_id=job["job_id"])
    assert response.status_code == 404
    assert client(ADMIN_TOKEN).ok("cancel_job", job_id=job["job_id"])["job"]["state"] == "cancelled"


# --- refusals ------------------------------------------------------------------------------------------


def test_without_client_tokens_rest_is_off_but_the_probes_and_docs_answer(stack):
    started = stack.start()
    with httpx2.Client(base_url=started.url) as http:
        for token in (None, ALICE_TOKEN, SERVICE_TOKEN):
            headers = {} if token is None else {"Authorization": f"Bearer {token}"}
            response = http.post(TOOL_URL.format("list_results"), json={}, headers=headers)
            assert response.status_code == 401
            error = response.json()["error"]
            for variable in ("BOTTEGA_MCP_TOKENS", "BOTTEGA_MCP_USER_TOKENS", "BOTTEGA_MCP_ADMIN_TOKENS"):
                assert variable in error
        for path in ("/healthz", "/readyz", "/openapi.json", "/docs", "/metrics"):
            assert http.get(path).status_code == 200, path


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer not-a-configured-token-0000",
        "Basic " + SERVICE_TOKEN,
        f"Bearer {ALICE_TOKEN}",
    ],
)
def test_a_missing_or_unknown_token_is_refused(rest, authorization):
    started, _ = rest
    headers = {} if authorization is None else {"Authorization": authorization}
    response = httpx2.post(started.url + TOOL_URL.format("list_results"), json={}, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "client token" in response.json()["error"]


@pytest.mark.parametrize(
    ("mint", "reason"),
    [
        # Minted when the test runs: one minted at collection could expire before a long run reaches it.
        (lambda: forwarded_jwt(ALICE_ID, expires_in=-5), "expired"),
        (lambda: forwarded_jwt(ALICE_ID, secret="another-secret-of-another-server"), "invalid"),
        (lambda: forwarded_jwt(ALICE_ID, expires_in=None), "invalid"),
        (lambda: forwarded_jwt(ALICE_ID, algorithm="none"), "invalid"),
        (lambda: forwarded_jwt(ALICE_ID, sub="", id=""), "no valid user"),
        (lambda: forwarded_jwt(ALICE_ID, role="pending"), "not active"),
        (lambda: "not.a.jwt", "invalid"),
    ],
)
def test_an_invalid_forwarded_jwt_is_refused(rest, mint, reason):
    started, client = rest
    jwt = mint()
    for token in (SERVICE_TOKEN, ADMIN_TOKEN):
        response = client(token, jwt=jwt).call("list_results")
        assert response.status_code == 401
        assert "X-OpenWebUI-User-Jwt" in response.json()["error"]
        assert reason in response.json()["error"]
    assert started.gateway.requests == []


def test_a_forwarded_jwt_without_a_configured_secret_is_refused(stack):
    started = stack.start(**{**REST_SETTINGS, "openwebui_jwt_secret": None})
    client = RestClient(started.url, SERVICE_TOKEN, jwt=forwarded_jwt(ALICE_ID))
    try:
        response = client.call("list_results")
        assert response.status_code == 401
        assert "BOTTEGA_MCP_OPENWEBUI_JWT_SECRET" in response.json()["error"]
    finally:
        client.close()


def test_the_user_id_comes_from_sub_and_else_from_id(rest):
    started, client = rest
    client(SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID, sub=None, id=BOB_ID)).ok("generate_image", prompt="x")
    assert rows(started.database_url, "SELECT user_id FROM result") == [(BOB_ID,)]


# --- errors and their status ---------------------------------------------------------------------------


def test_request_errors(rest):
    started, client = rest
    alice = client(ALICE_PERSONAL_TOKEN)
    assert alice.call("no_such_tool").status_code == 404
    url = started.url + TOOL_URL.format("list_results")
    headers = {"Authorization": f"Bearer {ALICE_PERSONAL_TOKEN}"}
    for body in (b"{", b"[1]", b'"text"', b"null"):
        response = httpx2.post(url, content=body, headers=headers)
        assert response.status_code == 400, body
        assert "JSON" in response.json()["error"]
    # An empty body is no arguments, as Open WebUI sends for a tool called without any.
    assert httpx2.post(url, content=b"", headers=headers).status_code == 200
    too_large = b'{"prompt": "' + b"x" * MAX_BODY_BYTES + b'"}'
    assert httpx2.post(url, content=too_large, headers=headers).status_code == 413
    response = alice.call("list_results", limit=1000)
    assert response.status_code == 400
    assert response.json()["error"].startswith("Error executing tool list_results: ")


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        ({"image": "img_0123456789"}, 404),
        ({"image": "last"}, 404),
        ({"image": "vid_0123456789"}, 400),
        ({"image": "/api/v1/files/f0a11ce0-0000-4000-8000-000000000001/content"}, 400),
        ({"image": "last", "reference_images": ["x"] * 50}, 400),
    ],
)
def test_input_errors_have_their_status(rest, arguments, status):
    started, client = rest
    response = client(ALICE_PERSONAL_TOKEN).call("edit_image", prompt="make it blue", **arguments)
    assert response.status_code == status, response.text
    assert started.gateway.requests == []


def test_an_open_webui_file_url_needs_the_mcp_endpoint(rest):
    _, client = rest
    response = client(ALICE_PERSONAL_TOKEN).call(
        "edit_image", prompt="x", image="/api/v1/files/f0a11ce0-0000-4000-8000-000000000001/content"
    )
    assert "MCP endpoint" in response.json()["error"]


@pytest.mark.parametrize(("gateway_status", "status"), [(500, 502), (400, 502), (429, 429)])
def test_gateway_errors_have_their_status(rest, gateway_status, status):
    started, client = rest
    for model in ("model-default", "model-fallback"):
        started.gateway.behaviours[model] = Behaviour(mode="http", status=gateway_status)
    response = client(ALICE_PERSONAL_TOKEN).call("generate_image", prompt="a fox")
    assert response.status_code == status, response.text
    assert "Image request failed" in response.json()["error"]
    [job] = client(ALICE_PERSONAL_TOKEN).ok("list_jobs")["data"]["jobs"]
    assert job["state"] == "failed"
    # check_job reports the same failure with the same status.
    assert client(ALICE_PERSONAL_TOKEN).call("check_job", job_id=job["job_id"]).status_code == status


def test_a_gateway_timeout_is_504(stack):
    started = stack.start(**REST_SETTINGS, gateway_timeout=0.3, fallback_model=None)
    started.gateway.behaviours["model-default"] = Behaviour(delay=3.0)
    with_client = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    try:
        response = with_client.call("generate_image", prompt="a fox")
        assert response.status_code == 504, response.text
        assert "timed out" in response.json()["error"]
    finally:
        with_client.close()


def test_an_unreachable_database_is_503(stack, proxy):
    started = stack.start(**REST_SETTINGS)
    client = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    try:
        assert client.call("list_results").status_code == 200
        proxy.cut()
        response = client.call("list_results")
        assert response.status_code == 503, response.text
        assert "database" in response.json()["error"]
        proxy.restore()
    finally:
        client.close()


# --- results come back as links ------------------------------------------------------------------------


def test_a_video_comes_back_as_a_signed_link_never_as_its_bytes(rest):
    started, client = rest
    started.gateway.behaviours["video-default"] = Behaviour(video_bytes=3 * 1024 * 1024, cost="1.2")
    response = client(ALICE_PERSONAL_TOKEN).call("generate_video", prompt="waves")
    assert response.status_code == 200, response.text
    assert len(response.content) < 64 * 1024
    body = response.json()
    result = body["result"]
    assert result["kind"] == "video"
    assert result["size_bytes"] == 3 * 1024 * 1024
    assert result["cost"] == pytest.approx(1.2)
    assert [block["type"] for block in body["content"]] == ["text"]
    link = result["link"].replace(REST_SETTINGS["public_url"], started.url)
    download = httpx2.get(link)
    assert download.status_code == 200
    assert len(download.content) == 3 * 1024 * 1024
    [(cost,)] = rows(started.database_url, "SELECT cost FROM result")
    assert float(cost) == pytest.approx(1.2)


# --- logs ----------------------------------------------------------------------------------------------


def test_tokens_and_jwts_are_never_logged(rest, caplog):
    caplog.set_level(logging.DEBUG)
    started, client = rest
    jwt = forwarded_jwt(ALICE_ID)
    bad_jwt = forwarded_jwt(ALICE_ID, secret="another-secret-of-another-server")
    client(SERVICE_TOKEN, jwt=jwt).ok("generate_image", prompt="a fox")
    client(SERVICE_TOKEN, jwt=bad_jwt).call("list_results")
    client(SERVICE_TOKEN).call("list_results")
    client(ADMIN_TOKEN).ok("list_results")
    client(ALICE_PERSONAL_TOKEN).ok("list_jobs")
    client("wrong-token-wrong-token-wrong-token").call("list_results")
    httpx2.get(started.url + "/metrics", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    httpx2.get(started.url + "/metrics", headers={"Authorization": "Bearer guessed-token-0000000000"})
    logged = caplog.text
    assert "rest tool=generate_image client=service:openwebui status=200" in logged
    for secret in (
        SERVICE_TOKEN,
        ADMIN_TOKEN,
        ALICE_PERSONAL_TOKEN,
        JWT_SECRET,
        jwt,
        bad_jwt,
        jwt.split(".")[1],
        jwt.split(".")[2],
        "wrong-token-wrong-token",
        "guessed-token",
    ):
        assert secret not in logged


def test_a_call_over_mcp_records_open_webui_as_its_caller(rest):
    started, _ = rest
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.02")
    alice = started.client(ALICE_TOKEN, chat_id="chat-1")
    alice.initialize()
    result = alice.call("generate_image", prompt="a fox")
    assert "Cost reported by the gateway: 0.02." in result.text
    [(user, tool, caller)] = rows(started.database_url, "SELECT user_id, tool, caller FROM result")
    assert (user, tool, caller) == (ALICE_ID, "generate_image", "openwebui")
    assert rows(started.database_url, "SELECT caller FROM job") == [("openwebui",)]


@pytest.mark.parametrize("text", ["a\0b", "a\ud83d"])
@pytest.mark.parametrize(
    ("tool", "argument"),
    [("generate_image", "prompt"), ("list_jobs", "before"), ("list_results", "before")],
)
def test_text_the_database_cannot_take_is_refused(rest, tool, argument, text):
    _, client = rest
    alice = client(ALICE_PERSONAL_TOKEN)
    response = alice.http.post(f"/api/v1/tools/{tool}", content=json.dumps({argument: text}))
    assert response.status_code == 400, response.text
    assert "not valid text" in response.json()["error"]


def test_delete_result_deletes_one_of_the_callers_own_results(stack):
    # Without a public URL there is no gallery, so the tool is the only way.
    started = stack.start(**{**REST_SETTINGS, "public_url": None})
    alice = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    bob = RestClient(started.url, SERVICE_TOKEN, jwt=forwarded_jwt(BOB_ID))
    admin = RestClient(started.url, ADMIN_TOKEN)
    try:
        pinned, other, kept = (
            alice.ok("generate_image", prompt=f"fox {number}")["result"]["handle"] for number in range(3)
        )
        alice.ok("pin_result", handle=pinned)
        refused = bob.call("delete_result", handle=pinned)
        assert refused.status_code == 404
        assert refused.json()["error"].replace(pinned, "x") == bob.call(
            "delete_result", handle="img_0000000000"
        ).json()["error"].replace("img_0000000000", "x")
        assert bob.call("delete_result", handle="nope").status_code == 400

        assert alice.ok("delete_result", handle=pinned)["data"] == {"handle": pinned, "deleted": True}
        assert alice.call("delete_result", handle=pinned).status_code == 404
        admin.ok("delete_result", handle=other)
        assert {path.name for path in started.store_dir.iterdir() if path.name.startswith("img_")} == {kept}
        found = rows(
            started.database_url, "SELECT handle, expired_reason, deleted_by FROM result ORDER BY seq"
        )
        assert found == [
            (pinned, "deleted", ALICE_ID),
            (other, "deleted", "admin:ops"),
            (kept, None, None),
        ]
        listed = alice.ok("list_results")["data"]["results"]
        assert [item.get("deleted", False) for item in listed] == [False, True, True]
    finally:
        for client in (alice, bob, admin):
            client.close()
