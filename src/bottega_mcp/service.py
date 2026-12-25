"""The tools: resolve inputs, route to a model with one fallback, store and return the result."""

from __future__ import annotations

import base64
import contextlib
import functools
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal

import anyio
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent

from . import images
from .config import Settings
from .db import DatabaseUnavailable
from .errors import Kind, ToolFailure, kind_named, kind_of
from .gateway import Gateway, GatewayError, Image, InputImage, StartedVideo, Trouble, Video
from .jobs import INPUT_ROLE, Done, GatewayStart, Job, JobFailed, Progress, Work
from .links import GalleryGenerations, LinkSigner
from .openwebui import FileFetchError, OpenWebUI, User, file_id_from_url
from .routing import (
    EXTEND_VIDEO,
    GENERATE_VIDEO,
    INPUT_LAST_FRAME,
    REFERENCE_IMAGES,
    REMIX_VIDEO,
    Route,
    capability_models,
    generation_route,
    not_offered,
    route_for,
    source_route,
    to_fallback,
)
from .store import MediaStore, Provenance, Scope, StoreDirectoryError, StoredMedia, StoreFullError

logger = logging.getLogger(__name__)


Aspect = Literal["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "21:9"]
Quality = Literal["standard", "high"]
VideoAspect = Literal["16:9", "9:16"]

# Aspect ratio -> OpenAI-style size. The sizes are the 1K resolutions of Gemini image models; gateways
# such as LiteLLM map a WIDTHxHEIGHT size to the nearest aspect ratio the model supports.
ASPECT_SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "16:9": "1376x768",
    "9:16": "768x1376",
    "4:3": "1200x896",
    "3:4": "896x1200",
    "3:2": "1264x848",
    "2:3": "848x1264",
    "4:5": "928x1152",
    "5:4": "1152x928",
    "21:9": "1584x672",
}

# Aspect ratio -> OpenAI-style video size. 720p in both orientations: the sizes the OpenAI videos API
# and LiteLLM's Veo mapping both accept.
VIDEO_SIZES: dict[str, str] = {"16:9": "1280x720", "9:16": "720x1280"}

HANDLE = re.compile(r"^img_[0-9a-f]{10}$")
VIDEO_HANDLE = re.compile(r"^vid_[0-9a-f]{10}$")
MAX_PROMPT_CHARS = 32_000


# How rows name the client of a call through the MCP endpoint (the user's Open WebUI session).
MCP_CLIENT = "openwebui"

NO_USER = (
    "This call acts for no user. A REST call with a service token acts for the user in the "
    "X-OpenWebUI-User-Jwt header that Open WebUI signs (it needs BOTTEGA_MCP_OPENWEBUI_JWT_SECRET); an "
    "admin token needs that header to make a result. A personal token (BOTTEGA_MCP_USER_TOKENS) acts for "
    "its own user."
)
OTHER_USER = "Only an admin token may name another user's results or jobs. Leave `user` out for your own."
# An input file sent with the call itself (the admin studio's uploads), named by its form field.
UPLOAD_PREFIX = "upload:"


@dataclass(frozen=True)
class Caller:
    """Who one tool call is for, and through which client.

    `user` is the Open WebUI user the call acts for (None: none, as for a service token without a forwarded
    user). `token` is that user's own Open WebUI token (MCP only), which reads the user's files. `client`
    names the client in the rows (never a token), and `admin` reaches every user's results and jobs.

    `uploads` are image files sent with the call (the admin studio's), which its arguments name as
    `upload:<name>`; `any_result` lets it take any user's kept result as an input by its handle (the admin
    studio, whose admin sees every user's results), where other calls take only those of their own scope.
    """

    user: User | None
    token: str | None = field(default=None, repr=False)
    chat_id: str | None = None
    client: str = MCP_CLIENT
    admin: bool = False
    uploads: Mapping[str, bytes] = field(default_factory=dict, repr=False, compare=False)
    any_result: bool = False

    @property
    def user_id(self) -> str:
        """The id of the user the call acts for; refused when it acts for none."""
        if self.user is None:
            raise ToolFailure(NO_USER, "forbidden")
        return self.user.id

    @property
    def scope(self) -> Scope:
        return Scope(user_id=self.user_id, chat_id=self.chat_id)

    def owner(self, user: str | None) -> str | None:
        """Whose results and jobs a call reaches: an admin's every user's (None), or `user`'s when it names
        one; anyone else's only their own, and naming another user is refused."""
        if self.admin:
            return user
        if user is not None and user != self.user_id:
            raise ToolFailure(OTHER_USER, "forbidden")
        return self.user_id


@dataclass(frozen=True)
class Rendered:
    """A tool's answer for a result: the content blocks, and the result while it is kept."""

    content: list[ContentBlock]
    media: StoredMedia | None = None


@dataclass(frozen=True)
class _Resumed:
    """A gateway video job that ran before a restart."""

    video_id: str
    model: str
    attempt: int
    started_at: float
    primary_error: str | None
    primary_model: str | None
    cost: Decimal | None


@dataclass(frozen=True)
class ModelResult:
    data: bytes
    info: images.ImageInfo
    model: str
    note: str | None
    cost: Decimal | None = None


