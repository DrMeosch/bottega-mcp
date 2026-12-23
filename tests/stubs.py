"""Offline stand-ins for Open WebUI and the model gateway.

They draw small PNGs (and fake MP4 files) locally and record every request, so tests can check what
the server sent.
Run both for a manual or container end-to-end check:

    python -m tests.stubs --openwebui-port 8081 --gateway-port 8082
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import hashlib
import hmac
import io
import json
import os
import socket
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

TEST_GATEWAY_KEY = "test-gateway-key"  # a dummy value, never a real key
STUB_SIGNING_KEY = b"stub-openwebui-signing-key"  # signs the stub's tokens; a dummy value
ALICE_ID = "user-alice"
BOB_ID = "user-bob"
PENDING_ID = "user-pending"
ALICE_FILE = "f0a11ce0-0000-4000-8000-000000000001"
ALICE_MASK_FILE = "f0a11ce0-0000-4000-8000-000000000002"
BOB_FILE = "f0b0b000-0000-4000-8000-000000000003"
ALICE_TEXT_FILE = "f0a11ce0-0000-4000-8000-000000000004"
# Token types Open WebUI accepts on routes guarded by get_verified_user.
TOKEN_TYPES = ("session", "subagent", "automation")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_token(
    user_id: str,
    typ: str | None = "session",
    *,
    key: bytes = STUB_SIGNING_KEY,
    expires_in: int = 7 * 24 * 3600,
    **claims: object,
) -> str:
    """An HS256 JWT shaped like Open WebUI's: the "id" and "typ" claims (no "typ" = a legacy session)."""
    payload: dict[str, object] = {"id": user_id, "exp": int(time.time()) + expires_in}
    payload["jti"] = str(uuid.uuid4())
    if typ is not None:
        payload["typ"] = typ
    payload.update(claims)
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"alg": "HS256", "typ": "JWT"}, payload)
    )
    signature = hmac.new(key, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(signature)}"


def _token_claims(token: str) -> dict[str, object] | None:
    """The claims of a token signed with the stub's key and not expired, as Open WebUI's decode_token."""
    signing_input, _, signature = token.rpartition(".")
    expected = _b64url(hmac.new(STUB_SIGNING_KEY, signing_input.encode(), hashlib.sha256).digest())
    if not signing_input or not hmac.compare_digest(signature, expected):
        return None
    encoded = signing_input.partition(".")[2]
    claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    exp = claims.get("exp")
    if not isinstance(exp, int) or exp <= time.time():
        return None
    return claims


ALICE_TOKEN = make_token(ALICE_ID)
ALICE_SUBAGENT_TOKEN = make_token(ALICE_ID, "subagent")
ALICE_AUTOMATION_TOKEN = make_token(ALICE_ID, "automation")
ALICE_API_KEY = "sk-alice0000000000000000000000000"  # a dummy Open WebUI API key
BOB_TOKEN = make_token(BOB_ID)
PENDING_TOKEN = make_token(PENDING_ID)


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


# The colors of `turned_photo`: its stored top-left quadrant, and the rest.
MARK = (230, 20, 20)
GROUND = (20, 40, 230)


