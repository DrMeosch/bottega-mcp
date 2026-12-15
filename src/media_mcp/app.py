"""The ASGI application: MCP over Streamable HTTP behind Open WebUI session auth."""

# No `from __future__ import annotations` here: the tool signatures use values from the settings
# (the bound of `seconds`), which only Python's own deferred annotations can see.

import contextlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from typing import Annotated, BinaryIO

import anyio
import httpx2
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock, ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, images, videos
from .config import Settings
from .gateway import Gateway
from .openwebui import AuthError, OpenWebUI
from .service import Aspect, Caller, LinkSigner, MediaService, Quality, VideoAspect
from .store import MediaStore

logger = logging.getLogger(__name__)

CALLER_KEY = "media_mcp_caller"

INSTRUCTIONS = (
    "Image tools. Use generate_image to create a new image and edit_image to change an image that is "
    "already in the chat. Every result ends with a handle (img_...) that later calls can use."
)

VIDEO_INSTRUCTIONS = (
    " Use generate_video only when the user asks for a video; it takes minutes, and its result is a "
    "link to the video (handle vid_...), not an image."
)

GENERATE_DESCRIPTION = """Generate a new image from a text description.

Use this when the user asks to create, draw, design or imagine a new picture. Do not use it to change \
an image that is already in the chat: use edit_image for that, even when the request is implicit \
("make it night time", "now in blue").

Describe the whole image in the prompt: subject, setting, style, lighting, and any text it must show. \
reference_images are optional images to take a style, character or object from; the new image is \
still generated from the prompt.

The result is shown to the user. The text result names the image's handle (img_...) for later edits."""

EDIT_DESCRIPTION = """Edit an existing image based on a text prompt.

Use this for any change to an image that is already in the chat: an earlier result or an image the \
user attached. Pass that image as `image`:
- `last` for the most recent image this tool server made in this chat,
- its handle (img_...) from an earlier result,
- or, for an image the user attached, its Open WebUI file URL (/api/v1/files/<id>/content).

Describe only the change in the prompt; everything else is kept. Put other images to combine with it \
in reference_images (for example "put the logo from the second image on the mug"). Use mask only when \
the user supplied a mask image: transparent (or white) pixels mark the region to change.

The result is shown to the user. The text result names the new image's handle (img_...)."""

VIDEO_DESCRIPTION = """Generate a short video clip from a text description, optionally starting from an image.

Use this only when the user asks for a video, clip or animation. For a still picture use generate_image. \
Generating a video takes several minutes and costs much more than an image, so make one call per request.

Describe the whole clip in the prompt: subject, action, setting, camera movement, style, and any sound \
or speech. To animate an image that is already in the chat, pass it as `image`: `last` for the most \
recent image this tool server made in this chat, its handle (img_...), or the Open WebUI file URL of an \
image the user attached (/api/v1/files/<id>/content). The clip then starts from that image.

The video is not shown in the chat by itself. The text result names the video's handle (vid_...) and \
a link to the video: give that link to the user as a markdown link. \
Videos cannot be passed to the image tools."""

ImageRef = Annotated[
    str,
    Field(
        description=(
            "`last`, an image handle (img_...), or an Open WebUI file URL (/api/v1/files/<id>/content)"
        )
    ),
]


