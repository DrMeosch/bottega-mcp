"""The ASGI application: MCP over Streamable HTTP behind Open WebUI session auth."""

# No `from __future__ import annotations` here: the tool signatures use values from the settings
# (the bound of `seconds`), which only Python's own deferred annotations can see.

import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable
from typing import Annotated, Any, Literal

import anyio
import httpx2
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock, TextContent, ToolAnnotations
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, images, videos
from .config import Settings
from .db import Database, DatabaseUnavailable
from .gallery import Gallery
from .gateway import Gateway
from .jobs import ID_PATTERN, Done, Job, JobRunner, Outcome, iso
from .openwebui import AuthError, OpenWebUI
from .service import Aspect, Caller, LinkSigner, MediaService, Plan, Quality, VideoAspect
from .serving import ranged
from .store import MediaStore, ResultRow, StoreWriteError

logger = logging.getLogger(__name__)

CALLER_KEY = "media_mcp_caller"

INSTRUCTIONS = (
    "Image tools. Use generate_image to create a new image and edit_image to change an image that is "
    "already in the chat. Every result ends with a handle (img_...) that later calls can use. Every call "
    "runs as a job: when one answers with a job id instead of its result, call check_job with that id; "
    "when one ends without any answer, list_jobs shows it, still running. list_results lists the "
    "user's earlier results, also those of other chats and days. pin_result keeps a result past its "
    "expiry until unpin_result."
)

GALLERY_INSTRUCTIONS = (
    " Answers that name a result end with the user's personal gallery link (all their results as web "
    "pages, also when the chat is not available); gallery_link gives a fresh one."
)

VIDEO_INSTRUCTIONS = (
    " Use generate_video only when the user asks for a video; it takes minutes, and its result is a "
    "link to the video (handle vid_...), not an image."
)
EXTEND_INSTRUCTIONS = " Use extend_video to continue a video this server made into a longer one."
REMIX_INSTRUCTIONS = " Use remix_video to change a video this server made from a prompt."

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
image the user attached (/api/v1/files/<id>/content). The clip then starts from that image."""

VIDEO_LAST_FRAME_HELP = """ To make the clip end on a given image, pass it as `last_frame` (the same \
kinds of reference); with `image` too, the clip goes from the first frame to the last."""

VIDEO_REFERENCES_HELP = """ To show a character, object or product as it looks in images in the chat, \
pass them as `reference_images` (at most {limit}; not together with `image`)."""

VIDEO_DESCRIPTION_END = """

The video is not shown in the chat by itself. The text result names the video's handle (vid_...) and \
a link to the video: give that link to the user as a markdown link. \
Videos cannot be passed to the image tools."""

EXTEND_DESCRIPTION = """Continue an existing video clip: the new clip is the old one plus a continuation.

Use this when the user asks to make a video longer or to continue it ("and then he walks away"). Pass the \
video as `video`: `last_video` for the most recent video this tool server made in this chat, or its \
handle (vid_...). Describe what happens next in the prompt; the model decides how long the added part \
is (Veo: about 7 seconds). Only a video this server made and still keeps can be extended. It takes \
minutes and is billed like a new video; make one call per request.

The text result names the new video's handle (vid_...) and a link to it: give that link to the user as \
a markdown link. The original video stays as it was."""

REMIX_DESCRIPTION = """Change an existing video clip from a prompt: the result is a new, changed clip.

Use this when the user asks to change a video that is already in the chat ("make it night", "in \
watercolour"). Pass the video as `video`: `last_video` for the most recent video this tool server made \
in this chat, or its handle (vid_...). Describe the change in the prompt. Only a video this server made \
and still keeps can be remixed. It takes minutes and is billed like a new video; make one call per \
request.

The text result names the new video's handle (vid_...) and a link to it: give that link to the user as \
a markdown link. The original video stays as it was."""

BACKGROUND_HELP = (
    "true: answer at once with a job id and make the result in the background; get it with check_job. "
    "Default false: wait for the result (a very long call answers with the job id instead)."
)

