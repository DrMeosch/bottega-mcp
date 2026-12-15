"""/openapi.json is a valid OpenAPI 3.1 document that Open WebUI can import as a tool server, and /docs
shows it with Swagger UI served from this server under a strict content security policy."""

from __future__ import annotations

import copy
import re
from typing import Any

import httpx2
import pytest
from openapi_spec_validator import validate

from tests.rest_support import REST_SETTINGS, SERVICE_TOKEN
from tests.stubs import ALICE_TOKEN

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


@pytest.fixture
def spec_and_tools(stack):
    started = stack.start(**REST_SETTINGS)
    spec = httpx2.get(started.url + "/openapi.json").json()
    mcp = started.client(ALICE_TOKEN)
    mcp.initialize()
    return started, spec, {tool["name"]: tool for tool in mcp.list_tools()}


def _from_components(schema: Any, components: dict[str, Any]) -> Any:
    """Resolve `#/components/...` references the way Open WebUI's importer does: by walking the
    components from the second part of the reference on."""
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        target: Any = components
        for part in schema["$ref"].removeprefix("#/").split("/")[1:]:
            target = target.get(part, {})
        return _from_components(target, components)
    schema = copy.deepcopy(schema)
    for key in ("properties",):
        if key in schema:
            schema[key] = {name: _from_components(value, components) for name, value in schema[key].items()}
    if "items" in schema:
        schema["items"] = _from_components(schema["items"], components)
    for key in ("oneOf", "anyOf", "allOf"):
        if key in schema:
            schema[key] = [_from_components(value, components) for value in schema[key]]
    return schema


def open_webui_tools(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The tools an Open WebUI tool server import makes of a spec: one per operationId, its description,
    and as its parameters the path, query and header parameters plus the JSON request body's
    properties."""
    tools = {}
    for item in spec.get("paths", {}).values():
        for method, operation in item.items():
            if method not in HTTP_METHODS or not operation.get("operationId"):
                continue
            parameters: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
            for parameter in [*item.get("parameters", []), *operation.get("parameters", [])]:
                parameters["properties"][parameter["name"]] = parameter.get("schema", {})
                if parameter.get("required"):
                    parameters["required"].append(parameter["name"])
            body = operation.get("requestBody", {}).get("content", {}).get("application/json", {})
            if body.get("schema"):
                schema = _from_components(body["schema"], spec.get("components", {}))
                parameters["properties"].update(schema.get("properties", {}))
                parameters["required"] = list(
                    dict.fromkeys(parameters["required"] + schema.get("required", []))
                )
            tools[operation["operationId"]] = {
                "description": operation.get("description", operation.get("summary")),
                "parameters": parameters,
            }
    return tools


def _local_refs_resolved(schema: Any, root: dict[str, Any]) -> Any:
    if isinstance(schema, dict):
        if "$ref" in schema:
            target: Any = root
            for part in schema["$ref"].removeprefix("#/").split("/"):
                target = target[part]
            return _local_refs_resolved(target, root)
        return {key: _local_refs_resolved(value, root) for key, value in schema.items() if key != "$defs"}
    if isinstance(schema, list):
        return [_local_refs_resolved(value, root) for value in schema]
    return schema


def test_the_document_is_valid_openapi_with_one_operation_per_tool(spec_and_tools):
    _, spec, tools = spec_and_tools
    validate(spec)
    assert spec["openapi"].startswith("3.1")
    operation_ids = [
        operation["operationId"]
        for item in spec["paths"].values()
        for method, operation in item.items()
        if method in HTTP_METHODS
    ]
    assert len(operation_ids) == len(set(operation_ids))
    assert sorted(operation_ids) == sorted(tools)
    assert spec["components"]["securitySchemes"]["bearer"] == {
        "type": "http",
        "scheme": "bearer",
        "description": spec["components"]["securitySchemes"]["bearer"]["description"],
    }
    assert spec["security"] == [{"bearer": []}]
    for item in spec["paths"].values():
        assert set(item) == {"post"}
        operation = item["post"]
        assert "parameters" not in operation
        for status in ("200", "400", "401", "403", "404", "429", "502", "503", "504"):
            assert status in operation["responses"]


def test_open_webui_imports_every_tool_with_the_arguments_mcp_lists(spec_and_tools):
    _, spec, tools = spec_and_tools
    imported = open_webui_tools(spec)
    assert sorted(imported) == sorted(tools)
    for name, tool in imported.items():
        listed = _local_refs_resolved(tools[name]["inputSchema"], tools[name]["inputSchema"])
        assert tool["description"] == tools[name]["description"]
        assert tool["parameters"]["properties"] == listed["properties"], name
        assert sorted(tool["parameters"]["required"]) == sorted(listed.get("required", [])), name


def test_the_document_and_the_docs_need_no_token_but_rest_is_described_as_bearer(spec_and_tools):
    started, _, _ = spec_and_tools
    response = httpx2.get(started.url + "/openapi.json")
    assert response.headers["content-type"] == "application/json"
    # A token is fine too: Open WebUI sends its connection's bearer token when it fetches the spec.
    authorized = httpx2.get(
        started.url + "/openapi.json", headers={"Authorization": f"Bearer {SERVICE_TOKEN}"}
    )
    assert authorized.json() == response.json()


def test_the_docs_page_loads_only_local_assets_under_a_strict_policy(spec_and_tools):
    started, _, _ = spec_and_tools
    page = httpx2.get(started.url + "/docs")
    assert page.status_code == 200
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "script-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert "unsafe-eval" not in policy
    assert "<script>" not in page.text  # no inline script
    assets = re.findall(r'(?:src|href)="([^"]+)"', page.text)
    assert sorted(assets) == ["docs/docs.js", "docs/swagger-ui-bundle.js", "docs/swagger-ui.css"]
    for asset in assets:
        response = httpx2.get(f"{started.url}/{asset}")
        assert response.status_code == 200, asset
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-type"].startswith(
            "text/css" if asset.endswith(".css") else "text/javascript"
        )
        if asset.endswith(".css"):
            # The styles load nothing from elsewhere: their images are data: URIs.
            assert not re.search(rb"url\(\s*(?![\"']?data:)", response.content)
            assert b"@import" not in response.content
    assert "openapi.json" in httpx2.get(started.url + "/docs/docs.js").text


@pytest.mark.parametrize("name", ["README.md", "LICENSE", "../rest.py", "..%2Frest.py", "nope.js"])
def test_only_the_docs_assets_are_served(spec_and_tools, name):
    started, _, _ = spec_and_tools
    assert httpx2.get(f"{started.url}/docs/{name}").status_code in (401, 404)
