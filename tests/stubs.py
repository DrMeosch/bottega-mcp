"""Offline stand-ins for Open WebUI and the model gateway.

They draw small PNGs locally and record every request, so tests can check what the server sent.
Run both for a manual or container end-to-end check:

    python -m tests.stubs --openwebui-port 8081 --gateway-port 8082
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import hashlib
import io
import os
import socket
import threading
from dataclasses import dataclass, field

import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

TEST_GATEWAY_KEY = "test-gateway-key"  # a dummy value, never a real key
ALICE_TOKEN = "alice-session-token"
BOB_TOKEN = "bob-session-token"
PENDING_TOKEN = "pending-session-token"
ALICE_FILE = "f0a11ce0-0000-4000-8000-000000000001"
ALICE_MASK_FILE = "f0a11ce0-0000-4000-8000-000000000002"
BOB_FILE = "f0b0b000-0000-4000-8000-000000000003"
ALICE_TEXT_FILE = "f0a11ce0-0000-4000-8000-000000000004"


def png(
    width: int, height: int, color: tuple[int, int, int] = (40, 120, 200), *, alpha: bool = False
) -> bytes:
    mode = "RGBA" if alpha else "RGB"
    fill = (*color, 255) if alpha else color
    image = Image.new(mode, (width, height), fill)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def noisy_png(width: int, height: int) -> bytes:
    """An image that does not compress, to test size limits."""
    image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def mask_png(width: int, height: int) -> bytes:
    """A black-and-white mask: the left half is white (the region to change)."""
    image = Image.new("L", (width, height), 0)
    image.paste(255, (0, 0, width // 2, height))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _color_for(model: str) -> tuple[int, int, int]:
    digest = hashlib.sha256(model.encode()).digest()
    return digest[0], digest[1], digest[2]


# --- Open WebUI -------------------------------------------------------------------------------------


@dataclass
class OpenWebUIStub:
    users: dict[str, dict[str, str]] = field(default_factory=dict)
    files: dict[str, tuple[str, bytes, str]] = field(default_factory=dict)
    requests: list[dict[str, object]] = field(default_factory=list)

    def reset(self) -> None:
        self.users = {
            ALICE_TOKEN: {"id": "user-alice", "role": "user", "name": "Alice"},
            BOB_TOKEN: {"id": "user-bob", "role": "user", "name": "Bob"},
            PENDING_TOKEN: {"id": "user-pending", "role": "pending", "name": "Pending"},
        }
        self.files = {
            ALICE_FILE: ("user-alice", png(320, 200, (200, 60, 60)), "image/png"),
            ALICE_MASK_FILE: ("user-alice", mask_png(160, 100), "image/png"),
            BOB_FILE: ("user-bob", png(64, 64, (60, 200, 60)), "image/png"),
            ALICE_TEXT_FILE: ("user-alice", b"not an image", "text/plain"),
        }
        self.requests = []

    def app(self) -> Starlette:
        self.reset()

        def user_of(request: Request) -> dict[str, str] | None:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            self.requests.append(
                {"path": request.url.path, "token": token if scheme.lower() == "bearer" else None}
            )
            return self.users.get(token) if scheme.lower() == "bearer" else None

        async def auths(request: Request) -> Response:
            user = user_of(request)
            if user is None:
                return JSONResponse({"detail": "Not authenticated"}, status_code=401)
            return JSONResponse(user)

        async def file_content(request: Request) -> Response:
            user = user_of(request)
            if user is None:
                return JSONResponse({"detail": "Not authenticated"}, status_code=401)
            entry = self.files.get(request.path_params["file_id"])
            if entry is None or entry[0] != user["id"]:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            return Response(entry[1], media_type=entry[2])

        return Starlette(
            routes=[
                Route("/api/v1/auths/", auths, methods=["GET"]),
                Route("/api/v1/files/{file_id}/content", file_content, methods=["GET"]),
            ]
        )


# --- Gateway ----------------------------------------------------------------------------------------


@dataclass
class Behaviour:
    """How the stub answers for one model: ok, http (with status), empty, or garbage."""

    mode: str = "ok"
    status: int = 500
    size: tuple[int, int] | None = None
    as_url: bool = False
    noise: bool = False


@dataclass
class GatewayStub:
    behaviours: dict[str, Behaviour] = field(default_factory=dict)
    requests: list[dict[str, object]] = field(default_factory=list)

    def reset(self) -> None:
        self.behaviours = {}
        self.requests = []

    def calls(self, path: str | None = None) -> list[dict[str, object]]:
        return [r for r in self.requests if path is None or r["path"].endswith(path)]

    def app(self) -> Starlette:
        self.reset()

        async def generations(request: Request) -> Response:
            raw = await request.body()
            body = await request.json()
            record: dict[str, object] = {
                "path": request.url.path,
                "model": body.get("model"),
                "prompt": body.get("prompt"),
                "user": body.get("user"),
                "size": body.get("size"),
                "n": body.get("n"),
                "images": [],
                "image_field": None,
                "mask": None,
                "headers": dict(request.headers),
                "raw": raw,
            }
            return self._answer(request, record, default_size=_parse_size(body.get("size")) or (256, 256))

        async def edits(request: Request) -> Response:
            raw = await request.body()
            async with request.form() as form:
                fields = [key for key in form if key in ("image", "image[]")]
                uploads = [await item.read() for key in fields for item in form.getlist(key)]
                mask = form.get("mask")
                mask_bytes = await mask.read() if mask is not None and not isinstance(mask, str) else None
                values = {key: form.get(key) for key in ("model", "prompt", "user", "size", "n")}
            sizes = [Image.open(io.BytesIO(data)).size for data in uploads]
            record = {
                "path": request.url.path,
                **values,
                "images": uploads,
                "image_sizes": sizes,
                "image_field": fields[0] if fields else None,
                "mask": mask_bytes,
                "headers": dict(request.headers),
                "raw": raw,
            }
            return self._answer(request, record, default_size=sizes[0] if sizes else (256, 256))

        async def result_file(request: Request) -> Response:
            width, height = int(request.path_params["w"]), int(request.path_params["h"])
            return Response(png(width, height), media_type="image/png")

        return Starlette(
            routes=[
                Route("/v1/images/generations", generations, methods=["POST"]),
                Route("/v1/images/edits", edits, methods=["POST"]),
                Route("/results/{w:int}x{h:int}.png", result_file, methods=["GET"]),
            ]
        )

    def _answer(
        self, request: Request, record: dict[str, object], *, default_size: tuple[int, int]
    ) -> Response:
        self.requests.append(record)
        if request.headers.get("authorization") != f"Bearer {TEST_GATEWAY_KEY}":
            return JSONResponse({"error": {"message": "Invalid key"}}, status_code=401)
        model = str(record["model"])
        behaviour = self.behaviours.get(model, Behaviour())
        if behaviour.mode == "http":
            return JSONResponse(
                {"error": {"message": f"stub failure for {model}"}}, status_code=behaviour.status
            )
        if behaviour.mode == "empty":
            return JSONResponse({"created": 0, "data": []})
        if behaviour.mode == "garbage":
            return JSONResponse({"created": 0, "data": [{"b64_json": base64.b64encode(b"nope").decode()}]})
        width, height = behaviour.size or default_size
        if behaviour.as_url:
            url = f"{request.base_url}results/{width}x{height}.png"
            return JSONResponse({"created": 0, "data": [{"url": url}]})
        data = noisy_png(width, height) if behaviour.noise else png(width, height, _color_for(model))
        return JSONResponse({"created": 0, "data": [{"b64_json": base64.b64encode(data).decode()}]})


def _parse_size(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str) or "x" not in value:
        return None
    width, _, height = value.partition("x")
    return (int(width), int(height)) if width.isdigit() and height.isdigit() else None


# --- Running servers ----------------------------------------------------------------------------------


class ServerThread:
    """Serve ASGI apps on 127.0.0.1 ephemeral ports in one background event loop."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._running: dict[int, concurrent.futures.Future[None]] = {}
        self._thread.start()

    def serve(self, app: object, *, host: str = "127.0.0.1", port: int = 0) -> tuple[str, uvicorn.Server]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        config = uvicorn.Config(app, log_level="warning", access_log=False, lifespan="on")
        server = uvicorn.Server(config)
        self._running[id(server)] = asyncio.run_coroutine_threadsafe(server.serve(sockets=[sock]), self._loop)
        deadline = self._loop.time() + 10
        while not server.started:
            if self._loop.time() > deadline:
                raise RuntimeError("server did not start")
            threading.Event().wait(0.01)
        return f"http://{host}:{sock.getsockname()[1]}", server

    def stop(self, server: uvicorn.Server) -> None:
        server.should_exit = True
        self._running.pop(id(server)).result(timeout=10)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the stub Open WebUI and stub gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--openwebui-port", type=int, default=8081)
    parser.add_argument("--gateway-port", type=int, default=8082)
    args = parser.parse_args()
    openwebui, gateway = OpenWebUIStub(), GatewayStub()

    async def serve() -> None:
        servers = [
            uvicorn.Server(uvicorn.Config(openwebui.app(), host=args.host, port=args.openwebui_port)),
            uvicorn.Server(uvicorn.Config(gateway.app(), host=args.host, port=args.gateway_port)),
        ]
        await asyncio.gather(*(server.serve() for server in servers))

    asyncio.run(serve())


if __name__ == "__main__":
    main()