def create_app(settings: Settings) -> Starlette:
    """Build the server. One process owns the result store and its directory, so run a single worker.

    Raises StoreDirectoryError when the store directory cannot be used.
    """
    # Opening the store takes over the results an earlier process left, and deletes expired ones.
    store = MediaStore(
        settings.store_dir,
        ttl_seconds=settings.store_ttl_seconds,
        max_bytes=settings.store_max_bytes,
        min_free_bytes=settings.store_min_free_bytes,
    )
    openwebui_client = httpx2.AsyncClient(
        base_url=settings.openwebui_url, timeout=settings.openwebui_timeout, follow_redirects=False
    )
    gateway_headers = (
        {"Authorization": f"Bearer {settings.gateway_api_key}"} if settings.gateway_api_key else {}
    )
    gateway_client = httpx2.AsyncClient(
        base_url=settings.gateway_url + "/",
        headers=gateway_headers,
        timeout=httpx2.Timeout(settings.gateway_timeout, connect=10.0),
        follow_redirects=False,
    )
    openwebui = OpenWebUI(openwebui_client, max_file_bytes=settings.max_image_bytes)
    gateway = Gateway(
        gateway_client, max_image_bytes=settings.max_image_bytes, max_video_bytes=settings.max_video_bytes
    )
    links = None
    if settings.public_url:
        # A key that outlives the process, so that links keep working after a restart.
        key = settings.link_signing_key.encode() if settings.link_signing_key else store.link_key()
        links = LinkSigner(settings.public_url, key)
    service = MediaService(
        settings,
        store=store,
        openwebui=openwebui,
        gateway=gateway,
        links=links,
    )

    video_enabled = bool(settings.video_model and settings.public_url)
    if settings.video_model and not settings.public_url:
        logger.warning("Video generation is off: MEDIA_MCP_PUBLIC_URL is not set.")
    instructions = INSTRUCTIONS + (VIDEO_INSTRUCTIONS if video_enabled else "")
    mcp = MCPServer("media-mcp", version=__version__, instructions=instructions, log_level=settings.log_level)

    @mcp.tool(
        name="generate_image",
        description=GENERATE_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Generate image", read_only_hint=False, destructive_hint=False, open_world_hint=True
        ),
    )
    async def generate_image(
        prompt: Annotated[str, Field(description="What the new image shows, in detail")],
        ctx: Context,
        aspect: Annotated[Aspect | None, Field(description="Aspect ratio, width:height. Default 1:1")] = None,
        quality: Annotated[
            Quality | None,
            Field(description="`high` for a slower, better model (fine detail, text in the image)"),
        ] = None,
        reference_images: Annotated[
            list[ImageRef] | None, Field(description="Optional images to take style or content from")
        ] = None,
    ) -> list[ContentBlock]:
        return await service.generate(
            _caller(ctx), prompt=prompt, aspect=aspect, quality=quality, reference_images=reference_images
        )

    @mcp.tool(
        name="edit_image",
        description=EDIT_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Edit image", read_only_hint=False, destructive_hint=False, open_world_hint=True
        ),
    )
    async def edit_image(
        prompt: Annotated[str, Field(description="The change to make")],
        image: ImageRef,
        ctx: Context,
        reference_images: Annotated[
            list[ImageRef] | None, Field(description="Optional other images to combine with the image")
        ] = None,
        mask: Annotated[
            str | None,
            Field(description="Optional mask image (handle or Open WebUI file URL) from the user"),
        ] = None,
    ) -> list[ContentBlock]:
        return await service.edit(
            _caller(ctx), prompt=prompt, image=image, reference_images=reference_images, mask=mask
        )

    if video_enabled:

        @mcp.tool(
            name="generate_video",
            description=VIDEO_DESCRIPTION,
            structured_output=False,
            annotations=ToolAnnotations(
                title="Generate video", read_only_hint=False, destructive_hint=False, open_world_hint=True
            ),
        )
        async def generate_video(
            prompt: Annotated[str, Field(description="What happens in the clip, in detail")],
            ctx: Context,
            image: Annotated[
                str | None,
                Field(
                    description=(
                        "Optional starting frame: `last`, an image handle (img_...), "
                        "or an Open WebUI file URL (/api/v1/files/<id>/content)"
                    )
                ),
            ] = None,
            aspect: Annotated[
                VideoAspect | None,
                Field(description="Aspect ratio, width:height. Default: the model's default (usually 16:9)"),
            ] = None,
            seconds: Annotated[
                int | None,
                Field(
                    ge=1,
                    le=settings.video_max_seconds,
                    description="Length in seconds. Default: the model's default. Models accept only some "
                    "lengths (for example 4, 6 or 8)",
                ),
            ] = None,
        ) -> list[ContentBlock]:
            return await service.generate_video(
                _caller(ctx), prompt=prompt, image=image, aspect=aspect, seconds=seconds
            )

    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        # Answer long calls as SSE streams that send a keep-alive comment every 15 seconds, so that a
        # client with a read timeout (Open WebUI: 300 seconds) keeps waiting for a long video.
        json_response=False,
        # Every request must carry a valid Open WebUI token, which a rebinding page cannot add.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",  # noqa: S104
    )

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def download(request: Request) -> Response:
        handle = request.path_params["handle"]
        expires = request.query_params.get("exp", "")
        signature = request.query_params.get("sig", "")
        entry = service.store.get_unscoped(handle)
        if links is None or entry is None or not links.verify(handle, expires, signature):
            return _not_found()
        try:
            file = service.store.open(entry)
        except FileNotFoundError:  # deleted since it was found
            return _not_found()
        extension = {**images.EXTENSIONS, **videos.EXTENSIONS}.get(entry.mime_type)
        filename = f"{handle}.{extension}" if extension else handle
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        }
        return _ranged(request, file, media_type=entry.mime_type, headers=headers)

    async def sweep() -> None:
        """Delete expired results on time, also while nobody uses the server."""
        while True:
            await anyio.sleep(SWEEP_SECONDS)
            store.expire()

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with (
            openwebui_client,
            gateway_client,
            mcp.session_manager.run(),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(sweep)
            try:
                yield
            finally:
                # Results stay on disk until they expire, also across a restart.
                tasks.cancel_scope.cancel()

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/images/{handle}", download, methods=["GET"]),
            Mount("/", app=SessionAuth(mcp_app, openwebui)),
        ],
        lifespan=lifespan,
    )