CHECK_JOB_DESCRIPTION = """Get the state of a job, and its result once it has one.

Use this with the job id that generate_image, edit_image or generate_video answered with instead of a \
result (called with background=true, or when the call took very long). A finished job answers with the \
result exactly as the tool would have: the image is shown, a video comes with its link. A running job \
answers `running`: wait and check again. Results stay available until they expire, also after the \
server restarts."""

CANCEL_JOB_DESCRIPTION = """Cancel a job that is still running.

Use this only when the user asks to stop a generation. A video the model had already started may still \
be billed; the answer says so."""

LIST_JOBS_DESCRIPTION = """List the user's jobs (tool calls), newest first.

Each job has its id, tool, state (running, succeeded, failed, cancelled), times, and its result \
handle or error. Pass `before` (the last job id of a page) for the next page. When a media call ended \
without an answer (a connection error or timeout, for example while the server restarted), its job \
usually still runs: find it here with state `running` and get its result with check_job instead of \
starting the request again."""

DELETE_JOBS_DESCRIPTION = """Delete finished jobs from the user's job list.

Give `job_ids`, or `finished_older_than_hours` to delete every finished job older than that. Running \
jobs are never deleted (cancel them first). The results the jobs made are not deleted."""

LIST_RESULTS_DESCRIPTION = """List the user's results (images and videos), newest first, from every chat.

Use this when the user refers to an earlier result ("the video from yesterday"). Each item has the \
handle, kind, model, the start of the prompt, when it was made and when it expires, whether it is \
pinned, and a link while the file is kept. Expired and deleted results stay listed, without a link. Pass \
`before` (the last handle of a page) for the next page."""

GALLERY_LINK_DESCRIPTION = """Get a fresh link to the user's personal gallery of results.

The gallery is a web page with all of the user's images and videos from every chat, newest first, \
where the user can watch, download, pin and delete them, also when the chat is not available. Use this \
when the user asks for their gallery, for all their results, or says their gallery link expired. Give \
the link to the user as a markdown link. It is personal: whoever has it sees and can delete the \
user's results, so it should not be shared."""

PIN_DESCRIPTION = """Pin a result so that it is kept until it is unpinned or deleted.

Results expire after a while (7 days by default); a pinned image or video is kept past that and is never \
deleted to make room. Use this only when the user asks to keep a result."""

UNPIN_DESCRIPTION = """Unpin a result: it expires again at its original expiry time.

When that time has already passed, the result is deleted within a minute. Use this only when the user \
asks to unpin a result or no longer needs to keep it."""

ResultHandle = Annotated[str, Field(description="The result's handle (img_... or vid_...)")]

# How long check_job waits for a running job by default, and at most.
CHECK_WAIT_SECONDS = 20.0
MAX_CHECK_WAIT_SECONDS = 60.0
# How much of a prompt list_results shows.
PROMPT_EXCERPT_CHARS = 200
# How often the heartbeats of the jobs are renewed (and what waits for the database is written).
MAINTENANCE_SECONDS = 5.0

VideoRef = Annotated[
    str,
    Field(description="`last_video`, or a video handle (vid_...) of a video this server made"),
]

