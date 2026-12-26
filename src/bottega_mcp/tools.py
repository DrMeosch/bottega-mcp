"""The tools, defined once: the MCP endpoint and the REST routes both serve every tool of this registry.

A tool is an async function `async def <name>(caller: Caller, <arguments>) -> Answer` whose arguments are
annotated like an MCP tool's (pydantic `Field`s). The registry derives its argument model and JSON schema
once (`func_metadata` of the MCP SDK), registers it on the MCP server, and the REST routes and OpenAPI
document take the same model and schema. Adding a tool here is the only step that puts it on both.
"""

# No `from __future__ import annotations` here: the tool signatures use values from the settings
# (the bound of `seconds`), which only Python's own deferred annotations can see.

import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata, UntitledJsonSchema, func_metadata
from mcp.types import ContentBlock, TextContent, ToolAnnotations
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from .config import Settings
from .db import DatabaseUnavailable
from .errors import ToolFailure, kind_named, kind_of
from .jobs import ID_PATTERN, Done, Job, JobRunner, Outcome, TooManyJobs, iso
from .metrics import Metrics
from .openwebui import USER_ID
from .routing import has_fallback
from .service import Aspect, Caller, MediaService, Plan, Quality, Rendered, VideoAspect
from .store import MediaStore, PinLimitError, ResultRow, StoredMedia, StoreWriteError

CALLER_KEY = "bottega_mcp_caller"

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

Use this with the job id that generate_image, edit_image, generate_video, extend_video or remix_video \
answered with instead of a result (called with background=true, or when the call took very long). A \
finished job answers with the result exactly as the tool would have: the image is shown, a video comes \
with its link. A running job answers `running`: wait and check again. Results stay available until they \
expire, also after the server restarts."""

RETRY_DESCRIPTION = """Send a request that a model refused for its content policy to the other model.

A refused request is never sent on by itself: the error names the other model and the job id. Tell the user \
about the refusal and ask. Call this only after the user said yes to sending it to the other model, with \
that job id: one call for each yes. It answers like the tool that was refused."""

CANCEL_JOB_DESCRIPTION = """Cancel a job that is still running.

Use this only when the user asks to stop a generation. A video the model had already started may still \
be billed; the answer says so."""

LIST_JOBS_DESCRIPTION = """List the user's jobs (tool calls), newest first.

Each job has its id, tool, state (running, succeeded, failed, cancelled), times, and its result \
handle (with what the gateway reported it cost) or error. Pass `before` (the last job id of a page) for \
the next page. When a media call ended without an answer (a connection error or timeout, for example \
while the server restarted), its job usually still runs: find it here with state `running` and get its \
result with check_job instead of starting the request again."""

DELETE_JOBS_DESCRIPTION = """Delete finished jobs from the user's job list.

Give `job_ids`, or `finished_older_than_hours` to delete every finished job older than that. Running \
jobs are never deleted (cancel them first). The results the jobs made are not deleted."""

LIST_RESULTS_DESCRIPTION = """List the user's results (images and videos), newest first, from every chat.

Use this when the user refers to an earlier result ("the video from yesterday"). Each item has the \
handle, kind, model, the start of the prompt, when it was made and when it expires, what the gateway \
reported it cost (null when it did not say), whether it is pinned, and a link while the file is kept. \
Expired and deleted results stay listed, without a link. Pass `before` (the last handle of a page) for \
the next page."""

GALLERY_LINK_DESCRIPTION = """Get a link to the user's personal gallery of results.

The gallery is a web page with all of the user's images and videos from every chat, newest first, where \
the user can watch, download, pin and delete them, also when the chat is not available. Use this only when \
the user asks for their gallery, for all their results, or says their gallery link expired; no other \
answer carries the link. Give it to the user as a markdown link. It is personal: whoever has it sees and \
can delete the user's results, so it should not be shared."""

PIN_DESCRIPTION = """Pin a result so that it is kept until it is unpinned or deleted.

Results expire after a while (7 days by default); a pinned image or video is kept past that and is never \
deleted to make room. Use this only when the user asks to keep a result. Pins of all users together have a \
size limit: when this pin would cross it, the pin is refused, and the user has to unpin or delete a pinned \
result first."""

UNPIN_DESCRIPTION = """Unpin a result: it expires again at its original expiry time.

