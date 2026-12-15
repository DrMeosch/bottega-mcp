"""MCP and REST serve the same tools: generated from the registry, so a new tool is covered with no test
of its own. The same arguments get the same answer (or the same error text) on both, and the OpenAPI
document describes every tool with the schema MCP lists."""

from __future__ import annotations

import base64
import copy
import json
import re
from typing import Any

import pytest

from media_mcp.tools import Registry
from tests.rest_support import ALICE_PERSONAL_TOKEN, REST_SETTINGS, RestClient, text_of
from tests.stubs import ALICE_TOKEN

CHAT = "chat-parity"
# Every optional capability on, so that the parity tests cover every tool and argument the server can offer.
EVERY_CAPABILITY: dict[str, Any] = {
    "video_last_frame_models": ("video-frames",),
    "video_reference_models": ("video-references",),
    "video_max_reference_images": 3,
    "video_extend_models": ("video-default",),
    "video_remix_models": ("video-default",),
}
# Ids, handles and links differ from one call to the next; what is around them must not.
_VARYING = [
    (re.compile(r"\b(img|vid)_[0-9a-f]{10}\b"), r"\1_<id>"),
    (re.compile(r"\bjob_[A-Za-z0-9_-]{22}"), "job_<id>"),
    (re.compile(r"https?://[^\s\"')\]]+"), "<link>"),
    (re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z"), "<time>"),
]


@pytest.fixture
def both(stack):
    started = stack.start(**REST_SETTINGS, **EVERY_CAPABILITY)
    mcp = started.client(ALICE_TOKEN, chat_id=CHAT)
    mcp.initialize()
    rest = RestClient(started.url, ALICE_PERSONAL_TOKEN, chat_id=CHAT)
    yield started, mcp, rest
    rest.close()


def registry_of(started) -> Registry:
    return started.app.state.registry


def resolved(schema: Any, root: dict[str, Any]) -> Any:
    """`schema` with every local $ref (to $defs or to the OpenAPI components) replaced by its target."""
    if isinstance(schema, dict):
        ref = schema.get("$ref")
        if isinstance(ref, str):
            target: Any = root
            for part in ref.removeprefix("#/").split("/"):
                target = target[part]
            rest = {key: value for key, value in schema.items() if key != "$ref"}
            return resolved({**copy.deepcopy(target), **rest}, root)
        return {key: resolved(value, root) for key, value in schema.items() if key != "$defs"}
    if isinstance(schema, list):
        return [resolved(item, root) for item in schema]
    return schema


def normalized(text: str) -> str:
    for pattern, replacement in _VARYING:
        text = pattern.sub(replacement, text)
    return text


def mcp_content(result) -> list[tuple[str, str]]:
    blocks = []
    for block in result.content:
        if block["type"] == "image":
            base64.b64decode(block["data"], validate=True)
            blocks.append(("image", block["mimeType"]))
        else:
            blocks.append((block["type"], normalized(block["text"])))
    return blocks


def rest_content(body: dict[str, Any]) -> list[tuple[str, str]]:
    blocks = []
    for block in body["content"]:
        if block["type"] == "image":
            prefix = f"data:{block['mime_type']};base64,"
            assert block["data"].startswith(prefix)
            base64.b64decode(block["data"].removeprefix(prefix), validate=True)
            blocks.append(("image", block["mime_type"]))
        else:
            blocks.append((block["type"], normalized(block["text"])))
    return blocks


def sample(schema: dict[str, Any]) -> Any:
    """A valid value for a property schema, built from the schema alone."""
    schema = schema.get("anyOf", [schema])[0] if "anyOf" in schema else schema
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    kind = schema.get("type")
    if kind == "string":
        return "parity"
    if kind == "integer":
        return schema.get("minimum", 1)
    if kind == "number":
        return schema.get("minimum", 0)
    if kind == "boolean":
        return False
    if kind == "array":
        return []
    raise AssertionError(f"no sample for {schema}")


def argument_sets(tool) -> list[tuple[str, dict[str, Any]]]:
    """For one tool: no arguments, a wrong value for each argument, and the required arguments only."""
    schema = resolved(tool.input_schema, tool.input_schema)
    required = {name: sample(schema["properties"][name]) for name in schema.get("required", [])}
    sets = [("empty", {})]
    sets += [(f"wrong {name}", {**required, name: {"wrong": True}}) for name in schema["properties"]]
    if required:
        sets.append(("required only", required))
    return sets


def test_mcp_rest_and_openapi_list_the_same_tools_with_the_same_schemas(both):
    started, mcp, rest = both
    registry = registry_of(started)
    names = [tool.name for tool in registry]
    assert len(names) == len(set(names))
    listed = {tool["name"]: tool for tool in mcp.list_tools()}
    assert list(listed) == names

    spec = rest.http.get("/openapi.json").json()
    operations = {
        operation["operationId"]: (path, operation)
        for path, item in spec["paths"].items()
        for operation in item.values()
    }
    assert sorted(operations) == sorted(names)
    for tool in registry:
        path, operation = operations[tool.name]
        assert path == f"/api/v1/tools/{tool.name}"
        body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        mcp_schema = listed[tool.name]["inputSchema"]
        assert resolved(body_schema, spec) == resolved(mcp_schema, mcp_schema), tool.name
        assert operation["description"] == listed[tool.name]["description"] == tool.description
        assert operation["summary"] == listed[tool.name]["title"] == tool.title


def test_every_tool_answers_the_same_over_mcp_and_rest(both):
    started, mcp, rest = both
    registry = registry_of(started)
    # The calls that change nothing first, so that both surfaces see the same jobs and results.
    calls = [(tool, label, arguments) for tool in registry for label, arguments in argument_sets(tool)]
    rounds = [
        [call for call in calls if call[1] != "required only"],
        [call for call in calls if call[1] == "required only"],
    ]
    checked = 0
    for calls in rounds:
        for tool, label, arguments in calls:
            over_mcp = mcp.call(tool.name, **arguments)
            response = rest.call(tool.name, **arguments)
            where = f"{tool.name} ({label})"
            if over_mcp.is_error:
                assert response.status_code >= 400, where
                assert response.json() == {"error": over_mcp.text}, where
                if label.startswith("wrong"):
                    assert response.status_code == 400, where
            else:
                assert response.status_code == 200, f"{where}: {response.text}"
                assert rest_content(response.json()) == mcp_content(over_mcp), where
            checked += 1
    assert checked >= 2 * len(list(registry))


def test_pins_and_the_result_list_answer_the_same_over_mcp_and_rest(both):
    """The result list (pinned, deleted, gallery link) after a pin and an unpin, over either surface."""
    _, mcp, rest = both
    handle = rest.ok("generate_image", prompt="parity pin")["result"]["handle"]

    def listed() -> tuple[Any, Any]:
        over_mcp = mcp.call("list_results")
        assert not over_mcp.is_error, over_mcp.text
        return json.loads(over_mcp.text), rest.ok("list_results")["data"]

    for tool, surface in (("pin_result", "mcp"), ("unpin_result", "rest")):
        if surface == "mcp":
            answered = mcp.call(tool, handle=handle)
            assert not answered.is_error, answered.text
            text = answered.text
        else:
            text = text_of(rest.ok(tool, handle=handle))
        over_mcp, over_rest = listed()
        assert over_mcp == over_rest
        [item] = over_rest["results"]
        assert item["pinned"] is (tool == "pin_result")
        assert over_rest["gallery"] in text
    assert normalized(mcp.call("pin_result", handle="vid_0000000000").text) == normalized(
        rest.call("pin_result", handle="vid_0000000000").json()["error"]
    )


def test_the_parity_tests_cover_every_tool_the_server_can_offer(both):
    """The parity tests above run with every capability on, so that they cover every tool and argument."""
    started, mcp, _ = both
    names = {tool.name for tool in registry_of(started)}
    assert {
        "generate_video",
        "extend_video",
        "remix_video",
        "gallery_link",
        "pin_result",
        "unpin_result",
    } <= names
    video = next(tool for tool in mcp.list_tools() if tool["name"] == "generate_video")
    assert {"last_frame", "reference_images"} <= set(video["inputSchema"]["properties"])