def turned_photo(width: int, height: int, *, orientation: int = 6, fmt: str = "JPEG") -> bytes:
    """A photo as a phone stores it: `width` x `height` pixels as the sensor read them, with the EXIF
    orientation that says how to turn them (6: a quarter turn clockwise, shown `height` x `width`). The
    stored top-left quadrant is MARK, the rest GROUND."""
    image = Image.new("RGB", (width, height), GROUND)
    image.paste(MARK, (0, 0, width // 2, height // 2))
    exif = Image.Exif()
    exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, exif=exif.tobytes(), **({"quality": 95} if fmt == "JPEG" else {}))
    return buffer.getvalue()


def _color_for(model: str) -> tuple[int, int, int]:
    digest = hashlib.sha256(model.encode()).digest()
    return digest[0], digest[1], digest[2]


# --- Open WebUI -------------------------------------------------------------------------------------


@dataclass
class OpenWebUIStub:
    """Models Open WebUI's token checks: signed typed JWTs, API keys, revocation and account roles."""

    users: dict[str, dict[str, str]] = field(default_factory=dict)
    api_keys: dict[str, str] = field(default_factory=dict)
    revoked: set[str] = field(default_factory=set)
    files: dict[str, tuple[str, bytes, str]] = field(default_factory=dict)
    requests: list[dict[str, object]] = field(default_factory=list)

    def reset(self) -> None:
        self.users = {
            ALICE_ID: {"id": ALICE_ID, "role": "user", "name": "Alice"},
            BOB_ID: {"id": BOB_ID, "role": "user", "name": "Bob"},
            PENDING_ID: {"id": PENDING_ID, "role": "pending", "name": "Pending"},
        }
        # Open WebUI accepts API keys wherever get_verified_user guards a route (when keys are enabled).
        self.api_keys = {ALICE_API_KEY: ALICE_ID}
        self.revoked = set()
        self.files = {
            ALICE_FILE: (ALICE_ID, png(320, 200, (200, 60, 60)), "image/png"),
            ALICE_MASK_FILE: (ALICE_ID, mask_png(160, 100), "image/png"),
            BOB_FILE: (BOB_ID, png(64, 64, (60, 200, 60)), "image/png"),
            ALICE_TEXT_FILE: (ALICE_ID, b"not an image", "text/plain"),
        }
        self.requests = []

    def revoke(self, token: str) -> None:
        self.revoked.add(token)

    def verified_user(self, token: str) -> dict[str, str] | None:
        """The user behind a token, as Open WebUI's get_verified_user resolves it, or None (HTTP 401)."""
        if token.startswith("sk-"):
            user_id = self.api_keys.get(token)
        else:
            claims = _token_claims(token)
            if claims is None or token in self.revoked or claims.get("typ", "session") not in TOKEN_TYPES:
                return None
            user_id = claims.get("id")
        user = self.users.get(user_id) if isinstance(user_id, str) else None
        return user if user is not None and user["role"] in ("user", "admin") else None

    def app(self) -> Starlette:
        self.reset()

        def user_of(request: Request) -> dict[str, str] | None:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            bearer = scheme.lower() == "bearer"
            self.requests.append({"path": request.url.path, "token": token if bearer else None})
            return self.verified_user(token) if bearer else None

        async def user_info(request: Request) -> Response:
            # GET /api/v1/users/{user_id}/info: any verified user may read any user's info.
            if user_of(request) is None:
                return JSONResponse({"detail": "Not authenticated"}, status_code=401)
            user = self.users.get(request.path_params["user_id"])
            if user is None:
                return JSONResponse({"detail": "User not found"}, status_code=400)
            info = {**user, "email": f"{user['id']}@example.org", "groups": [], "is_active": True}
            return JSONResponse(info)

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
                Route("/api/v1/users/{user_id}/info", user_info, methods=["GET"]),
                Route("/api/v1/files/{file_id}/content", file_content, methods=["GET"]),
            ]
        )


# --- Gateway ----------------------------------------------------------------------------------------


