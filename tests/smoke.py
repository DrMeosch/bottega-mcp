"""End-to-end check of a running server against the stubs (python -m tests.stubs).

    python -m tests.smoke --url http://localhost:8000

Runs the MCP handshake, lists the tools, generates an image, edits it with `last`, and makes a masked
edit of a file attached in the stub Open WebUI. When the server offers generate_video, it also makes a
video from the last image. The video step waits for the job to finish;
start the server with BOTTEGA_MCP_VIDEO_POLL_SECONDS=1 to make it quick against the stubs.
Exits non-zero on the first failure.
"""

from __future__ import annotations

import argparse
import sys

import httpx2

from tests.mcp_client import McpClient
from tests.stubs import ALICE_FILE, ALICE_MASK_FILE, ALICE_TOKEN


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="base URL of the bottega-mcp server")
    args = parser.parse_args()

    refused = httpx2.post(args.url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    check("request without a token is refused", refused.status_code == 401, f"HTTP {refused.status_code}")

    client = McpClient(args.url, token=ALICE_TOKEN, chat_id="smoke-chat", timeout=900)
    info = client.initialize()
    check("initialize", info["serverInfo"]["name"] == "bottega-mcp", info["protocolVersion"])
    names = sorted(tool["name"] for tool in client.list_tools())
    expected = {
        "edit_image",
        "generate_image",
        "check_job",
        "cancel_job",
        "list_jobs",
        "delete_jobs",
        "list_results",
        "pin_result",
        "unpin_result",
        "delete_result",
    }
    optional = {"generate_video", "extend_video", "remix_video", "retry_with_fallback", "gallery_link"}
    check("tools/list", expected <= set(names) <= expected | optional, ", ".join(names))

    generated = client.call("generate_image", prompt="a lighthouse at dusk", aspect="16:9")
    check("generate_image", not generated.is_error and len(generated.images) == 1, generated.text)

    edited = client.call("edit_image", prompt="add falling snow", image="last")
    check("edit_image with last", not edited.is_error and edited.handle != generated.handle, edited.text)

    masked = client.call(
        "edit_image",
        prompt="replace the sky",
        image=f"/api/v1/files/{ALICE_FILE}/content",
        mask=f"/api/v1/files/{ALICE_MASK_FILE}/content",
    )
    check("masked edit of an attached file", not masked.is_error, masked.text)

    if "generate_video" in names:
        video = client.call("generate_video", prompt="the snow keeps falling", image="last", aspect="16:9")
        check("generate_video from last", not video.is_error and "vid_" in video.text, video.text)
    client.close()
    print("all checks passed")
    return 0


def check(name: str, ok: bool, detail: str) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    sys.exit(main())