@dataclass(frozen=True)
class Plan:
    """A checked tool call, ready to run as a job: the tool, its arguments as the job records them (no
    image bytes and no tokens), and the work that makes the result."""

    tool: str
    arguments: dict[str, Any]
    work: Work
    # The images a video job starts from, ends on or takes after, by role, kept until the job ends.
    inputs: dict[str, bytes] | None = None


VIDEO_TOOLS = frozenset({GENERATE_VIDEO, EXTEND_VIDEO, REMIX_VIDEO})
# The verb of an answer, by tool.
VERBS = {
    "generate_image": "Created",
    "edit_image": "Edited",
    GENERATE_VIDEO: "Created",
    EXTEND_VIDEO: "Extended",
    REMIX_VIDEO: "Remixed",
}
# What extend_video and remix_video do to a video, for errors.
ACTIONS = {EXTEND_VIDEO: "extended", REMIX_VIDEO: "remixed"}
# The reference to the most recent video of this server in the chat (`last` stays the last image).
LAST_VIDEO = "last_video"
# The roles of a video job's input images, as its input files name them (see jobs.input_file).
INPUT_IMAGE = INPUT_ROLE
INPUT_REFERENCE = "reference-"
# In the arguments of a job that retry_with_fallback started: the refused job it repeats.
RETRY_OF = "retry_of"


@dataclass(frozen=True)
class VideoFrames:
    """The images of a video request: the frame it starts from, the frame it ends on, reference images."""

    image: InputImage | None = None
    last_frame: InputImage | None = None
    references: tuple[InputImage, ...] = ()

    @classmethod
    def of(cls, inputs: dict[str, InputImage]) -> VideoFrames:
        references = sorted(
            (int(role.removeprefix(INPUT_REFERENCE)), image)
            for role, image in inputs.items()
            if role.startswith(INPUT_REFERENCE) and role.removeprefix(INPUT_REFERENCE).isdigit()
        )
        return cls(
            inputs.get(INPUT_IMAGE), inputs.get(INPUT_LAST_FRAME), tuple(image for _, image in references)
        )


def video_roles(arguments: dict[str, Any]) -> list[str]:
    """The input roles a generate_video job's arguments need."""
    references = arguments.get("reference_images")
    count = len(references) if isinstance(references, list) else 0
    return [
        *([INPUT_IMAGE] if arguments.get("image") else []),
        *([INPUT_LAST_FRAME] if arguments.get("last_frame") else []),
        *(f"{INPUT_REFERENCE}{index}" for index in range(1, count + 1)),
    ]


# A video resumed after a restart gets at least this long to finish, also when its time is up.
MIN_RESUME_SECONDS = 60.0


def _job_work(tool: str, work: Callable[[Progress], Awaitable[Done]]) -> Work:
    """The work of a job: a tool error becomes the job's error, of the same kind."""

    @functools.wraps(work)
    async def run(progress: Progress) -> Done:
        try:
            return await work(progress)
        except ToolError as exc:
            raise JobFailed(str(exc), kind_of(exc)) from None
        except (OSError, StoreDirectoryError) as exc:
            logger.error("tool=%s outcome=failed store_error=%s", tool, exc)
            raise JobFailed(
                "The server could not store the result (the disk may be full).", "storage"
            ) from None

    return run


def retry_arguments(settings: Settings, job: Job) -> dict[str, Any]:
    """The arguments that send the refused request of `job` to the fallback model; ToolFailure when that
    cannot be done."""
    arguments = dict(job.arguments)
    if job.state != "failed" or job.error_kind != "refused":
        raise ToolFailure(
            f"Job {job.id} was not refused for a content policy, so it cannot be sent to another model.",
            "conflict",
        )
    # A second attempt already went to the fallback model.
    if RETRY_OF in arguments or job.gateway_attempt == 2:
        raise ToolFailure(f"The other model refused the request too (job {job.id}).", "conflict")
    if job.tool not in ("generate_image", "edit_image", GENERATE_VIDEO):
        raise ToolFailure("No other model can do this: only the model that made a video changes it.")
    if not arguments.get("prompt"):
        raise ToolFailure(f"The request of job {job.id} is no longer kept. Make it again.", "not_found")
    if job.tool == GENERATE_VIDEO:
        route = generation_route(
            settings,
            last_frame=bool(arguments.get(INPUT_LAST_FRAME)),
            references=bool(arguments.get(REFERENCE_IMAGES)),
        )
    else:
        route = route_for(settings, quality=arguments.get("quality"), masked=bool(arguments.get("mask")))
    to_fallback(route)
    for name, value in arguments.items():
        if name in ("image", "mask", INPUT_LAST_FRAME):
            arguments[name] = _reference_of(value)
        elif name == REFERENCE_IMAGES:
            arguments[name] = [_reference_of(ref) for ref in value]
    return arguments


async def _not_started(model: str) -> StartedVideo:
    raise GatewayError(f"{model} cannot be started again after a restart")


async def _video_frame(data: bytes, what: str) -> InputImage:
    """An image as a video model takes it (PNG or JPEG)."""
    try:
        frame = await anyio.to_thread.run_sync(
            lambda: images.for_gateway(data, formats=images.VIDEO_FRAME_FORMATS)
        )
    except images.InvalidImageError as exc:
        raise ToolFailure(f"{what}: {exc}") from None
    return InputImage(frame.data, frame.mime_type)