CHAT_ID_HEADER = "X-OpenWebUI-Chat-Id"

# One byte range, as browsers request to play and seek in a video: start-end, start- or -suffix.
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")
# Downloads are read from disk and sent in chunks of this size.
CHUNK_BYTES = 256 * 1024
# How often expired results are deleted, in seconds.
SWEEP_SECONDS = 60.0


def _ranged(request: Request, file: BinaryIO, *, media_type: str, headers: dict[str, str]) -> Response:
    """The whole file, or the one byte range the request asks for (HTTP 206), read as it is sent."""
    size = os.fstat(file.fileno()).st_size
    start, end = 0, size - 1
    status = 200
    match = _RANGE.fullmatch(request.headers.get("range", "").strip())
    # An invalid range (end before start) is ignored, as HTTP says: the whole file is sent.
    if match is not None and not match.group(1) == match.group(2) == "":
        if match.group(1):
            first = int(match.group(1))
            if not match.group(2):
                start, end, status = first, size - 1, 206
            elif int(match.group(2)) >= first:
                start, end, status = first, min(int(match.group(2)), size - 1), 206
        else:
            start, end, status = max(0, size - int(match.group(2))), size - 1, 206
        if status == 206 and (start >= size or end < start):
            file.close()
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}"},
                media_type=media_type,
            )
    headers = {**headers, "Content-Length": str(max(0, end - start + 1))}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        _chunks(file, start, end + 1), status_code=status, media_type=media_type, headers=headers
    )


async def _chunks(file: BinaryIO, start: int, stop: int) -> AsyncIterator[bytes]:
    """The bytes from `start` to `stop` of the file, in chunks; the file is closed at the end."""
    try:
        offset = start
        while offset < stop:
            chunk = await anyio.to_thread.run_sync(
                os.pread, file.fileno(), min(CHUNK_BYTES, stop - offset), offset
            )
            if not chunk:
                break
            offset += len(chunk)
            yield chunk
    finally:
        file.close()


def _not_found() -> Response:
    return JSONResponse({"error": "not found"}, status_code=404)


def _caller(ctx: Context) -> Caller:
    request = ctx.request_context.request
    state = getattr(request, "scope", {}).get("state") or {}
    caller = state.get(CALLER_KEY)
    if not isinstance(caller, Caller):
        raise ToolError("not authenticated")
    return caller


class SessionAuth:
    """Require the user's Open WebUI token (tool server auth type "session") on every MCP request."""

    def __init__(self, app: ASGIApp, openwebui: OpenWebUI) -> None:
        self._app = app
        self._openwebui = openwebui

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        scheme, _, token = headers.get("authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            await _unauthorized(send, "a bearer token is required (tool server auth type: session)")
            return
        try:
            user = await self._openwebui.validate(token)
        except AuthError as exc:
            await _unauthorized(send, str(exc))
            return
        chat_id = headers.get(CHAT_ID_HEADER, "").strip()
        if not chat_id or len(chat_id) > 200 or not chat_id.isprintable():
            chat_id = None
        scope.setdefault("state", {})[CALLER_KEY] = Caller(user=user, token=token, chat_id=chat_id)
        await self._app(scope, receive, send)


async def _unauthorized(send: Send, message: str) -> None:
    body = json.dumps({"error": message}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
