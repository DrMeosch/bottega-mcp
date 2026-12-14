"""Large results come back as a reduced preview; the full image stays available."""

from __future__ import annotations

import base64
import io
import re

import httpx2
from PIL import Image

from tests.stubs import ALICE_TOKEN, BOB_TOKEN, Behaviour


def big_result_stack(stack, **overrides):
    stack.start(preview_max_side=200, preview_max_bytes=64 * 1024, **overrides)
    stack.gateway.behaviours["model-default"] = Behaviour(size=(800, 400))
    return stack


def test_large_result_is_returned_as_a_preview(stack):
    big_result_stack(stack)
    client = stack.client(ALICE_TOKEN)
    result = client.call("generate_image", prompt="x")
    assert not result.is_error
    width, height = result.image_size()
    assert max(width, height) <= 200
    assert abs(width / height - 2) < 0.05
    assert len(base64.b64decode(result.images[0]["data"])) <= 64 * 1024
    assert "preview" in result.text
    assert "800x400" in result.text
    assert "http" not in result.text  # no link without a public URL


def test_edits_use_the_full_image_not_the_preview(stack):
    big_result_stack(stack)
    client = stack.client(ALICE_TOKEN)
    client.call("generate_image", prompt="x")
    client.call("edit_image", prompt="y", image="last")
    assert stack.gateway.calls("/images/edits")[0]["image_sizes"] == [(800, 400)]


def test_preview_by_size_in_bytes(stack):
    stack.start(preview_max_side=4096, preview_max_bytes=32 * 1024)
    stack.gateway.behaviours["model-default"] = Behaviour(size=(600, 600), noise=True)
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert not result.is_error
    assert result.images[0]["mimeType"] == "image/jpeg"
    assert len(base64.b64decode(result.images[0]["data"])) <= 32 * 1024
    width, height = result.image_size()
    assert width == height < 600
    assert "600x600" in result.text


def test_small_result_is_returned_unchanged(stack):
    stack.start(preview_max_side=200)
    stack.gateway.behaviours["model-default"] = Behaviour(size=(150, 100))
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert result.image_size() == (150, 100)
    assert result.images[0]["mimeType"] == "image/png"
    assert "preview" not in result.text


def test_full_image_link_when_a_public_url_is_set(stack):
    big_result_stack(stack, public_url="https://media.example.org")
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    match = re.search(r"Full image: https://media\.example\.org(/images/\S+)", result.text)
    assert match, result.text
    response = httpx2.get(stack.url + match.group(1))
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(response.content)) as image:
        assert image.size == (800, 400)


def test_download_link_needs_a_valid_signature(stack):
    big_result_stack(stack, public_url="https://media.example.org")
    alice_result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    path = re.search(r"https://media\.example\.org(/images/\S+)", alice_result.text).group(1)
    handle = path.split("/")[2].split("?")[0]
    bob_result = stack.client(BOB_TOKEN).call("generate_image", prompt="y")
    bob_path = re.search(r"https://media\.example\.org(/images/\S+)", bob_result.text).group(1)
    bob_query = bob_path.split("?")[1]
    for bad in (
        f"/images/{handle}",
        path.replace("sig=", "sig=0"),
        f"/images/{handle}?{bob_query}",
        re.sub(r"exp=\d+", "exp=1", path),
    ):
        assert httpx2.get(stack.url + bad).status_code == 404, bad


def test_no_download_route_without_a_public_url(stack):
    big_result_stack(stack)
    stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert httpx2.get(stack.url + "/images/img_0000000000?exp=9999999999&sig=00").status_code == 404