class MediaService:
    def __init__(
        self,
        settings: Settings,
        *,
        store: MediaStore,
        openwebui: OpenWebUI,
        gateway: Gateway,
        links: LinkSigner | None = None,
        generations: GalleryGenerations | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._openwebui = openwebui
        self._gateway = gateway
        self._links = links
        self._generations = generations

    @property
    def store(self) -> MediaStore:
        return self._store

    @property
    def links(self) -> LinkSigner | None:
        return self._links

    async def gallery_link(self, user_id: str, *, end_earlier: bool = False) -> tuple[str, float]:
        """A new gallery link of the user and its expiry; with `end_earlier`, all links made before stop
        working. DatabaseUnavailable when that cannot be written."""
        if self._links is None:
            raise ToolFailure("The gallery is off: this server has no public URL (BOTTEGA_MCP_PUBLIC_URL).")
        if end_earlier and self._generations is not None:
            await self._generations.end_links(user_id)
        return self._links.gallery_url(user_id, fresh=True)

    async def generate(
        self,
        caller: Caller,
        *,
        prompt: str,
        aspect: str | None = None,
        quality: str | None = None,
        reference_images: list[str] | None = None,
        only_fallback: bool = False,
    ) -> Plan:
        prompt = _check_prompt(prompt)
        size = ASPECT_SIZES.get(aspect) if aspect else None
        if aspect and size is None:
            raise ToolFailure(f"aspect must be one of {', '.join(ASPECT_SIZES)}")
        refs = reference_images or []
        self._check_count(len(refs))
        refs = [self._named(caller, ref) for ref in refs]
        references = await self._load_all(caller, [(ref, "reference_images") for ref in refs])
        route = route_for(self._settings, quality=quality, masked=False)
        if only_fallback:
            route = to_fallback(route)
        arguments = _arguments(prompt=prompt, aspect=aspect, quality=quality, reference_images=refs)
        user_id = caller.user_id

        async def work(progress: Progress) -> Done:
            if references:
                inputs = await anyio.to_thread.run_sync(_gateway_inputs, references)

                def call(model: str) -> Awaitable[Image]:
                    return self._gateway.edit(
                        model=model, prompt=prompt, images=inputs, mask=None, size=size, user=user_id
                    )
            else:

                def call(model: str) -> Awaitable[Image]:
                    return self._gateway.generate(model=model, prompt=prompt, size=size, user=user_id)

            result = await self._run_image("generate_image", route, call, progress)
            return await self._keep_image(caller, result, progress, prompt=prompt, tool="generate_image")

        return Plan("generate_image", arguments, _job_work("generate_image", work))

    async def edit(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str,
        reference_images: list[str] | None = None,
        mask: str | None = None,
        only_fallback: bool = False,
    ) -> Plan:
        prompt = _check_prompt(prompt)
        if not image or not image.strip():
            raise ToolFailure("image is required: a handle (img_...), `last`, or an Open WebUI file URL")
        refs = reference_images or []
        self._check_count(1 + len(refs))
        route = route_for(self._settings, quality=None, masked=bool(mask))
        if only_fallback:
            route = to_fallback(route)
        image = self._named(caller, image)
        refs = [self._named(caller, ref) for ref in refs]
        mask = self._named(caller, mask) if mask else None
        loaded = await self._load_all(
            caller,
            [
                (image, "image"),
                *((ref, "reference_images") for ref in refs),
                *([(mask, "mask")] if mask else []),
            ],
        )
        base_and_refs = loaded[: 1 + len(refs)]
        inputs = await anyio.to_thread.run_sync(_gateway_inputs, base_and_refs)
        mask_png: bytes | None = None
        if mask:
            base = inputs[0]
            info = await anyio.to_thread.run_sync(images.inspect, base.data)
            try:
                mask_png = await anyio.to_thread.run_sync(
                    lambda: images.mask_for(loaded[-1], width=info.width, height=info.height)
                )
            except images.InvalidImageError as exc:
                raise ToolFailure(f"mask: {exc}") from None
        arguments = _arguments(prompt=prompt, image=image, reference_images=refs, mask=mask)
        user_id = caller.user_id

        async def work(progress: Progress) -> Done:
            def call(model: str) -> Awaitable[Image]:
                return self._gateway.edit(
                    model=model, prompt=prompt, images=inputs, mask=mask_png, size=None, user=user_id
                )

            result = await self._run_image("edit_image", route, call, progress)
            return await self._keep_image(caller, result, progress, prompt=prompt, tool="edit_image")

        return Plan("edit_image", arguments, _job_work("edit_image", work))

    async def generate_video(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str | None = None,
        last_frame: str | None = None,
        reference_images: list[str] | None = None,
        aspect: str | None = None,
        seconds: int | None = None,
        only_fallback: bool = False,
    ) -> Plan:
        self._check_video_links()
        prompt = _check_prompt(prompt)
        size = VIDEO_SIZES.get(aspect) if aspect else None
        if aspect and size is None:
            raise ToolFailure(f"aspect must be one of {', '.join(VIDEO_SIZES)}")
        self._check_seconds(seconds)
        image = image if image and image.strip() else None
        last_frame = last_frame if last_frame and last_frame.strip() else None
        refs = [ref for ref in reference_images or [] if ref and ref.strip()]
        route = generation_route(self._settings, last_frame=bool(last_frame), references=bool(refs))
        if only_fallback:
            route = to_fallback(route)
        if last_frame and not image:
            raise ToolFailure("last_frame needs image too: the clip goes from the first frame to the last.")
        if refs and (image or last_frame):
            raise ToolFailure(
                "reference_images cannot be combined with image or last_frame: the model takes either "
                "reference images or frames."
            )
        limit = self._settings.video_max_reference_images
        if len(refs) > limit:
            raise ToolFailure(f"Too many reference_images: at most {limit} per video.")
        image = self._named(caller, image) if image else None
        last_frame = self._named(caller, last_frame) if last_frame else None
        refs = [self._named(caller, ref) for ref in refs]
        named = [
            *([(INPUT_IMAGE, image, "image")] if image else []),
            *([(INPUT_LAST_FRAME, last_frame, "last_frame")] if last_frame else []),
            *((f"{INPUT_REFERENCE}{index}", ref, "reference_images") for index, ref in enumerate(refs, 1)),
        ]
        inputs: dict[str, InputImage] = {}
        for role, ref, what in named:
            data = await self._load(caller, ref, what)
            inputs[role] = await _video_frame(data, what)
        arguments = _arguments(
            prompt=prompt,
            image=image,
            last_frame=last_frame,
            reference_images=refs,
            aspect=aspect,
            seconds=seconds,
        )
        frames = VideoFrames.of(inputs)
        user_id = caller.user_id

        def start(model: str) -> Awaitable[StartedVideo]:
            return self._gateway.start_video(
                model=model,
                prompt=prompt,
                size=size,
                seconds=seconds,
                image=frames.image,
                last_frame=frames.last_frame,
                references=frames.references,
                user=user_id,
            )

        return self._video_plan(
            GENERATE_VIDEO, caller, route, prompt, start, arguments, {k: v.data for k, v in inputs.items()}
        )

    async def retry_refused(self, caller: Caller, job: Job) -> Plan:
        """The request of a job that a model refused for its content policy, once more, for the fallback model
        alone. The user asked for that: nothing sends a refused request on by itself."""
        arguments = retry_arguments(self._settings, job)
        tools: dict[str, Callable[..., Awaitable[Plan]]] = {
            "generate_image": self.generate,
            "edit_image": self.edit,
            GENERATE_VIDEO: self.generate_video,
        }
        make = tools[job.tool]
        plan = await make(caller, **arguments, only_fallback=True)
        return replace(plan, arguments={**plan.arguments, RETRY_OF: job.id})

    async def extend_video(self, caller: Caller, *, video: str, prompt: str) -> Plan:
        return await self._from_video(caller, EXTEND_VIDEO, video, prompt)

    async def remix_video(self, caller: Caller, *, video: str, prompt: str) -> Plan:
        return await self._from_video(caller, REMIX_VIDEO, video, prompt)

    async def _from_video(self, caller: Caller, tool: str, video: str, prompt: str) -> Plan:
        """A call that makes a new video from one this server made: extend_video or remix_video."""
        self._check_video_links()
        if not capability_models(self._settings, tool):
            raise not_offered(tool)
        prompt = _check_prompt(prompt)
        source, video_id = await self._load_video(caller, video, tool)
        route = source_route(self._settings, tool, source)
        arguments = _arguments(video=source.handle, prompt=prompt)
        user_id = caller.user_id
        call = self._gateway.extend_video if tool == EXTEND_VIDEO else self._gateway.remix_video

        def start(model: str) -> Awaitable[StartedVideo]:
            return call(model=model, video_id=video_id, prompt=prompt, user=user_id)

        return self._video_plan(tool, caller, route, prompt, start, arguments)

    def _video_plan(
        self,
        tool: str,
        caller: Caller,
        route: Route,
        prompt: str,
        start: Callable[[str], Awaitable[StartedVideo]],
        arguments: dict[str, Any],
        inputs: dict[str, bytes] | None = None,
    ) -> Plan:
        scope = caller.scope
        client = caller.client

        async def work(progress: Progress) -> Done:
            return await self._video_job(
                tool, progress, route=route, scope=scope, client=client, prompt=prompt, start=start
            )

        return Plan(tool, arguments, _job_work(tool, work), inputs or None)

    def _check_video_links(self) -> None:
        if self._links is None:
            raise ToolFailure(
                "Video generation is off: this server has no public URL (BOTTEGA_MCP_PUBLIC_URL)."
            )

    def _check_seconds(self, seconds: int | None) -> None:
        max_seconds = self._settings.video_max_seconds
        if seconds is not None and not 1 <= seconds <= max_seconds:
            raise ToolFailure(f"seconds must be between 1 and {max_seconds}")

    async def _load_video(self, caller: Caller, ref: str, tool: str) -> tuple[StoredMedia, str]:
        """A video result of the caller (`last_video` or its handle) and the gateway's id of it."""
        ref = (ref or "").strip()
        if ref == LAST_VIDEO:
            stored = self._store.last(caller.scope, "video")
            if stored is None:
                raise ToolFailure(
                    "There is no earlier video from this server in this chat (or it has expired). "
                    "Use a video handle (vid_...).",
                    "not_found",
                )
        elif VIDEO_HANDLE.match(ref):
            stored = self._kept(caller, ref)
            if stored is None:
                raise ToolFailure(
                    f"Video {ref} is not available: it has expired or belongs to another chat. "
                    "Only a video this server made and still keeps can be used.",
                    "not_found",
                )
        elif ref == "last" or HANDLE.match(ref):
            raise ToolFailure(
                f"video: {ref} is an image. Pass a video: `{LAST_VIDEO}` or a video handle (vid_...)."
            )
        else:
            raise ToolFailure(
                f"video: {ref[:80]!r} is not a video reference. "
                f"Use `{LAST_VIDEO}` or a video handle (vid_...)."
            )
        try:
            video_id = await self._store.gateway_video_id(stored.handle)
        except DatabaseUnavailable as exc:
            raise ToolFailure(str(exc), "unavailable") from None
        if not video_id:
            raise ToolFailure(
                f"Video {stored.handle} cannot be {ACTIONS[tool]}: the gateway's id of it is not known "
                "(it was made before this server recorded those ids)."
            )
        return stored, video_id

    def resume(self, job: Job, inputs: dict[str, bytes]) -> Work | None:
        """The work that finishes a video job the gateway already runs (after a restart), or None.

        It follows the rules of a job that was never interrupted: when the recorded attempt fails, the
        fallback model is the next attempt.
        """
        if job.tool not in VIDEO_TOOLS or not job.gateway_video_id or not job.gateway_model:
            return None
        if self._links is None:
            return None
        model = job.gateway_model
        attempt = job.gateway_attempt or 1
        arguments = job.arguments
        configured: Route | None = None
        if job.tool == GENERATE_VIDEO:
            # Extending and remixing have no fallback: the model that made the source video does them.
            with contextlib.suppress(ToolError):  # the configuration no longer offers it: no fallback
                configured = generation_route(
                    self._settings,
                    last_frame=bool(arguments.get(INPUT_LAST_FRAME)),
                    references=bool(arguments.get(REFERENCE_IMAGES)),
                )
        fallback = None
        if attempt == 1 and configured is not None and configured.primary == model:
            fallback = configured.fallback
        scope = Scope(job.user_id, job.chat_id)
        prompt = arguments.get("prompt")
        prompt = prompt if isinstance(prompt, str) else ""
        resumed = _Resumed(
            job.gateway_video_id,
            model,
            attempt,
            job.gateway_started_at or job.created_at,
            job.primary_error if attempt == 2 else None,
            job.primary_model if attempt == 2 else None,
            job.gateway_cost,
        )
        tool = job.tool

        async def work(progress: Progress) -> Done:
            start = await self._resumed_start(job, inputs) if fallback else None
            return await self._video_job(
                tool,
                progress,
                route=Route(model, fallback if start is not None else None),
                scope=scope,
                client=job.caller,
                prompt=prompt,
                start=start or _not_started,
                resumed=resumed,
            )

        return _job_work(tool, work)

    async def _resumed_start(
        self, job: Job, inputs: dict[str, bytes]
    ) -> Callable[[str], Awaitable[StartedVideo]] | None:
        """How the fallback starts after a restart, from the job's arguments and kept input files; None
        when something it needs is gone."""
        arguments = job.arguments
        prompt = arguments.get("prompt")
        prompt = prompt if isinstance(prompt, str) else ""
        seconds = arguments.get("seconds")
        seconds = seconds if isinstance(seconds, int) else None
        user_id = job.user_id
        needed = video_roles(arguments)
        frames: dict[str, InputImage] = {}
        for role in needed:
            data = inputs.get(role)
            if data is None:
                return None
            try:
                frames[role] = await _video_frame(data, role)
            except ToolError:
                return None
        kept = VideoFrames.of(frames)
        size = VIDEO_SIZES.get(arguments.get("aspect") or "")
        return lambda model: self._gateway.start_video(
            model=model,
            prompt=prompt,
            size=size,
            seconds=seconds,
            image=kept.image,
            last_frame=kept.last_frame,
            references=kept.references,
            user=user_id,
        )

    async def _video_job(
        self,
        tool: str,
        progress: Progress,
        *,
        route: Route,
        scope: Scope,
        client: str | None,
        prompt: str,
        start: Callable[[str], Awaitable[StartedVideo]],
        resumed: _Resumed | None = None,
    ) -> Done:
        """Run a video job: the primary model, then the fallback once. `start(model)` starts the gateway job;
        `resumed` is a gateway job that is already running, which the first call finishes instead of
        starting a new one."""
        primary_error: GatewayError | None = None

        async def call(model: str, destination: Any) -> tuple[Video, str]:
            nonlocal resumed
            attempt = (resumed.attempt if resumed else 1) if model == route.primary else 2
            gateway = resumed if resumed and model == route.primary else None
            resumed = None
            if gateway is not None:
                video_id, cost = gateway.video_id, gateway.cost
                limit = max(
                    self._settings.video_timeout - (time.time() - gateway.started_at), MIN_RESUME_SECONDS
                )
                logger.info("%s job=%s resumed model=%s", tool, progress.job_id[:12], model)
            else:
                limit = self._settings.video_timeout
            trouble = Trouble()
            with self._time_limit(limit, trouble):
                if gateway is None:
                    try:
                        started = await start(model)
                    except GatewayError as exc:
                        await progress.spent(model, exc.cost)
                        raise
                    video_id, cost = started.video_id, started.cost
                    await progress.gateway_started(
                        GatewayStart(
                            video_id,
                            model,
                            attempt,
                            time.time(),
                            None if primary_error is None else primary_error.reason,
                            None if primary_error is None else route.primary,
                            cost,
                        )
                    )
                try:
                    video = await self._gateway.finish_video(
                        video_id,
                        poll_interval=self._settings.video_poll_interval,
                        destination=destination,
                        make_room=self._store.make_room,
                        on_cost=functools.partial(progress.video_cost, model),
                        trouble=trouble,
                    )
                except GatewayError as exc:
                    if exc.cost:
                        progress.video_cost(model, exc.cost)
                    raise
            return Video(video.path, video.size, video.mime_type, video.cost or cost), video_id

        with self._store.temp_file() as destination:

            async def attempt(model: str) -> tuple[Video, str]:
                nonlocal primary_error
                try:
                    return await call(model, destination)
                except GatewayError as exc:
                    if model == route.primary:
                        primary_error = exc
                    # Free the disk a failed download used while the fallback runs.
                    with contextlib.suppress(OSError):
                        os.truncate(destination, 0)
                    raise

            held_note = None
            if resumed and resumed.primary_error and resumed.primary_model:
                held_note = f"fallback after {resumed.primary_model} failed: {resumed.primary_error}"
            (video, video_id), model, note = await self._run(tool, "Video", route, attempt, progress.job_id)
            return await self._keep_video(
                scope, video, model, note or held_note, prompt, progress, video_id, tool, client
            )

    @staticmethod
    @contextlib.contextmanager
    def _time_limit(seconds: float, trouble: Trouble) -> Iterator[None]:
        """One model's whole video job must end within `seconds`."""
        try:
            with anyio.fail_after(seconds):
                yield
        except TimeoutError:
            last = f" (last: {trouble.reason})" if trouble.reason else ""
            raise GatewayError(f"no video after {seconds:g} seconds{last}", timed_out=True) from None

    async def _keep_video(
        self,
        scope: Scope,
        video: Video,
        model: str,
        note: str | None,
        prompt: str | None,
        progress: Progress,
        video_id: str,
        tool: str,
        client: str | None,
    ) -> Done:
        try:
            with progress.keeping():
                stored = await self._store.add(
                    scope,
                    video.path,
                    kind="video",
                    mime_type=video.mime_type,
                    model=model,
                    provenance=Provenance(
                        prompt=prompt,
                        job_id=progress.job_id,
                        cost=video.cost,
                        gateway_video_id=video_id,
                        tool=tool,
                        caller=client,
                    ),
                )
        except StoreFullError:
            raise ToolFailure("The result video is too large to keep.", "storage") from None
        await self._store.poster(stored)
        return Done(stored.handle, note)

    async def _keep_image(
        self, caller: Caller, result: ModelResult, progress: Progress, *, prompt: str, tool: str
    ) -> Done:
        provenance = Provenance(
            prompt=prompt, job_id=progress.job_id, cost=result.cost, tool=tool, caller=caller.client
        )
        try:
            with self._store.temp_file() as temp:
                self._store.make_room(len(result.data))
                await anyio.to_thread.run_sync(temp.write_bytes, result.data)
                stored = await self._store.add(
                    caller.scope,
                    temp,
                    mime_type=result.info.mime_type,
                    width=result.info.width,
                    height=result.info.height,
                    model=result.model,
                    provenance=provenance,
                )
        except BaseException as exc:
            await progress.spent(result.model, result.cost)
            if isinstance(exc, StoreFullError):
                raise ToolFailure("The result image is too large to keep.", "storage") from None
            raise
        return Done(stored.handle, result.note)

    def link(self, stored: StoredMedia) -> str | None:
        """A signed download link to a kept result, when the server has a public URL."""
        return None if self._links is None else self._links.url(stored)

    async def render(self, user_id: str, tool: str, done: Done) -> Rendered:
        """The answer of the tool `tool` for its result `done` of the user `user_id`: what the call
        answers, and check_job too."""
        stored = self._store.get_unscoped(done.handle)
        if stored is None or stored.scope.user_id != user_id:
            return Rendered(_expired(done.handle))
        verb = VERBS.get(tool, "Created")
        if stored.kind == "video":
            line = f"{verb} video {stored.handle} with {stored.model}"
            if done.note:
                line += f" ({done.note})"
            line += "." + _cost_line(stored)
            if self._links is not None:
                line += f" Video link for the user: {self._links.url(stored)}"
            return Rendered([TextContent(type="text", text=line)], stored)
        try:
            data = await anyio.to_thread.run_sync(self._store.read, stored)
        except FileNotFoundError:
            return Rendered(_expired(done.handle))
        return Rendered(await self._respond(stored, data, done.note, verb=verb), stored)

    def _check_count(self, count: int) -> None:
        if count > self._settings.max_input_images:
            raise ToolFailure(f"Too many input images: at most {self._settings.max_input_images} per call.")

    def _named(self, caller: Caller, ref: str) -> str:
        """An image reference, with `last` replaced by the handle it stands for now, so that the image that is
        loaded, sent and recorded is the same one, whatever ends meanwhile."""
        ref = (ref or "").strip()
        if ref != "last":
            return ref
        stored = self._store.last(caller.scope)
        if stored is None:
            raise ToolFailure(
                "There is no earlier image from this server in this chat (or it has expired). "
                "Use an image handle or the file URL of an image in the chat.",
                "not_found",
            )
        return stored.handle

    async def _load_all(self, caller: Caller, refs: list[tuple[str, str]]) -> list[bytes]:
        """Load (reference, parameter name) pairs in order. `last` was replaced before (`_named`)."""
        return [await self._load(caller, ref, what) for ref, what in refs]

    async def _load(self, caller: Caller, ref: str, what: str) -> bytes:
        if VIDEO_HANDLE.match(ref):
            raise ToolFailure(f"{what}: {ref} is a video. Only images can be used here.")
        if HANDLE.match(ref):
            stored = self._kept(caller, ref)
            if stored is None:
                raise ToolFailure(
                    f"Image {ref} is not available: it has expired or belongs to another chat. "
                    "Ask the user to attach the image again, or use its file URL.",
                    "not_found",
                )
            return await self._read(stored)
        if ref.startswith(UPLOAD_PREFIX):
            return await self._upload(caller, ref, what)
        file_id = file_id_from_url(ref)
        if file_id is None:
            raise ToolFailure(
                f"{what}: {ref[:80]!r} is not an image reference. Use a handle (img_...), `last`, "
                "or an Open WebUI file URL (/api/v1/files/<id>/content)."
            )
        if caller.token is None:
            raise ToolFailure(
                f"{what}: Open WebUI file URLs can only be read through the MCP endpoint, with the user's "
                "Open WebUI session. Use an image handle (img_...) or `last` instead."
            )
        try:
            data = await self._openwebui.fetch_file(caller.token, file_id)
        except FileFetchError as exc:
            raise ToolFailure(f"{what}: {exc}", kind_named(exc.kind, "gateway")) from None
        try:
            await anyio.to_thread.run_sync(images.inspect, data)
        except images.InvalidImageError as exc:
            raise ToolFailure(f"{what}: file {file_id} is {exc}") from None
        return data

    def _kept(self, caller: Caller, handle: str) -> StoredMedia | None:
        """The kept result `handle` when the caller may take it as an input: one of its scope, or any user's
        for a caller with `any_result`."""
        if caller.any_result:
            return self._store.owned(None, handle)
        return self._store.get(caller.scope, handle)

    @staticmethod
    async def _upload(caller: Caller, ref: str, what: str) -> bytes:
        """A file sent with the call, checked to be an image this server reads (by its content, never by its
        name or declared type)."""
        data = caller.uploads.get(ref)
        if data is None:
            raise ToolFailure(
                f"{what}: {ref[:80]!r} names no file sent with this call. Use a handle (img_...), `last`, "
                "or an Open WebUI file URL (/api/v1/files/<id>/content)."
            )
        try:
            await anyio.to_thread.run_sync(images.inspect, data)
        except images.InvalidImageError as exc:
            raise ToolFailure(f"{what}: the uploaded file is {exc}") from None
        return data

    async def _read(self, stored: StoredMedia) -> bytes:
        try:
            return await anyio.to_thread.run_sync(self._store.read, stored)
        except FileNotFoundError:
            # Expired or evicted between finding it and reading it.
            raise ToolFailure(
                f"Image {stored.handle} is not available: it has expired. "
                "Ask the user to attach the image again, or use its file URL.",
                "not_found",
            ) from None

    async def _run_image(
        self, tool: str, route: Route, call: Callable[[str], Awaitable[Image]], progress: Progress
    ) -> ModelResult:
        async def attempt(model: str) -> tuple[Image, images.ImageInfo]:
            try:
                return await self._attempt(model, call, progress)
            except GatewayError as exc:
                await progress.spent(model, exc.cost)
                raise

        (image, info), model, note = await self._run(tool, "Image", route, attempt, progress.job_id)
        return ModelResult(image.data, info, model, note, image.cost)

    async def _run[T](
        self, tool: str, kind: str, route: Route, call: Callable[[str], Awaitable[T]], job_id: str
    ) -> tuple[T, str, str | None]:
        """Call the primary model, and the fallback once after a failure: (result, model, note). A request
        that the primary model refused for its content policy goes to no other one unless the user says so."""
        started = time.monotonic()
        try:
            result = await call(route.primary)
        except GatewayError as first:
            if first.refused:
                self._log(tool, route.primary, "refused", started, first)
                raise ToolFailure(_refusal(kind, route, first, job_id), "refused") from None
            if route.fallback is None:
                self._log(tool, route.primary, "failed", started, first)
                raise ToolFailure(
                    f"{kind} request failed: {route.primary}: {first.reason}", _gateway_kind(first)
                ) from None
            try:
                result = await call(route.fallback)
            except GatewayError as second:
                self._log(tool, route.fallback, "failed", started, second, first_failure=first)
                raise ToolFailure(
                    f"{kind} request failed: {route.primary}: {first.reason}; "
                    f"fallback {route.fallback}: {second.reason}",
                    _gateway_kind(second),
                ) from None
            self._log(tool, route.fallback, "ok", started, first_failure=first)
            return result, route.fallback, f"fallback after {route.primary} failed: {first.reason}"
        self._log(tool, route.primary, "ok", started)
        return result, route.primary, None

    async def _attempt(
        self, model: str, call: Callable[[str], Awaitable[Image]], progress: Progress
    ) -> tuple[Image, images.ImageInfo]:
        image = await call(model)
        try:
            info = await anyio.to_thread.run_sync(images.inspect, image.data)
        except images.InvalidImageError:
            raise GatewayError(
                "the model returned data that is not a readable image", cost=image.cost
            ) from None
        except anyio.get_cancelled_exc_class():
            await progress.spent(model, image.cost)
            raise
        return image, info

    async def _respond(
        self, stored: StoredMedia, data: bytes, note: str | None, *, verb: str
    ) -> list[ContentBlock]:
        small = await anyio.to_thread.run_sync(
            lambda: images.preview(
                data,
                max_side=self._settings.preview_max_side,
                max_bytes=self._settings.preview_max_bytes,
            )
        )
        line = f"{verb} image {stored.handle} with {stored.model}"
        if note:
            line += f" ({note})"
        line += "." + _cost_line(stored)
        width, height = stored.width or 0, stored.height or 0
        if small is None:
            shown = images.EncodedImage(data, stored.mime_type, width, height)
        else:
            shown = small
            line += (
                f" Showing a {small.width}x{small.height} preview of the"
                f" {width}x{height} image; edits use the full image."
            )
            if self._links is not None:
                line += f" Full image: {self._links.url(stored)}"
        if len(shown.data) > self._settings.preview_max_bytes:
            line += " The image is too large to show."
            return [TextContent(type="text", text=line)]
        return [
            ImageContent(type="image", data=base64.b64encode(shown.data).decode(), mime_type=shown.mime_type),
            TextContent(type="text", text=line),
        ]

    @staticmethod
    def _log(
        tool: str,
        model: str,
        outcome: str,
        started: float,
        error: GatewayError | None = None,
        *,
        first_failure: GatewayError | None = None,
    ) -> None:
        logger.info(
            "%s model=%s outcome=%s seconds=%.1f%s%s",
            tool,
            model,
            outcome,
            time.monotonic() - started,
            f" error={error.reason!r}" if error else "",
            f" after_primary_error={first_failure.reason!r}" if first_failure else "",
        )


def _check_prompt(prompt: str) -> str:
    prompt = (prompt or "").strip()
    if not prompt:
        raise ToolFailure("prompt is required")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ToolFailure(f"prompt is too long (at most {MAX_PROMPT_CHARS} characters)")
    return prompt


# Ends what a refusal says happened; what follows it tells the chat model what to do.
NOT_SENT_ON = " It was not sent to another model."


def refusal_for_a_person(error: str) -> str:
    """The error of a refused job without the instructions for the chat model."""
    happened, end, _ = error.rpartition(NOT_SENT_ON)
    return happened + end if end else error


def _refusal(kind: str, route: Route, error: GatewayError, job_id: str) -> str:
    """What a call answers when the model refused its request, and what the user can decide."""
    text = (
        f"{kind} request refused: {route.primary} refused it for its content policy ({error.reason})."
        f"{NOT_SENT_ON}"
    )
    if route.fallback is None:
        return text + " Tell the user; do not send the same request again."
    return text + (
        f" Tell the user, and ask whether to send it to {route.fallback} instead. Only when the user says "
        f"yes, call retry_with_fallback with job_id {job_id}."
    )


def _gateway_kind(error: GatewayError) -> Kind:
    """The kind of a failed model call: the gateway timed out, refused for its rate limit, or failed."""
    if error.timed_out:
        return "gateway_timeout"
    if error.status == 429:
        return "rate_limited"
    return "gateway"


def cost_text(cost: Decimal) -> str:
    """A cost as plain decimal text, without trailing zeros."""
    return f"{cost.normalize():f}"


def _cost_line(stored: StoredMedia) -> str:
    """The sentence that tells what the gateway said a result cost, when it said it."""
    return "" if stored.cost is None else f" Cost reported by the gateway: {cost_text(stored.cost)}."


def _expired(handle: str) -> list[ContentBlock]:
    what = "video" if handle.startswith("vid_") else "image"
    return [
        TextContent(
            type="text", text=f"The result {what} {handle} has expired since and is no longer available."
        )
    ]


def _reference(ref: str) -> str:
    """An image reference as a job records it: a handle as given, a file URL as its file id."""
    file_id = file_id_from_url(ref)
    return f"file:{file_id}" if file_id else ref[:200]


def _reference_of(recorded: str) -> str:
    """The image reference that a job recorded as `recorded` (see `_reference`)."""
    if recorded.startswith(UPLOAD_PREFIX):
        raise ToolFailure(
            "The request used an uploaded file, which is not kept. Make the request again.", "not_found"
        )
    file_id = recorded.removeprefix("file:")
    return recorded if file_id == recorded else f"/api/v1/files/{file_id}/content"


def _arguments(**values: Any) -> dict[str, Any]:
    """A tool call's arguments as its job records them: no image bytes and no tokens."""
    arguments: dict[str, Any] = {}
    for name, value in values.items():
        if value is None or value == []:
            continue
        if name in ("image", "mask", "last_frame"):
            value = _reference(value)
        elif name == "reference_images":
            value = [_reference(ref) for ref in value]
        arguments[name] = value
    return arguments


def _gateway_inputs(datas: list[bytes]) -> list[InputImage]:
    converted = [images.for_gateway(data) for data in datas]
    return [InputImage(image.data, image.mime_type) for image in converted]