@dataclass
class Behaviour:
    """How the stub answers for one model.

    mode: ok, http (the request fails with `status`), empty, or garbage; for video models also
    failed (the job fails) and stuck (the job never finishes).
    """

    mode: str = "ok"
    status: int = 500
    # The code of the error of a failed request or video job (None: no code, or the stub's own for a job).
    code: str | None = None
    # Its message (None: the stub's own).
    message: str | None = None
    size: tuple[int, int] | None = None
    as_url: bool = False
    noise: bool = False
    # Video jobs: status checks that answer "in_progress" before "completed", status checks that
    # first fail with `poll_status`, and the size of the video.
    polls: int = 2
    poll_errors: int = 0
    poll_status: int = 503  # 200: an answer that is not JSON
    # Downloads of the video that first fail with HTTP 503.
    content_errors: int = 0
    video_bytes: int = 4096
    # Send the video in chunks without a Content-Length, so that only the bytes show its size.
    chunked: bool = False
    # The bytes of a real video to send instead of the filler (None: the filler).
    video: bytes | None = None
    # Image requests: seconds the stub waits before it answers.
    delay: float = 0.0
    # Video jobs: seconds after the start before the job can complete (besides `polls`).
    seconds: float = 0.0
    # What the call cost, sent in LiteLLM's cost header (None: no header).
    cost: str | None = None
    # Video jobs: what the status checks report it cost (None: nothing).
    poll_cost: str | None = None
    # Video models: the endpoints that make a new video from one of this model (others answer HTTP 500, as
    # LiteLLM does for a provider without them).
    endpoints: tuple[str, ...] = ("edits", "remix")


MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def mp4(size: int, model: str = "") -> bytes:
    """Bytes that start like an MP4 file (an ftyp box), filled up to `size`."""
    return mp4_part(size, model, 0, size)