When that time has already passed, the result is deleted within a minute. Use this only when the user \
asks to unpin a result or no longer needs to keep it."""

DELETE_RESULT_DESCRIPTION = """Delete one of the user's results for good.

Use this only when the user asks to delete this image or video, never to clean up on your own. Its file \
and prompt are removed at once, also when it is pinned, and its links stop working; it cannot be undone. \
When it is not clear which result the user means, ask first. Each call deletes one result."""

# How long check_job waits for a running job by default, and at most.
CHECK_WAIT_SECONDS = 20.0
MAX_CHECK_WAIT_SECONDS = 60.0
# How much of a prompt list_results and list_jobs show.
PROMPT_EXCERPT_CHARS = 200

ImageRef = Annotated[
    str,
    Field(
        description=(
            "`last`, an image handle (img_...), or an Open WebUI file URL (/api/v1/files/<id>/content)"
        )
    ),
]
VideoRef = Annotated[
    str,
    Field(description="`last_video`, or a video handle (vid_...) of a video this server made"),
]
RESULT_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")
ResultHandle = Annotated[str, Field(description="The result's handle (img_... or vid_...)")]
UserFilter = Annotated[
    str | None,
    Field(
        pattern=USER_ID.pattern,
        description=(
            "Admin tokens only: the Open WebUI user id whose items to reach. An admin reaches every user's "
            "by default; anyone else reaches only their own"
        ),
    ),
]


@dataclass(frozen=True)
class Answer:
    """What a tool answers: the content blocks (all MCP returns), the result it carries, the job it ran
    as, and the data of a list."""

    content: list[ContentBlock]
    result: dict[str, Any] | None = None
    job: dict[str, Any] | None = None
    data: dict[str, Any] | None = None


Handler = Callable[..., Awaitable[Answer]]


@dataclass(frozen=True)
class Tool:
    """One tool: its name (that of `fn`), how clients see it, and its function."""

    name: str
    title: str
    description: str
    fn: Handler
    read_only: bool = False
    destructive: bool = False
    open_world: bool = False
    # The argument model and schema, derived from the signature of `fn` without `caller`.
    metadata: FuncMetadata = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "metadata", func_metadata(self.fn, skip_names=["caller"], structured_output=False)
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        # Generated as the MCP SDK does for its own listing, so that REST and MCP stay the same.
        model = self.metadata.arg_model
        schema = model.model_json_schema(by_alias=True, schema_generator=UntitledJsonSchema)
        schema.pop("title", None)
        return schema

    @property
    def annotations(self) -> ToolAnnotations:
        return ToolAnnotations(
            title=self.title,
            read_only_hint=self.read_only,
            destructive_hint=None if self.read_only else self.destructive,
            open_world_hint=self.open_world,
        )

    def validate(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments as the function takes them. pydantic's ValidationError when they are invalid."""
        return self.metadata.validate_arguments(arguments)


