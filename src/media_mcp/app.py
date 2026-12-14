"""The ASGI application: MCP over Streamable HTTP behind Open WebUI session auth."""

from __future__ import annotations

import contextlib
import json
import logging
import secrets
from collections.abc import AsyncIterator
from typing import Annotated

import httpx2
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock, ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import Settings
from .gateway import Gateway
from .openwebui import AuthError, OpenWebUI
from .service import Aspect, Caller, LinkSigner, MediaService, Quality
from .store import ImageStore

logger = logging.getLogger(__name__)

CALLER_KEY = "media_mcp_caller"

INSTRUCTIONS = (
    "Image tools. Use generate_image to create a new image and edit_image to change an image that is "
    "already in the chat. Every result ends with a handle (img_...) that later calls can use."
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

ImageRef = Annotated[
    str,
    Field(
        description=(
            "`last`, an image handle (img_...), or an Open WebUI file URL (/api/v1/files/<id>/content)"
        )
    ),
]


def create_app(settings: Settings) -> Starlette:
    """Build the server. One process holds the result store, so run a single worker."""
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
    openwebui = OpenWebUI(
        openwebui_client, cache_seconds=settings.auth_cache_seconds, max_file_bytes=settings.max_image_bytes
    )
    links = None
    if settings.public_url:
        secret = settings.link_secret.encode() if settings.link_secret else secrets.token_bytes(32)
        links = LinkSigner(settings.public_url, secret)
    service = MediaService(
        settings,
        store=ImageStore(ttl_seconds=settings.store_ttl_seconds, max_bytes=settings.store_max_bytes),
        openwebui=openwebui,
        gateway=Gateway(gateway_client, max_image_bytes=settings.max_image_bytes),
        links=links,
    )

    mcp = MCPServer("media-mcp", version=__version__, instructions=INSTRUCTIONS, log_level=settings.log_level)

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

    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # Every request must carry a valid Open WebUI token, which a rebinding page cannot add.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=settings.host,
    )

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def download(request: Request) -> Response:
        handle = request.path_params["handle"]
        expires = request.query_params.get("exp", "")
        signature = request.query_params.get("sig", "")
        image = service.store.get_unscoped(handle)
        if links is None or image is None or not links.verify(handle, expires, signature):
            return JSONResponse({"error": "not found"}, status_code=404)
        return Response(
            image.data,
            media_type=image.mime_type,
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": f'inline; filename="{handle}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with openwebui_client, gateway_client, mcp.session_manager.run():
            yield

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/images/{handle}", download, methods=["GET"]),
            Mount("/", app=SessionAuth(mcp_app, openwebui, chat_id_header=settings.chat_id_header)),
        ],
        lifespan=lifespan,
    )


def _caller(ctx: Context) -> Caller:
    request = ctx.request_context.request
    state = getattr(request, "scope", {}).get("state") or {}
    caller = state.get(CALLER_KEY)
    if not isinstance(caller, Caller):
        raise ToolError("not authenticated")
    return caller


class SessionAuth:
    """Require the user's Open WebUI token (tool server auth type "session") on every MCP request."""

    def __init__(self, app: ASGIApp, openwebui: OpenWebUI, *, chat_id_header: str) -> None:
        self._app = app
        self._openwebui = openwebui
        self._chat_id_header = chat_id_header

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
        chat_id = headers.get(self._chat_id_header, "").strip()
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
