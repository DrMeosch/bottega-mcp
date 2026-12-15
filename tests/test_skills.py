"""The agent skills in `skills/`: valid front matter, and only tools the server registers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.conftest import Stack, new_schema
from tests.stubs import ALICE_TOKEN

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
SKILL_FILES = sorted(SKILLS_DIR.glob("*/SKILL.md"))
SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# "... and the generate_image or edit_image tools of the media MCP server are available."
DESCRIPTION_TOOLS = re.compile(
    r"\band the ([a-z_, ]+?) tools? of the media MCP server (?:is|are) available\.$"
)
# Snake-case words in backticks: tool names, or the names of their arguments.
SNAKE_CASE = re.compile(r"`([a-z]+(?:_[a-z]+)+)`")


@pytest.fixture(scope="module")
def tools(servers, stub_urls, tmp_path_factory, database_server) -> dict[str, dict]:
    """Every tool of a server with all of them enabled (video and every video capability included)."""
    openwebui, openwebui_url, gateway, gateway_url = stub_urls
    openwebui.reset()
    gateway.reset()
    with new_schema(database_server) as database_url:
        store = tmp_path_factory.mktemp("store")
        stack = Stack(openwebui, openwebui_url, gateway, gateway_url, servers, store, database_url)
        stack.start(
            public_url="https://media.example.org",
            video_last_frame_models=("video-frames",),
            video_reference_models=("video-references",),
            video_extend_models=("video-default",),
            video_remix_models=("video-default",),
        )
        try:
            client = stack.client(ALICE_TOKEN)
            client.initialize()
            return {tool["name"]: tool for tool in client.list_tools()}
        finally:
            stack.stop()


def front_matter(text: str) -> dict[str, str]:
    """Front matter of one-line plain YAML scalars, as skill loaders read it."""
    assert text.startswith("---\n"), "SKILL.md must start with '---'"
    header, separator, body = text[4:].partition("\n---\n")
    assert separator, "front matter must end with '---'"
    assert body.strip(), "SKILL.md has no body"
    fields: dict[str, str] = {}
    for line in header.splitlines():
        key, colon, value = line.partition(": ")
        assert colon, f"invalid line: {line!r}"
        assert re.fullmatch(r"[a-z_]+", key), f"invalid key: {line!r}"
        assert key not in fields, f"duplicate key: {key}"
        value = value.strip()
        # These would end or change a plain YAML scalar.
        assert ": " not in value, f"value needs quoting: {line!r}"
        assert " #" not in value, f"value needs quoting: {line!r}"
        assert value, f"empty value: {line!r}"
        assert value[0] not in "!&*[]{}|>'\"%@`#,?:-", f"invalid value: {line!r}"
        fields[key] = value
    return fields


def described_tools(description: str) -> set[str]:
    match = DESCRIPTION_TOOLS.search(description)
    assert match, "description must end with: and the <tool> tool(s) of the media MCP server ... available."
    return set(re.split(r",? (?:or|and) |, ", match.group(1)))


def test_there_are_skills():
    assert SKILL_FILES


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda path: path.parent.name)
def test_skill_front_matter(path: Path):
    fields = front_matter(path.read_text(encoding="utf-8"))
    assert set(fields) == {"name", "description"}
    assert fields["name"] == path.parent.name
    assert SKILL_NAME.fullmatch(fields["name"])
    assert len(fields["name"]) <= 64
    assert 0 < len(fields["description"]) <= 1024


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda path: path.parent.name)
def test_skill_names_only_tools_that_exist(path: Path, tools: dict[str, dict]):
    text = path.read_text(encoding="utf-8")
    assert described_tools(front_matter(text)["description"]) <= set(tools)
    arguments = {name for tool in tools.values() for name in tool["inputSchema"]["properties"]}
    unknown = set(SNAKE_CASE.findall(text)) - set(tools) - arguments
    assert not unknown, f"not a tool or argument of the server: {sorted(unknown)}"


def test_every_tool_has_a_skill(tools: dict[str, dict]):
    covered = set()
    for path in SKILL_FILES:
        covered |= described_tools(front_matter(path.read_text(encoding="utf-8"))["description"])
    assert covered == set(tools)
