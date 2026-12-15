"""The ASGI application: MCP over Streamable HTTP behind Open WebUI session auth, the same tools as REST
routes behind client tokens, the probes, the metrics and the download links."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any, BinaryIO

import anyio
import httpx2
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, images, videos
from .access import TokenTable, bearer, is_local_scrape
from .config import Settings
from .db import Database, DatabaseUnavailable
from .gateway import Gateway
from .jobs import JobRunner
from .metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from .metrics import Metrics
from .openwebui import AuthError, OpenWebUI
from .rest import CHAT_ID_HEADER, RestApi
from .service import Caller, LinkSigner, MediaService
from .store import MediaStore
from .tools import CALLER_KEY, build_registry, offered_video_tools

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Image tools. Use generate_image to create a new image and edit_image to change an image that is "
    "already in the chat. Every result ends with a handle (img_...) that later calls can use. Every call "
    "runs as a job: when one answers with a job id instead of its result, call check_job with that id; "
    "when one ends without any answer, list_jobs shows it, still running. list_results lists the "
    "user's earlier results, also those of other chats and days."
)

VIDEO_INSTRUCTIONS = (
    " Use generate_video only when the user asks for a video; it takes minutes, and its result is a "
    "link to the video (handle vid_...), not an image."
)
EXTEND_INSTRUCTIONS = " Use extend_video to continue a video this server made into a longer one."
REMIX_INSTRUCTIONS = " Use remix_video to change a video this server made from a prompt."

# How often the heartbeats of the jobs are renewed (and what waits for the database is written).
MAINTENANCE_SECONDS = 5.0
# How long /readyz waits for the gateway, and how long it keeps the gateway's answer.
GATEWAY_CHECK_SECONDS = 3.0
GATEWAY_CHECK_TTL_SECONDS = 20.0


def create_app(settings: Settings) -> Starlette:
    """Build the server. One process owns the result store, its directory and its database, so run a
    single worker, and one server per database.

    Raises StoreDirectoryError when the store directory cannot be used.
    """
    db = Database(settings.database_url)
    # Loading the store at startup takes over the results an earlier process left.
    store = MediaStore(
        settings.store_dir,
        db=db,
        ttl_seconds=settings.store_ttl_seconds,
        max_bytes=settings.store_max_bytes,
        min_free_bytes=settings.store_min_free_bytes,
    )
    runner = JobRunner(db, files=store)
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

    if not settings.public_url and (
        settings.video_model or settings.video_extend_models or settings.video_remix_models
    ):
        logger.warning("Video generation is off: MEDIA_MCP_PUBLIC_URL is not set.")
    instructions = INSTRUCTIONS + video_instructions(offered_video_tools(settings))
    mcp = MCPServer("media-mcp", version=__version__, instructions=instructions, log_level=settings.log_level)

    metrics = Metrics()
    registry = build_registry(settings, service=service, runner=runner, store=store, metrics=metrics)
    registry.register_mcp(mcp)
    tokens = TokenTable(settings.client_tokens)
    rest = RestApi(registry, tokens, jwt_secret=settings.openwebui_jwt_secret)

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

    ready = False
    gateway_checked: tuple[float, str | None] | None = None

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def gateway_problem() -> str | None:
        """Why the gateway is not usable (None: it is), asked at most every GATEWAY_CHECK_TTL_SECONDS."""
        nonlocal gateway_checked
        now = time.monotonic()
        if gateway_checked is None or now - gateway_checked[0] >= GATEWAY_CHECK_TTL_SECONDS:
            gateway_checked = (now, await gateway.check(GATEWAY_CHECK_SECONDS))
        return gateway_checked[1]

    async def readyz(_: Request) -> Response:
        """Ready once the database is migrated and the results are loaded, while the database and the
        gateway answer. Each check is reported on its own."""
        checks: dict[str, Any] = {"database": False, "gateway": None}

        async def check_database() -> None:
            checks["database"] = ready and await db.ping()

        async def check_gateway() -> None:
            checks["gateway"] = await gateway_problem()

        # At once, so that the answer comes within the health check's timeout when both hang.
        async with anyio.create_task_group() as group:
            group.start_soon(check_database)
            group.start_soon(check_gateway)
        database_ok: bool = checks["database"]
        problem: str | None = checks["gateway"]
        gateway_status: dict[str, Any] = {"ok": problem is None}
        if problem is not None:
            gateway_status["detail"] = problem
        ok = ready and database_ok and problem is None
        body = {
            "status": "ready" if ok else "not ready",
            "server": {"ok": ready},
            "database": {"ok": database_ok},
            "gateway": gateway_status,
        }
        return JSONResponse(body, status_code=200 if ok else 503)

    async def metrics_endpoint(request: Request) -> Response:
        """The Prometheus metrics, for a client token or a scraper on a local network that reaches the
        server directly (not through a reverse proxy)."""
        presented = bearer(request.headers)
        allowed = (presented is not None and tokens.find(presented) is not None) or is_local_scrape(
            request.scope.get("client"), request.scope.get("headers", [])
        )
        if not allowed:
            logger.warning("metrics refused: no client token, and not a local scrape")
            return JSONResponse(
                {"error": "A client token of media-mcp is required: Authorization: Bearer <token>."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        body = await metrics.render(runner.count_by_state, store.spend)
        return Response(body, media_type=METRICS_CONTENT_TYPE)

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

    async def maintain() -> None:
        """Renew the jobs' heartbeats, write what waited for the database, and delete expired results on
        time, also while nobody uses the server."""
        swept = time.monotonic()
        while True:
            await anyio.sleep(MAINTENANCE_SECONDS)
            try:
                await runner.maintain()
                if time.monotonic() - swept >= SWEEP_SECONDS:
                    swept = time.monotonic()
                    await store.expire()
                elif store.unwritten:
                    await store.flush()
            except DatabaseUnavailable:
                pass
            except Exception:
                logger.exception("a maintenance round failed; it is tried again")

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        nonlocal ready
        # Connects (waiting for a database that starts after the server), migrates, loads the results.
        await db.open()
        try:
            await store.load()
            async with (
                openwebui_client,
                gateway_client,
                runner.running(grace_seconds=settings.shutdown_grace_seconds),
            ):
                await runner.recover(service.resume)
                async with mcp.session_manager.run(), anyio.create_task_group() as tasks:
                    tasks.start_soon(maintain)
                    ready = True
                    try:
                        yield
                    finally:
                        ready = False
                        # Results stay on disk until they expire, also across a restart.
                        tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await db.close()

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/readyz", readyz, methods=["GET"]),
            Route("/metrics", metrics_endpoint, methods=["GET"]),
            *rest.routes(),
            Route("/images/{handle}", download, methods=["GET"]),
            Mount("/", app=SessionAuth(mcp_app, openwebui)),
        ],
        lifespan=lifespan,
    )
    # The tools this server serves, for the tests that compare MCP, REST and OpenAPI.
    app.state.registry = registry
    return app


# One byte range, as browsers request to play and seek in a video: start-end, start- or -suffix.
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")
# Downloads are read from disk and sent in chunks of this size.
CHUNK_BYTES = 256 * 1024
# How often expired results are deleted, in seconds.
SWEEP_SECONDS = 60.0


def video_instructions(tools: list[str]) -> str:
    """The part of the server instructions about the video tools that are offered."""
    text = VIDEO_INSTRUCTIONS if "generate_video" in tools else ""
    text += EXTEND_INSTRUCTIONS if "extend_video" in tools else ""
    text += REMIX_INSTRUCTIONS if "remix_video" in tools else ""
    return text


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