class Registry:
    """The tools of the server, in the order clients list them."""

    def __init__(self, metrics: Metrics) -> None:
        self._tools: dict[str, Tool] = {}
        self._metrics = metrics

    def tool(
        self,
        *,
        title: str,
        description: str,
        read_only: bool = False,
        destructive: bool = False,
        open_world: bool = False,
    ) -> Callable[[Handler], Handler]:
        """Add the decorated function as a tool named like the function."""

        def add(fn: Handler) -> Handler:
            if fn.__name__ in self._tools:
                raise ValueError(f"tool {fn.__name__} is defined twice")
            self._tools[fn.__name__] = Tool(
                fn.__name__, title, description, fn, read_only, destructive, open_world
            )
            return fn

        return add

    def __iter__(self) -> Iterator[Tool]:
        return iter(self._tools.values())

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    async def call(self, tool: Tool, caller: Caller, arguments: dict[str, Any], surface: str) -> Answer:
        """Run a tool with validated arguments, and count the call (its outcome is `ok` or the error kind)."""
        started = time.monotonic()
        outcome = "internal"
        try:
            _check_text(arguments)
            answer = await tool.fn(caller, **arguments)
            outcome = "ok"
            return answer
        except ToolError as exc:
            outcome = kind_of(exc)
            raise
        finally:
            self._metrics.call(tool.name, surface, outcome, time.monotonic() - started)

    def register_mcp(self, mcp: MCPServer) -> None:
        """Serve every tool on the MCP server, with the schema and annotations of the registry."""
        for tool in self:
            mcp.add_tool(
                self._mcp_function(tool),
                name=tool.name,
                title=tool.title,
                description=tool.description,
                annotations=tool.annotations,
                structured_output=False,
            )

    def _mcp_function(self, tool: Tool) -> Callable[..., Awaitable[list[ContentBlock]]]:
        """A function with the tool's arguments (no `caller`) and the MCP context, for the MCP SDK."""
        parameters = [
            parameter
            for name, parameter in inspect.signature(tool.fn, eval_str=True).parameters.items()
            if name != "caller"
        ]

        async def run(ctx: Context, **arguments: Any) -> list[ContentBlock]:
            answer = await self.call(tool, _caller(ctx), arguments, "mcp")
            return answer.content

        context = inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)
        run.__name__ = run.__qualname__ = tool.name
        run.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            [*parameters, context], return_annotation=list[ContentBlock]
        )
        run.__annotations__ = {
            **{parameter.name: parameter.annotation for parameter in parameters},
            "ctx": Context,
            "return": list[ContentBlock],
        }
        return run


def _caller(ctx: Context) -> Caller:
    request = ctx.request_context.request
    state = getattr(request, "scope", {}).get("state") or {}
    caller = state.get(CALLER_KEY)
    if not isinstance(caller, Caller):
        raise ToolFailure("not authenticated", "forbidden")
    return caller


