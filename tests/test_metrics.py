"""/metrics (Prometheus) and /readyz (the database and the gateway, each on its own)."""

from __future__ import annotations

import re

import httpx2
import pytest

from media_mcp import healthcheck
from tests.rest_support import ADMIN_TOKEN, ALICE_PERSONAL_TOKEN, REST_SETTINGS, SERVICE_TOKEN, RestClient
from tests.stubs import ALICE_ID, ALICE_TOKEN, Behaviour


def samples(text: str) -> dict[str, float]:
    """The samples of a Prometheus text page: {'name{labels}': value}."""
    found = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            found[name] = float(value)
    return found


def test_metrics_count_calls_jobs_and_spend_without_naming_users_or_tokens(stack):
    started = stack.start(**REST_SETTINGS)
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.25")
    rest = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    try:
        handle = rest.ok("generate_image", prompt="a secret prompt about foxes")["result"]["handle"]
        rest.ok("generate_image", prompt="another fox")
        assert rest.call("check_job", job_id="nope").status_code == 404
        mcp = started.client(ALICE_TOKEN)
        mcp.initialize()
        mcp.call("list_results")
    finally:
        rest.close()

    response = httpx2.get(started.url + "/metrics", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    found = samples(response.text)
    assert found['media_mcp_tool_calls_total{outcome="ok",surface="rest",tool="generate_image"}'] == 2
    assert found['media_mcp_tool_calls_total{outcome="not_found",surface="rest",tool="check_job"}'] == 1
    assert found['media_mcp_tool_calls_total{outcome="ok",surface="mcp",tool="list_results"}'] == 1
    assert found['media_mcp_tool_call_duration_seconds_count{tool="generate_image"}'] == 2
    assert found['media_mcp_jobs{state="succeeded"}'] == 2
    assert found['media_mcp_jobs{state="running"}'] == 0
    assert found['media_mcp_spend_total{model="model-default",tool="generate_image"}'] == pytest.approx(0.5)
    assert found["media_mcp_database_up"] == 1
    for private in (ALICE_ID, "alice-laptop", ALICE_PERSONAL_TOKEN, "secret prompt", handle, "openwebui"):
        assert private not in response.text
    labels = set(re.findall(r"(\w+)=\"", response.text))
    assert labels <= {"tool", "surface", "outcome", "state", "model", "le"}


def test_the_spend_comes_from_the_database_and_survives_a_restart(stack):
    started = stack.start(**REST_SETTINGS)
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.1")
    rest = RestClient(started.url, ALICE_PERSONAL_TOKEN)
    try:
        rest.ok("generate_image", prompt="a fox")
    finally:
        rest.close()
    restarted = stack.start(**REST_SETTINGS)
    found = samples(
        httpx2.get(restarted.url + "/metrics", headers={"Authorization": f"Bearer {SERVICE_TOKEN}"}).text
    )
    assert found['media_mcp_spend_total{model="model-default",tool="generate_image"}'] == pytest.approx(0.1)
    assert found['media_mcp_jobs{state="succeeded"}'] == 1
    assert not any(name.startswith("media_mcp_tool_calls_total{") for name in found)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),  # a scraper on the local network, straight to the server
        ({"X-Forwarded-For": "203.0.113.9"}, 401),  # through a reverse proxy
        ({"Forwarded": "for=203.0.113.9"}, 401),
        ({"X-Real-IP": "203.0.113.9"}, 401),
        ({"X-Forwarded-For": "203.0.113.9", "Authorization": f"Bearer {SERVICE_TOKEN}"}, 200),
        ({"X-Forwarded-For": "203.0.113.9", "Authorization": f"Bearer {ALICE_PERSONAL_TOKEN}"}, 200),
        ({"X-Forwarded-For": "203.0.113.9", "Authorization": "Bearer not-a-configured-token-00"}, 401),
        ({"X-Forwarded-For": "203.0.113.9", "Authorization": f"Bearer {ALICE_TOKEN}"}, 401),
    ],
)
def test_metrics_need_a_client_token_unless_scraped_directly_from_a_local_address(stack, headers, status):
    started = stack.start(**REST_SETTINGS)
    assert httpx2.get(started.url + "/metrics", headers=headers).status_code == status


# --- readiness -----------------------------------------------------------------------------------------


def readiness(started) -> tuple[int, dict]:
    response = httpx2.get(started.url + "/readyz", timeout=15)
    return response.status_code, response.json()


def test_readiness_reports_the_database_and_the_gateway_separately(stack, proxy, monkeypatch):
    started = stack.start()
    monkeypatch.setenv("MEDIA_MCP_PORT", started.url.rsplit(":", 1)[1])
    assert readiness(started) == (
        200,
        {"status": "ready", "server": {"ok": True}, "database": {"ok": True}, "gateway": {"ok": True}},
    )
    assert healthcheck.main() == 0

    proxy.cut()
    status, body = readiness(started)
    assert status == 503
    assert body["database"] == {"ok": False}
    assert body["gateway"] == {"ok": True}
    assert healthcheck.main() == 1
    proxy.restore()


@pytest.mark.parametrize(("gateway_status", "detail"), [(500, "HTTP 500"), (401, "refused the key")])
def test_a_failing_gateway_makes_the_server_not_ready_but_still_healthy(
    stack, monkeypatch, gateway_status, detail
):
    started = stack.start()
    monkeypatch.setenv("MEDIA_MCP_PORT", started.url.rsplit(":", 1)[1])
    started.gateway.models_status = gateway_status
    status, body = readiness(started)
    assert status == 503
    assert body["status"] == "not ready"
    assert body["database"] == {"ok": True}
    assert body["gateway"]["ok"] is False
    assert detail in body["gateway"]["detail"]
    # The container stays healthy: restarting it would not bring the gateway back.
    assert healthcheck.main() == 0


def test_an_unreachable_gateway_makes_the_server_not_ready(stack):
    started = stack.start(gateway_url="http://127.0.0.1:9/v1")
    status, body = readiness(started)
    assert status == 503
    assert body["gateway"]["ok"] is False
    assert "could not be reached" in body["gateway"]["detail"]


def test_the_health_check_fails_when_nothing_answers(monkeypatch):
    monkeypatch.setenv("MEDIA_MCP_PORT", "9")
    assert healthcheck.main() == 1