def mp4_part(size: int, model: str, start: int, stop: int) -> bytes:
    """The bytes `start` to `stop` of `mp4(size, model)`, without making the rest (for large videos)."""
    stop = min(stop, size)
    part = MP4_HEAD[start:stop]
    start = max(start, len(MP4_HEAD))
    if start < stop:
        color = bytes(_color_for(model))
        offset = (start - len(MP4_HEAD)) % len(color)
        count = stop - start
        part += (color[offset:] + color * (count // len(color) + 1))[:count]
    return part


@dataclass
class VideoJob:
    model: str
    behaviour: Behaviour
    polls: int = 0
    poll_errors: int = 0
    content_errors: int = 0
    status: str = "queued"
    # Bytes of the video that were handed to the connection.
    sent: int = 0
    started: float = field(default_factory=time.monotonic)


@dataclass
class GatewayStub:
    behaviours: dict[str, Behaviour] = field(default_factory=dict)
    requests: list[dict[str, object]] = field(default_factory=list)
    jobs: dict[str, VideoJob] = field(default_factory=dict)
    # What GET /v1/models answers (the readiness check): 200 with the model list, or this status.
    models_status: int = 200

    def reset(self) -> None:
        self.behaviours = {}
        self.requests = []
        self.jobs = {}
        self.models_status = 200

    def video_calls(self, kind: str | None = None) -> list[dict[str, object]]:
        """Requests to the videos API: kind create, status or content."""
        return [r for r in self.requests if "kind" in r and (kind is None or r["kind"] == kind)]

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
            self.requests.append(record)
            await asyncio.sleep(self.behaviours.get(str(body.get("model")), Behaviour()).delay)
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
            self.requests.append(record)
            return self._answer(request, record, default_size=sizes[0] if sizes else (256, 256))

        async def create_video(request: Request) -> Response:
            raw = await request.body()
            reference: bytes | None = None
            reference_type: str | None = None
            if request.headers.get("content-type", "").startswith("multipart/"):
                async with request.form() as form:
                    values = {key: form.get(key) for key in ("model", "prompt", "user", "size", "seconds")}
                    upload = form.get("input_reference")
                    if upload is not None and not isinstance(upload, str):
                        reference, reference_type = await upload.read(), upload.content_type
                extra_body = None
            else:
                body = await request.json()
                values = {key: body.get(key) for key in ("model", "prompt", "user", "size", "seconds")}
                extra_body = body.get("extra_body")
            record = {
                "kind": "create",
                "path": request.url.path,
                **values,
                "input_reference": reference,
                "input_reference_type": reference_type,
                # Veo's request instance, as LiteLLM takes it from extra_body.instances, with images decoded.
                "instances": _instances(extra_body),
                "extra_body": extra_body,
                "content_type": request.headers.get("content-type"),
                "headers": dict(request.headers),
                "raw": raw,
            }
            self.requests.append(record)
            if (refused := self._refused(request)) is not None:
                return refused
            return self._start(str(values["model"]))

        async def edit_video(request: Request) -> Response:
            # LiteLLM extends a Veo video through this endpoint: JSON with the source video's id.
            body = await request.json()
            video = body.get("video")
            source_id = video.get("id") if isinstance(video, dict) else video
            record = {
                "kind": "edit",
                "path": request.url.path,
                "source_id": source_id,
                **{key: body.get(key) for key in ("model", "prompt", "user")},
                "body": body,
                "content_type": request.headers.get("content-type"),
            }
            self.requests.append(record)
            if (refused := self._refused(request)) is not None:
                return refused
            return self._from_video(source_id, "edits")

        async def remix_video(request: Request) -> Response:
            body = await request.json()
            source_id = request.path_params["video_id"]
            record = {
                "kind": "remix",
                "path": request.url.path,
                "source_id": source_id,
                **{key: body.get(key) for key in ("model", "prompt", "user")},
                "body": body,
                "content_type": request.headers.get("content-type"),
            }
            self.requests.append(record)
            if (refused := self._refused(request)) is not None:
                return refused
            return self._from_video(source_id, "remix")

        async def video_status(request: Request) -> Response:
            video_id = request.path_params["video_id"]
            job = self.jobs.get(video_id)
            self.requests.append(
                {"kind": "status", "path": request.url.path, "video_id": video_id, "model": job and job.model}
            )
            if (refused := self._refused(request)) is not None:
                return refused
            if job is None:
                return JSONResponse({"error": {"message": "video not found"}}, status_code=404)
            if job.poll_errors < job.behaviour.poll_errors:
                job.poll_errors += 1
                if job.behaviour.poll_status == 200:
                    return Response("<html>a proxy's page</html>", media_type="text/html")
                return _failure(job.model, job.behaviour.poll_status)
            job.polls += 1
            if job.behaviour.mode == "failed":
                job.status = "failed"
            elif job.behaviour.mode != "stuck":
                due = time.monotonic() - job.started >= job.behaviour.seconds
                job.status = "completed" if job.polls > job.behaviour.polls and due else "in_progress"
            headers = (
                {"x-litellm-response-cost": job.behaviour.poll_cost} if job.behaviour.poll_cost else None
            )
            return JSONResponse(self._video_object(video_id), headers=headers)

        async def video_content(request: Request) -> Response:
            video_id = request.path_params["video_id"]
            job = self.jobs.get(video_id)
            self.requests.append(
                {
                    "kind": "content",
                    "path": request.url.path,
                    "video_id": video_id,
                    "model": job and job.model,
                }
            )
            if (refused := self._refused(request)) is not None:
                return refused
            if job is None or job.status != "completed":
                return JSONResponse({"error": {"message": "video is not ready"}}, status_code=404)
            if job.content_errors < job.behaviour.content_errors:
                job.content_errors += 1
                return _failure(job.model, 503)
            if job.behaviour.mode == "empty":
                return Response(b"", media_type="video/mp4")
            if job.behaviour.mode == "garbage":
                return Response(b"<html>not a video</html>", media_type="video/mp4")
            if job.behaviour.video is not None:
                return Response(job.behaviour.video, media_type="video/mp4")
            size = job.behaviour.video_bytes
            if not job.behaviour.chunked:
                return Response(mp4(size, job.model), media_type="video/mp4")

            async def chunks() -> AsyncIterator[bytes]:
                for start in range(0, size, 64 * 1024):
                    # Stop like a real server once the client has gone.
                    if await request.is_disconnected():
                        return
                    chunk = mp4_part(size, job.model, start, start + 64 * 1024)
                    job.sent += len(chunk)
                    yield chunk

            return StreamingResponse(chunks(), media_type="video/mp4")

        async def models(request: Request) -> Response:
            if refused := self._refused(request):
                return refused
            if self.models_status != 200:
                return JSONResponse({"error": {"message": "stub"}}, status_code=self.models_status)
            return JSONResponse({"object": "list", "data": [{"id": "model-default", "object": "model"}]})

        return Starlette(
            routes=[
                Route("/v1/models", models, methods=["GET"]),
                Route("/v1/images/generations", generations, methods=["POST"]),
                Route("/v1/images/edits", edits, methods=["POST"]),
                Route("/v1/videos", create_video, methods=["POST"]),
                Route("/v1/videos/edits", edit_video, methods=["POST"]),
                Route("/v1/videos/{video_id}/remix", remix_video, methods=["POST"]),
                Route("/v1/videos/{video_id}", video_status, methods=["GET"]),
                Route("/v1/videos/{video_id}/content", video_content, methods=["GET"]),
            ]
        )

    def _refused(self, request: Request) -> Response | None:
        if request.headers.get("authorization") != f"Bearer {TEST_GATEWAY_KEY}":
            return JSONResponse({"error": {"message": "Invalid key"}}, status_code=401)
        return None

    def _start(self, model: str) -> Response:
        behaviour = self.behaviours.get(model, Behaviour())
        if behaviour.mode == "http":
            return _failure(model, behaviour.status, behaviour.code, behaviour)
        # Opaque ids with characters that must be escaped in a path, like LiteLLM's base64 ids.
        video_id = f"video_{uuid.uuid4().hex}+{len(self.jobs)}=="
        self.jobs[video_id] = VideoJob(model, behaviour)
        return JSONResponse(self._video_object(video_id), headers=_cost_header(behaviour))

    def _from_video(self, source_id: object, endpoint: str) -> Response:
        """A job made from an earlier one, by the model that made that one (LiteLLM reads it from the id)."""
        source = self.jobs.get(source_id) if isinstance(source_id, str) else None
        if source is None:
            return JSONResponse({"error": {"message": "video not found"}}, status_code=404)
        if source.status != "completed":
            return JSONResponse({"error": {"message": "the source video is not complete"}}, status_code=400)
        if endpoint not in source.behaviour.endpoints:
            message = f"video {endpoint} is not supported for {source.model}"
            return JSONResponse({"error": {"message": message}}, status_code=500)
        return self._start(source.model)

    def _video_object(self, video_id: str) -> dict[str, object]:
        job = self.jobs[video_id]
        message = job.behaviour.message or f"stub failure for {job.model}"
        error = {"code": job.behaviour.code or "stub_failed", "message": message}
        return {
            "id": video_id,
            "object": "video",
            "model": job.model,
            "status": job.status,
            "progress": 100 if job.status == "completed" else 0,
            "created_at": 0,
            "error": error if job.status == "failed" else None,
        }

    def _answer(
        self, request: Request, record: dict[str, object], *, default_size: tuple[int, int]
    ) -> Response:
        if (refused := self._refused(request)) is not None:
            return refused
        model = str(record["model"])
        behaviour = self.behaviours.get(model, Behaviour())
        if behaviour.mode == "http":
            return _failure(model, behaviour.status, behaviour.code, behaviour)
        if behaviour.mode == "empty":
            return JSONResponse({"created": 0, "data": []}, headers=_cost_header(behaviour))
        if behaviour.mode == "garbage":
            return JSONResponse(
                {"created": 0, "data": [{"b64_json": base64.b64encode(b"nope").decode()}]},
                headers=_cost_header(behaviour),
            )
        width, height = behaviour.size or default_size
        if behaviour.as_url:
            return JSONResponse({"created": 0, "data": [{"url": "https://images.example.org/result.png"}]})
        data = noisy_png(width, height) if behaviour.noise else png(width, height, _color_for(model))
        return JSONResponse(
            {"created": 0, "data": [{"b64_json": base64.b64encode(data).decode()}]},
            headers=_cost_header(behaviour),
        )


def _instances(extra_body: object) -> dict[str, object] | None:
    """`extra_body.instances` of a create, with every image's base64 decoded into bytes."""
    if not isinstance(extra_body, dict) or not isinstance(extra_body.get("instances"), dict):
        return None

    def decoded(value: object) -> object:
        if isinstance(value, dict) and "bytesBase64Encoded" in value:
            return {**value, "bytesBase64Encoded": base64.b64decode(value["bytesBase64Encoded"])}
        if isinstance(value, dict):
            return {key: decoded(item) for key, item in value.items()}
        if isinstance(value, list):
            return [decoded(item) for item in value]
        return value

    return decoded(extra_body["instances"])  # type: ignore[return-value]


def _cost_header(behaviour: Behaviour) -> dict[str, str]:
    return {} if behaviour.cost is None else {"x-litellm-response-cost": behaviour.cost}


def _failure(
    model: str, status: int, code: str | None = None, behaviour: Behaviour | None = None
) -> Response:
    message = (behaviour and behaviour.message) or f"stub failure for {model}"
    error = {"message": message, **({"code": code} if code else {})}
    headers = _cost_header(behaviour) if behaviour else None
    return JSONResponse({"error": error}, status_code=status, headers=headers)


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

    def serve(
        self, app: object, *, host: str = "127.0.0.1", port: int = 0, graceful_seconds: int | None = None
    ) -> tuple[str, uvicorn.Server]:
        """`graceful_seconds`: how long a stop waits for open requests (None: until they end)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        config = uvicorn.Config(
            app,
            log_level="warning",
            access_log=False,
            lifespan="on",
            timeout_graceful_shutdown=graceful_seconds,
        )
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
        # Tasks the servers leave behind (such as the SSE library's shutdown watcher) end with the loop.
        asyncio.run_coroutine_threadsafe(_cancel_other_tasks(), self._loop).result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()


async def _cancel_other_tasks() -> None:
    tasks = asyncio.all_tasks() - {asyncio.current_task()}
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def apply_video_options(gateway: GatewayStub, slow_video: list[str], video_mb: list[str]) -> None:
    """The `--slow-video MODEL=SECONDS` and `--video-mb MODEL=MB` options of the command line."""
    for item in slow_video:
        model, _, seconds = item.partition("=")
        gateway.behaviours.setdefault(model, Behaviour()).seconds = float(seconds)
    for item in video_mb:
        model, _, megabytes = item.partition("=")
        behaviour = gateway.behaviours.setdefault(model, Behaviour())
        behaviour.video_bytes = round(float(megabytes) * 1024 * 1024)
        behaviour.chunked = True


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the stub Open WebUI and stub gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--openwebui-port", type=int, default=8081)
    parser.add_argument("--gateway-port", type=int, default=8082)
    parser.add_argument(
        "--slow-video",
        action="append",
        default=[],
        metavar="MODEL=SECONDS",
        help="Video jobs of MODEL complete only after SECONDS (repeatable)",
    )
    parser.add_argument(
        "--cost",
        action="append",
        default=[],
        metavar="MODEL=AMOUNT",
        help="Calls of MODEL report AMOUNT in the gateway's cost header (repeatable)",
    )
    parser.add_argument(
        "--video-mb",
        action="append",
        default=[],
        metavar="MODEL=MB",
        help="Videos of MODEL have MB mebibytes, streamed in chunks without a length (repeatable)",
    )
    args = parser.parse_args()
    openwebui, gateway = OpenWebUIStub(), GatewayStub()
    openwebui_app, gateway_app = openwebui.app(), gateway.app()
    apply_video_options(gateway, args.slow_video, args.video_mb)
    for item in args.cost:
        model, _, amount = item.partition("=")
        gateway.behaviours.setdefault(model, Behaviour()).cost = amount

    async def serve() -> None:
        servers = [
            uvicorn.Server(uvicorn.Config(openwebui_app, host=args.host, port=args.openwebui_port)),
            uvicorn.Server(uvicorn.Config(gateway_app, host=args.host, port=args.gateway_port)),
        ]
        await asyncio.gather(*(server.serve() for server in servers))

    asyncio.run(serve())


if __name__ == "__main__":
    main()