def build_registry(
    settings: Settings,
    *,
    service: MediaService,
    runner: JobRunner,
    store: MediaStore,
    metrics: Metrics,
) -> Registry:
    """The tools of a server with these settings and parts."""
    tools = Registry(metrics)
    video_tools = offered_video_tools(settings)

    @tools.tool(title="Generate image", description=GENERATE_DESCRIPTION, open_world=True)
    async def generate_image(
        caller: Caller,
        prompt: Annotated[str, Field(description="What the new image shows, in detail")],
        aspect: Annotated[Aspect | None, Field(description="Aspect ratio, width:height. Default 1:1")] = None,
        quality: Annotated[
            Quality | None,
            Field(description="`high` for a slower, better model (fine detail, text in the image)"),
        ] = None,
        reference_images: Annotated[
            list[ImageRef] | None, Field(description="Optional images to take style or content from")
        ] = None,
        background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
    ) -> Answer:
        return await run(
            caller,
            lambda: service.generate(
                caller, prompt=prompt, aspect=aspect, quality=quality, reference_images=reference_images
            ),
            background,
        )

    @tools.tool(title="Edit image", description=EDIT_DESCRIPTION, open_world=True)
    async def edit_image(
        caller: Caller,
        prompt: Annotated[str, Field(description="The change to make")],
        image: ImageRef,
        reference_images: Annotated[
            list[ImageRef] | None, Field(description="Optional other images to combine with the image")
        ] = None,
        mask: Annotated[
            str | None,
            Field(description="Optional mask image (handle or Open WebUI file URL) from the user"),
        ] = None,
        background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
    ) -> Answer:
        return await run(
            caller,
            lambda: service.edit(
                caller, prompt=prompt, image=image, reference_images=reference_images, mask=mask
            ),
            background,
        )

    if "generate_video" in video_tools:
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
        # Which of the two each argument is depends on the settings, which no type checker can follow.
        LastFrame = LastFrameArg if offers_last_frame else SkipJsonSchema[LastFrameArg]  # type: ignore[misc]
        References = ReferencesArg if offers_references else SkipJsonSchema[list[ImageRef] | None]  # type: ignore[misc]

        @tools.tool(title="Generate video", description=video_description(settings), open_world=True)
        async def generate_video(
            caller: Caller,
            prompt: Annotated[str, Field(description="What happens in the clip, in detail")],
            image: Annotated[
                str | None,
                Field(
                    description=(
                        "Optional starting frame: `last`, an image handle (img_...), "
                        "or an Open WebUI file URL (/api/v1/files/<id>/content)"
                    )
                ),
            ] = None,
            last_frame: LastFrame = None,  # type: ignore[valid-type]
            reference_images: References = None,  # type: ignore[valid-type]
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
        ) -> Answer:
            return await run(
                caller,
                lambda: service.generate_video(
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

    if "extend_video" in video_tools:

        @tools.tool(title="Extend video", description=EXTEND_DESCRIPTION, open_world=True)
        async def extend_video(
            caller: Caller,
            video: VideoRef,
            prompt: Annotated[str, Field(description="What happens next, in detail")],
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> Answer:
            return await run(
                caller, lambda: service.extend_video(caller, video=video, prompt=prompt), background
            )

    if "remix_video" in video_tools:

        @tools.tool(title="Remix video", description=REMIX_DESCRIPTION, open_world=True)
        async def remix_video(
            caller: Caller,
            video: VideoRef,
            prompt: Annotated[str, Field(description="The change to make, in detail")],
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> Answer:
            return await run(
                caller, lambda: service.remix_video(caller, video=video, prompt=prompt), background
            )

    if has_fallback(settings):

        @tools.tool(title="Retry with the other model", description=RETRY_DESCRIPTION, open_world=True)
        async def retry_with_fallback(
            caller: Caller,
            job_id: Annotated[str, Field(description="The id of the refused job (job_...)")],
            background: Annotated[bool, Field(description=BACKGROUND_HELP)] = False,
        ) -> Answer:
            # The new job is made and paid for as the caller, so only the caller's own job counts, also for
            # an admin.
            job_id = job_id.strip()
            job = await _database(runner.get(caller.user_id, job_id))
            if job is None:
                raise ToolFailure(_no_job(job_id), "not_found")
            return await run(caller, lambda: service.retry_refused(caller, job), background)

    async def run(caller: Caller, planning: Callable[[], Awaitable[Plan]], background: bool) -> Answer:
        """Run a checked tool call as a job, and answer with its result or, when it takes long, its id."""
        user_id = caller.user_id  # a call that acts for no user is refused before anything else
        try:
            runner.reserve(user_id)
        except TooManyJobs as exc:
            raise ToolFailure(str(exc), "rate_limited") from None
        launched = False
        try:
            plan = await planning()
            job_id = await _database(
                runner.create(
                    user_id=user_id,
                    chat_id=caller.chat_id,
                    tool=plan.tool,
                    arguments=plan.arguments,
                    inputs=plan.inputs,
                    caller=caller.client,
                )
            )
            # The job is the runner's: a client that goes away stops waiting for it, not the job.
            runner.launch(job_id, user_id, plan.work, reserved=True)
            launched = True
        finally:
            if not launched:
                runner.release(user_id)
        running = {"job_id": job_id, "tool": plan.tool, "state": "running"}
        if background:
            return _text_answer(
                f"Started job {job_id} ({plan.tool}) in the background. "
                f"Call check_job with job_id {job_id} to get its result.",
                job=running,
            )
        outcome = await runner.wait(job_id, settings.job_wait)
        if outcome is None:
            return _text_answer(
                f"Job {job_id} ({plan.tool}) is still running. "
                f"Call check_job with job_id {job_id} to get its result.",
                job=running,
            )
        return await answer(user_id, plan.tool, job_id, outcome)

    async def answer(user_id: str, tool: str, job_id: str, outcome: Outcome) -> Answer:
        """What the tool answers for a job that ended."""
        job = {"job_id": job_id, "tool": tool, "state": outcome.state}
        if outcome.state == "succeeded" and outcome.handle:
            rendered = await service.render(user_id, tool, Done(outcome.handle, outcome.note))
            return _result_answer(rendered.content, rendered, job)
        if outcome.state == "cancelled":
            return _text_answer("The call was cancelled.", job=job)
        raise ToolFailure(outcome.error or "The call failed.", outcome.error_kind or "internal")

    def _result_answer(content: list[ContentBlock], rendered: Rendered, job: dict[str, Any]) -> Answer:
        return Answer(content, result=_media(rendered.media, job["job_id"]), job=job)

    def _media(stored: StoredMedia | None, job_id: str) -> dict[str, Any] | None:
        if stored is None:
            return None
        return {
            "handle": stored.handle,
            "kind": stored.kind,
            "model": stored.model,
            "mime_type": stored.mime_type,
            "width": stored.width,
            "height": stored.height,
            "size_bytes": stored.size,
            "cost": None if stored.cost is None else float(stored.cost),
            "link": service.link(stored),
            "created_at": iso(stored.created_at),
            "expires_at": iso(stored.expires_at),
            "job_id": job_id,
        }

    @tools.tool(title="Check job", description=CHECK_JOB_DESCRIPTION, read_only=True)
    async def check_job(
        caller: Caller,
        job_id: Annotated[str, Field(description="The job id a tool answered with (job_...)")],
        wait_seconds: Annotated[
            float,
            Field(
                ge=0,
                le=MAX_CHECK_WAIT_SECONDS,
                description="How long to wait for a running job to end before answering `running`",
            ),
        ] = CHECK_WAIT_SECONDS,
    ) -> Answer:
        owner = caller.owner(None)
        job_id = job_id.strip()
        job = await _database(runner.get(owner, job_id))
        if job is None:
            raise ToolFailure(_no_job(job_id), "not_found")
        if not job.finished and wait_seconds > 0:
            await runner.wait(job_id, wait_seconds)
            job = await _database(runner.get(owner, job_id)) or job
        status = f"Job {job.id} ({job.tool}) {job.state}."
        info = {"job_id": job.id, "tool": job.tool, "state": job.state}
        if not job.finished:
            return _text_answer(f"{status} Check again in a minute.", job=info)
        if job.state == "succeeded" and job.result_handle:
            rendered = await service.render(job.user_id, job.tool, Done(job.result_handle, job.result_note))
            return _result_answer([TextContent(type="text", text=status), *rendered.content], rendered, info)
        if job.state == "cancelled":
            return _text_answer(status, job=info)
        raise ToolFailure(
            f"Job {job.id} ({job.tool}) failed: {job.error or 'unknown error'}", kind_named(job.error_kind)
        )

    @tools.tool(title="Cancel job", description=CANCEL_JOB_DESCRIPTION, destructive=True)
    async def cancel_job(
        caller: Caller,
        job_id: Annotated[str, Field(description="The id of the job to cancel (job_...)")],
    ) -> Answer:
        owner = caller.owner(None)
        job_id = job_id.strip()
        cancellation = await _database(runner.cancel(owner, job_id))
        if cancellation is None:
            raise ToolFailure(_no_job(job_id), "not_found")
        job = cancellation.job
        info = {"job_id": job.id, "tool": job.tool, "state": job.state}
        if not cancellation.cancelled:
            return _text_answer(
                f"Job {job.id} ({job.tool}) had already ended: {job.state}. Nothing was cancelled.", job=info
            )
        billing = " The model had already started the video, so it may still be billed."
        return _text_answer(
            f"Cancelled job {job.id} ({job.tool}).{billing if cancellation.billed else ''}", job=info
        )

    @tools.tool(title="List jobs", description=LIST_JOBS_DESCRIPTION, read_only=True)
    async def list_jobs(
        caller: Caller,
        state: Annotated[
            Literal["running", "succeeded", "failed", "cancelled"] | None,
            Field(description="Only jobs in this state"),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many jobs at most")] = 20,
        before: Annotated[str | None, Field(description="List the jobs older than this job id")] = None,
        user: UserFilter = None,
    ) -> Answer:
        owner = caller.owner(user)
        jobs = await _database(runner.find(owner, state=state, limit=limit, before=before))
        costs = await _database(store.costs([job.result_handle for job in jobs if job.result_handle]))
        items = [_job_item(job, costs, with_user=caller.admin) for job in jobs]
        page = {"jobs": items, "next_before": items[-1]["job_id"] if len(items) == limit else None}
        return _data_answer(page)

    @tools.tool(title="Delete jobs", description=DELETE_JOBS_DESCRIPTION, destructive=True)
    async def delete_jobs(
        caller: Caller,
        job_ids: Annotated[list[str] | None, Field(description="The ids of the jobs to delete")] = None,
        finished_older_than_hours: Annotated[
            float | None, Field(ge=0, description="Delete every finished job that ended longer ago than this")
        ] = None,
        user: UserFilter = None,
    ) -> Answer:
        owner = caller.owner(user)
        if not job_ids and finished_older_than_hours is None:
            raise ToolFailure("Give job_ids, or finished_older_than_hours.")
        before = None if job_ids else time.time() - (finished_older_than_hours or 0) * 3600
        deleted, kept = await _database(
            runner.delete(owner, job_ids=[i.strip() for i in job_ids or []], finished_before=before)
        )
        line = f"Deleted {len(deleted)} job{'' if len(deleted) == 1 else 's'}."
        if kept:
            line += f" Still running, so kept (cancel them first): {', '.join(kept)}."
        return _text_answer(line, data={"deleted": deleted, "kept": kept})

    @tools.tool(title="List results", description=LIST_RESULTS_DESCRIPTION, read_only=True)
    async def list_results(
        caller: Caller,
        kind: Annotated[
            Literal["image", "video"] | None, Field(description="Only images or only videos")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many results at most")] = 20,
        before: Annotated[str | None, Field(description="List the results older than this handle")] = None,
        user: UserFilter = None,
    ) -> Answer:
        owner = caller.owner(user)
        rows = await _database(store.find(owner, kind=kind, limit=limit, before=before))
        items = [result_item(row, with_user=caller.admin) for row in rows]
        page: dict[str, Any] = {
            "results": items,
            "next_before": items[-1]["handle"] if len(items) == limit else None,
        }
        return _data_answer(page)

    def result_item(row: ResultRow, *, with_user: bool) -> dict[str, Any]:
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
            "cost": None if row.cost is None else float(row.cost),
        }
        if row.deleted:
            item["deleted"] = True
        if with_user:
            item["user"] = row.user_id
            item["caller"] = row.caller
        stored = None if item["expired"] else store.owned(row.user_id, row.handle)
        if stored is not None and (link := service.link(stored)):
            item["link"] = link
        return item

    if service.links is not None:

        @tools.tool(title="Gallery link", description=GALLERY_LINK_DESCRIPTION, destructive=True)
        async def gallery_link(
            caller: Caller,
            end_earlier_links: Annotated[
                bool,
                Field(
                    description="true: every gallery link the user got before stops working. Only when the "
                    "user asks for that, for example because a link got into the wrong hands"
                ),
            ] = False,
        ) -> Answer:
            url, expires = await _database(
                service.gallery_link(caller.user_id, end_earlier=end_earlier_links)
            )
            earlier = "no longer work" if end_earlier_links else "keep working until they expire"
            return _text_answer(
                f"Gallery link for the user (all their results from every chat), valid until {iso(expires)}: "
                f"{url} It is personal: anyone with it sees the user's results. Earlier gallery links "
                f"{earlier}.",
                data={"gallery": url, "expires_at": iso(expires)},
            )

    @tools.tool(title="Pin result", description=PIN_DESCRIPTION)
    async def pin_result(caller: Caller, handle: ResultHandle) -> Answer:
        handle = handle.strip()
        try:
            entry = await _database(store.pin(caller.owner(None), handle, by=_actor(caller)))
        except PinLimitError as exc:
            raise ToolFailure(str(exc), "conflict") from None
        if entry is None:
            raise _no_result(handle)
        return _text_answer(
            f"Pinned {handle}: it is kept until it is unpinned or deleted.",
            data={"handle": handle, "pinned": True},
        )

    @tools.tool(title="Unpin result", description=UNPIN_DESCRIPTION)
    async def unpin_result(caller: Caller, handle: ResultHandle) -> Answer:
        handle = handle.strip()
        entry = await _database(store.unpin(caller.owner(None), handle, by=_actor(caller)))
        if entry is None:
            raise _no_result(handle)
        if entry.expires_at <= time.time():
            when = f"Its expiry ({iso(entry.expires_at)}) has passed, so it is deleted within a minute."
        else:
            when = f"It expires at {iso(entry.expires_at)}."
        return _text_answer(
            f"Unpinned {handle}. {when}",
            data={"handle": handle, "pinned": False, "expires_at": iso(entry.expires_at)},
        )

    @tools.tool(title="Delete result", description=DELETE_RESULT_DESCRIPTION, destructive=True)
    async def delete_result(caller: Caller, handle: ResultHandle) -> Answer:
        handle = handle.strip()
        entry = await _database(store.delete(caller.owner(None), handle, by=_actor(caller)))
        if entry is None:
            raise _no_result(handle)
        return _text_answer(
            f"Deleted {handle}: its file and its prompt are gone, and its links no longer work.",
            data={"handle": handle, "deleted": True},
        )

    return tools


# What PostgreSQL and the gateway cannot take in a text: NUL, and half of a surrogate pair.
_NOT_TEXT = re.compile("[\x00\ud800-\udfff]")


def _check_text(value: Any) -> None:
    """Refuse arguments with a character that is not valid text, also inside lists."""
    if isinstance(value, str):
        if _NOT_TEXT.search(value):
            raise ToolFailure(
                "The arguments hold a character that is not valid text (NUL or a lone surrogate)."
            )
    elif isinstance(value, dict):
        for item in value.values():
            _check_text(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _check_text(item)


def _text_answer(
    text: str, *, job: dict[str, Any] | None = None, data: dict[str, Any] | None = None
) -> Answer:
    return Answer([TextContent(type="text", text=text)], job=job, data=data)


def _data_answer(data: dict[str, Any]) -> Answer:
    return _text_answer(json.dumps(data, ensure_ascii=False), data=data)


def _actor(caller: Caller) -> str:
    """Who pins, unpins or deletes, as the row records it: the user, or an admin client acting for no user."""
    return caller.user.id if caller.user is not None else caller.client


def _no_result(handle: str) -> ToolFailure:
    if not RESULT_HANDLE.fullmatch(handle):
        return ToolFailure(
            f"{handle[:40]!r} is not a result handle: handles look like img_ or vid_ and 10 hex digits."
        )
    return ToolFailure(
        f"You have no result {handle} that is still kept: the handle is wrong, or it expired or was deleted.",
        "not_found",
    )


async def _database[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except DatabaseUnavailable as exc:
        raise ToolFailure(str(exc), "unavailable") from None
    except StoreWriteError as exc:
        raise ToolFailure(str(exc), "storage") from None


def offered_video_tools(settings: Settings) -> list[str]:
    """The video tools a server with these settings offers. Each needs a public URL (its result reaches the
    user as a link) and its models."""
    if not settings.public_url:
        return []
    return [
        name
        for name, offered in (
            ("generate_video", settings.video_model),
            ("extend_video", settings.video_extend_models),
            ("remix_video", settings.video_remix_models),
        )
        if offered
    ]


def video_description(settings: Settings) -> str:
    """The description of generate_video, with the arguments the configuration offers."""
    text = VIDEO_DESCRIPTION
    if settings.video_last_frame_models:
        text += VIDEO_LAST_FRAME_HELP
    if settings.video_reference_models:
        text += VIDEO_REFERENCES_HELP.format(limit=settings.video_max_reference_images)
    return text + VIDEO_DESCRIPTION_END


def _no_job(job_id: str) -> str:
    if not ID_PATTERN.fullmatch(job_id):
        return f"{job_id[:40]!r} is not a job id: job ids look like job_ followed by 22 characters."
    return f"You have no job {job_id}: the id is wrong, or the job was deleted."


def _job_item(job: Job, costs: dict[str, Decimal | None], *, with_user: bool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "job_id": job.id,
        "tool": job.tool,
        "state": job.state,
        "created_at": iso(job.created_at),
        "finished_at": iso(job.finished_at),
    }
    if job.result_handle:
        item["result"] = job.result_handle
        cost = costs.get(job.result_handle)
        item["cost"] = None if cost is None else float(cost)
    if job.error:
        item["error"] = job.error
    if job.chat_id:
        item["chat_id"] = job.chat_id
    if with_user:
        item["user"] = job.user_id
        item["caller"] = job.caller
    prompt = job.arguments.get("prompt")
    if isinstance(prompt, str):
        item["prompt"] = _excerpt(prompt)
    return item


def _excerpt(prompt: str) -> str:
    """The prompt, shortened to its start when it is long."""
    if len(prompt) <= PROMPT_EXCERPT_CHARS:
        return prompt
    return prompt[: PROMPT_EXCERPT_CHARS - 3].rstrip() + "..."