ImageRef = Annotated[
    str,
    Field(
        description=(
            "`last`, an image handle (img_...), or an Open WebUI file URL (/api/v1/files/<id>/content)"
        )
    ),
]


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
    gallery = None
    if settings.public_url:
        # A key that outlives the process, so that links keep working after a restart.
        key = settings.link_signing_key.encode() if settings.link_signing_key else store.link_key()
        links = LinkSigner(settings.public_url, key, gallery_seconds=settings.gallery_link_days * 86400)
        gallery = Gallery(store, links)
    service = MediaService(
        settings,
        store=store,
        openwebui=openwebui,
        gateway=gateway,
        links=links,
    )

    video_links = bool(settings.public_url)
    video_enabled = bool(settings.video_model and video_links)
    video_tools = [
        name
        for name, offered in (
            ("generate_video", video_enabled),
            ("extend_video", video_links and settings.video_extend_models),
            ("remix_video", video_links and settings.video_remix_models),
        )
        if offered
    ]
    if not video_links and (
        settings.video_model or settings.video_extend_models or settings.video_remix_models
    ):
        logger.warning("Video generation is off: MEDIA_MCP_PUBLIC_URL is not set.")
    instructions = (
        INSTRUCTIONS + video_instructions(video_tools) + (GALLERY_INSTRUCTIONS if links is not None else "")
    )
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
        background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        return await run(
            caller,
            service.generate(
                caller, prompt=prompt, aspect=aspect, quality=quality, reference_images=reference_images
            ),
            background,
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
        background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        return await run(
            caller,
            service.edit(caller, prompt=prompt, image=image, reference_images=reference_images, mask=mask),
            background,
        )

    if video_enabled:
        offers_last_frame = bool(settings.video_last_frame_models)
        offers_references = bool(settings.video_reference_models)
        # An argument the configuration does not offer is not listed, but still read, so that a call that
        # passes it anyway fails with an error that names the capability instead of making a plain video.
        LastFrameArg = Annotated[
            str | None,
            Field(
                description=(
                    "Optional frame the clip ends on: `last`, an image handle (img_...), "
                    "or an Open WebUI file URL (/api/v1/files/<id>/content)"
                )
            ),
        ]
        ReferencesArg = Annotated[
            # The limit is listed, and checked by the tool, which explains it better than a validation error.
            Annotated[
                list[ImageRef], Field(json_schema_extra={"maxItems": settings.video_max_reference_images})
            ]
            | None,
            Field(
                description=(
                    "Optional images of a character, object or product the clip shows, at most "
                    f"{settings.video_max_reference_images}"
                )
            ),
        ]
        HiddenReferencesArg = list[ImageRef] | None

        @mcp.tool(
            name="generate_video",
            description=video_description(settings),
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
            last_frame: LastFrameArg if offers_last_frame else SkipJsonSchema[LastFrameArg] = None,
            reference_images: ReferencesArg
            if offers_references
            else SkipJsonSchema[HiddenReferencesArg] = None,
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
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> list[ContentBlock]:
            caller = _caller(ctx)
            return await run(
                caller,
                service.generate_video(
                    caller,
                    prompt=prompt,
                    image=image,
                    last_frame=last_frame,
                    reference_images=reference_images,
                    aspect=aspect,
                    seconds=seconds,
                ),
                background,
            )

    if video_links and settings.video_extend_models:

        @mcp.tool(
            name="extend_video",
            description=EXTEND_DESCRIPTION,
            structured_output=False,
            annotations=ToolAnnotations(
                title="Extend video", read_only_hint=False, destructive_hint=False, open_world_hint=True
            ),
        )
        async def extend_video(
            video: VideoRef,
            prompt: Annotated[str, Field(description="What happens next, in detail")],
            ctx: Context,
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> list[ContentBlock]:
            caller = _caller(ctx)
            return await run(caller, service.extend_video(caller, video=video, prompt=prompt), background)

    if video_links and settings.video_remix_models:

        @mcp.tool(
            name="remix_video",
            description=REMIX_DESCRIPTION,
            structured_output=False,
            annotations=ToolAnnotations(
                title="Remix video", read_only_hint=False, destructive_hint=False, open_world_hint=True
            ),
        )
        async def remix_video(
            video: VideoRef,
            prompt: Annotated[str, Field(description="The change to make, in detail")],
            ctx: Context,
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> list[ContentBlock]:
            caller = _caller(ctx)
            return await run(caller, service.remix_video(caller, video=video, prompt=prompt), background)

    async def run(caller: Caller, planning: Awaitable[Plan], background: bool) -> list[ContentBlock]:
        """Run a checked tool call as a job, and answer with its result or, when it takes long, its id."""
        plan = await planning
        try:
            job_id = await runner.create(
                user_id=caller.user.id,
                chat_id=caller.chat_id,
                tool=plan.tool,
                arguments=plan.arguments,
                inputs=plan.inputs,
            )
        except (DatabaseUnavailable, StoreWriteError) as exc:
            raise ToolError(str(exc)) from None
        # The job is the runner's: a client that goes away stops waiting for it, not the job.
        runner.launch(job_id, caller.user.id, plan.work)
        if background:
            return _text(
                f"Started job {job_id} ({plan.tool}) in the background. "
                f"Call check_job with job_id {job_id} to get its result."
            )
        outcome = await runner.wait(job_id, settings.job_wait)
        if outcome is None:
            return _text(
                f"Job {job_id} ({plan.tool}) is still running. "
                f"Call check_job with job_id {job_id} to get its result."
            )
        return await answer(caller.user.id, plan.tool, outcome)

    async def answer(user_id: str, tool: str, outcome: Outcome) -> list[ContentBlock]:
        """What the tool answers for a job that ended."""
        if outcome.state == "succeeded" and outcome.handle:
            return await service.render(user_id, tool, Done(outcome.handle, outcome.note))
        if outcome.state == "cancelled":
            return _text("The call was cancelled.")
        raise ToolError(outcome.error or "The call failed.")

    @mcp.tool(
        name="check_job",
        description=CHECK_JOB_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(title="Check job", read_only_hint=True, open_world_hint=False),
    )
    async def check_job(
        job_id: Annotated[str, Field(description="The job id a tool answered with (job_...)")],
        ctx: Context,
        wait_seconds: Annotated[
            float,
            Field(
                ge=0,
                le=MAX_CHECK_WAIT_SECONDS,
                description="How long to wait for a running job to end before answering `running`",
            ),
        ] = CHECK_WAIT_SECONDS,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        job_id = job_id.strip()
        job = await _database(runner.get(caller.user.id, job_id))
        if job is None:
            raise ToolError(_no_job(job_id))
        if not job.finished and wait_seconds > 0:
            await runner.wait(job_id, wait_seconds)
            job = await _database(runner.get(caller.user.id, job_id)) or job
        status = f"Job {job.id} ({job.tool}) {job.state}."
        if not job.finished:
            return _text(f"{status} Check again in a minute.")
        if job.state == "succeeded" and job.result_handle:
            blocks = await service.render(caller.user.id, job.tool, Done(job.result_handle, job.result_note))
            return [TextContent(type="text", text=status), *blocks]
        if job.state == "cancelled":
            return _text(status)
        raise ToolError(f"Job {job.id} ({job.tool}) failed: {job.error or 'unknown error'}")

    @mcp.tool(
        name="cancel_job",
        description=CANCEL_JOB_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Cancel job", read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
    )
    async def cancel_job(
        job_id: Annotated[str, Field(description="The id of the job to cancel (job_...)")], ctx: Context
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        job_id = job_id.strip()
        cancellation = await _database(runner.cancel(caller.user.id, job_id))
        if cancellation is None:
            raise ToolError(_no_job(job_id))
        job = cancellation.job
        if not cancellation.cancelled:
            return _text(f"Job {job.id} ({job.tool}) had already ended: {job.state}. Nothing was cancelled.")
        billing = " The model had already started the video, so it may still be billed."
        return _text(f"Cancelled job {job.id} ({job.tool}).{billing if cancellation.billed else ''}")

    @mcp.tool(
        name="list_jobs",
        description=LIST_JOBS_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(title="List jobs", read_only_hint=True, open_world_hint=False),
    )
    async def list_jobs(
        ctx: Context,
        state: Annotated[
            Literal["running", "succeeded", "failed", "cancelled"] | None,
            Field(description="Only jobs in this state"),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many jobs at most")] = 20,
        before: Annotated[str | None, Field(description="List the jobs older than this job id")] = None,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        jobs = await _database(runner.find(caller.user.id, state=state, limit=limit, before=before))
        items = [_job_item(job) for job in jobs]
        page = {"jobs": items, "next_before": items[-1]["job_id"] if len(items) == limit else None}
        return _text(json.dumps(page, ensure_ascii=False))

    @mcp.tool(
        name="delete_jobs",
        description=DELETE_JOBS_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Delete jobs", read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
    )
    async def delete_jobs(
        ctx: Context,
        job_ids: Annotated[list[str] | None, Field(description="The ids of the jobs to delete")] = None,
        finished_older_than_hours: Annotated[
            float | None, Field(ge=0, description="Delete every finished job that ended longer ago than this")
        ] = None,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        if not job_ids and finished_older_than_hours is None:
            raise ToolError("Give job_ids, or finished_older_than_hours.")
        before = None if job_ids else time.time() - (finished_older_than_hours or 0) * 3600
        deleted, kept = await _database(
            runner.delete(caller.user.id, job_ids=[i.strip() for i in job_ids or []], finished_before=before)
        )
        line = f"Deleted {len(deleted)} job{'' if len(deleted) == 1 else 's'}."
        if kept:
            line += f" Still running, so kept (cancel them first): {', '.join(kept)}."
        return _text(line)

    @mcp.tool(
        name="list_results",
        description=LIST_RESULTS_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(title="List results", read_only_hint=True, open_world_hint=False),
    )
    async def list_results(
        ctx: Context,
        kind: Annotated[
            Literal["image", "video"] | None, Field(description="Only images or only videos")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many results at most")] = 20,
        before: Annotated[str | None, Field(description="List the results older than this handle")] = None,
    ) -> list[ContentBlock]:
        caller = _caller(ctx)
        rows = await _database(store.find(caller.user.id, kind=kind, limit=limit, before=before))
        items = [result_item(caller.user.id, row) for row in rows]
        page: dict[str, Any] = {
            "results": items,
            "next_before": items[-1]["handle"] if len(items) == limit else None,
        }
        if links is not None:
            page["gallery"] = links.gallery_url(caller.user.id)[0]
        return _text(json.dumps(page, ensure_ascii=False))

    def result_item(user_id: str, row: ResultRow) -> dict[str, Any]:
        item: dict[str, Any] = {
            "handle": row.handle,
            "kind": row.kind,
            "model": row.model,
            "prompt": None if row.prompt is None else _excerpt(row.prompt),
            "created_at": iso(row.created_at),
            "expires_at": iso(row.expires_at),
            # Also when its time is up but the next sweep has not deleted it yet.
            "expired": row.lapsed(time.time()),
            "pinned": row.pinned,
        }
        if row.deleted:
            item["deleted"] = True
        stored = None if item["expired"] else store.owned(user_id, row.handle)
        if links is not None and stored is not None:
            item["link"] = links.url(stored)
        return item

    if links is not None:
        signer = links

        @mcp.tool(
            name="gallery_link",
            description=GALLERY_LINK_DESCRIPTION,
            structured_output=False,
            annotations=ToolAnnotations(title="Gallery link", read_only_hint=True, open_world_hint=False),
        )
        async def gallery_link(ctx: Context) -> list[ContentBlock]:
            caller = _caller(ctx)
            url, expires = signer.gallery_url(caller.user.id, fresh=True)
            return _text(
                f"Gallery link for the user (all their results from every chat), valid until {iso(expires)}: "
                f"{url} It is personal: anyone with it sees the user's results. Earlier gallery links keep "
                "working until they expire."
            )

    @mcp.tool(
        name="pin_result",
        description=PIN_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Pin result", read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    async def pin_result(handle: ResultHandle, ctx: Context) -> list[ContentBlock]:
        caller = _caller(ctx)
        handle = handle.strip()
        entry = await _database(store.pin(caller.user.id, handle, by=caller.user.id))
        if entry is None:
            raise ToolError(_no_result(handle))
        return _text(
            f"Pinned {handle}: it is kept until it is unpinned or deleted."
            + service.gallery_field(caller.user.id)
        )

    @mcp.tool(
        name="unpin_result",
        description=UNPIN_DESCRIPTION,
        structured_output=False,
        annotations=ToolAnnotations(
            title="Unpin result", read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    async def unpin_result(handle: ResultHandle, ctx: Context) -> list[ContentBlock]:
        caller = _caller(ctx)
        handle = handle.strip()
        entry = await _database(store.unpin(caller.user.id, handle, by=caller.user.id))
        if entry is None:
            raise ToolError(_no_result(handle))
        if entry.expires_at <= time.time():
            when = f"Its expiry ({iso(entry.expires_at)}) has passed, so it is deleted within a minute."
        else:
            when = f"It expires at {iso(entry.expires_at)}."
        return _text(f"Unpinned {handle}. {when}" + service.gallery_field(caller.user.id))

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

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def readyz(_: Request) -> Response:
        """Ready once the database is migrated and the results are loaded, while the database answers."""
        if ready and await db.ping():
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready"}, status_code=503)

    async def download(request: Request) -> Response:
        handle = request.path_params["handle"]
        expires = request.query_params.get("exp", "")
        signature = request.query_params.get("sig", "")
        if links is None or not links.verify(handle, expires, signature):
            return _not_found()
        entry = service.store.get_unscoped(handle)
        if entry is None:
            return await _gone_or_not_found(store, handle)
        try:
            file = service.store.open(entry)
        except FileNotFoundError:  # deleted since it was found
            return await _gone_or_not_found(store, handle)
        extension = {**images.EXTENSIONS, **videos.EXTENSIONS}.get(entry.mime_type)
        filename = f"{handle}.{extension}" if extension else handle
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'inline; filename="{filename}"',
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        }
        return ranged(request, file, media_type=entry.mime_type, headers=headers)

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

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/readyz", readyz, methods=["GET"]),
            # The gallery pages are under /images/gallery/, beside the download links.
            *([] if gallery is None else gallery.routes()),
            Route("/images/{handle}", download, methods=["GET"]),
            Mount("/", app=SessionAuth(mcp_app, openwebui)),
        ],
        lifespan=lifespan,
    )


CHAT_ID_HEADER = "X-OpenWebUI-Chat-Id"
RESULT_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")

# How often expired results are deleted, in seconds.
SWEEP_SECONDS = 60.0


def video_description(settings: Settings) -> str:
    """The description of generate_video, with the arguments the configuration offers."""
    text = VIDEO_DESCRIPTION
    if settings.video_last_frame_models:
        text += VIDEO_LAST_FRAME_HELP
    if settings.video_reference_models:
        text += VIDEO_REFERENCES_HELP.format(limit=settings.video_max_reference_images)
    return text + VIDEO_DESCRIPTION_END


def video_instructions(tools: list[str]) -> str:
    """The part of the server instructions about the video tools that are offered."""
    text = VIDEO_INSTRUCTIONS if "generate_video" in tools else ""
    text += EXTEND_INSTRUCTIONS if "extend_video" in tools else ""
    text += REMIX_INSTRUCTIONS if "remix_video" in tools else ""
    return text


def _text(text: str) -> list[ContentBlock]:
    return [TextContent(type="text", text=text)]


async def _database[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except DatabaseUnavailable as exc:
        raise ToolError(str(exc)) from None


def _no_job(job_id: str) -> str:
    if not ID_PATTERN.fullmatch(job_id):
        return f"{job_id[:40]!r} is not a job id: job ids look like job_ followed by 22 characters."
    return f"You have no job {job_id}: the id is wrong, or the job was deleted."


def _job_item(job: Job) -> dict[str, Any]:
    item: dict[str, Any] = {
        "job_id": job.id,
        "tool": job.tool,
        "state": job.state,
        "created_at": iso(job.created_at),
        "finished_at": iso(job.finished_at),
    }
    if job.result_handle:
        item["result"] = job.result_handle
    if job.error:
        item["error"] = job.error
    if job.chat_id:
        item["chat_id"] = job.chat_id
    prompt = job.arguments.get("prompt")
    if isinstance(prompt, str):
        item["prompt"] = _excerpt(prompt)
    return item


def _excerpt(prompt: str) -> str:
    """The prompt, shortened to its start when it is long."""
    if len(prompt) <= PROMPT_EXCERPT_CHARS:
        return prompt
    return prompt[: PROMPT_EXCERPT_CHARS - 3].rstrip() + "..."


def _not_found() -> Response:
    return JSONResponse({"error": "not found"}, status_code=404)


async def _gone_or_not_found(store: MediaStore, handle: str) -> Response:
    """The answer for a genuine link to a result that is not kept: 410 when its owner deleted it."""
    with contextlib.suppress(DatabaseUnavailable):
        row = await store.row(None, handle)
        if row is not None and row.deleted:
            return JSONResponse({"error": "deleted"}, status_code=410)
    return _not_found()


def _no_result(handle: str) -> str:
    if not RESULT_HANDLE.fullmatch(handle):
        return f"{handle[:40]!r} is not a result handle: handles look like img_ or vid_ and 10 hex digits."
    return (
        f"You have no result {handle} that is still kept: the handle is wrong, or it expired or was deleted."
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
