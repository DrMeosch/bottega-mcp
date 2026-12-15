"""The tools: resolve inputs, route to a model with one fallback, store and return the result."""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import anyio
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent

from . import images
from .config import Settings
from .gateway import Gateway, GatewayError, Image, InputImage, Video
from .jobs import Done, GatewayStart, Job, JobFailed, Progress, Work
from .openwebui import FileFetchError, OpenWebUI, User, file_id_from_url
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

# Where the gallery pages are served: under the route of the download links, so that a reverse proxy that
# forwards /images/ serves them too.
GALLERY_PATH = "/images/gallery"
GALLERY_LINK_SECONDS = 30 * 86400
# An expiry has at most this many digits (Unix seconds), so that parsing one stays cheap.
MAX_EXPIRY_DIGITS = 12
_BASE64URL = re.compile(r"[A-Za-z0-9_-]{1,400}")


@dataclass(frozen=True)
class Caller:
    """The authenticated user of one MCP request."""

    user: User
    token: str = field(repr=False)
    chat_id: str | None = None

    @property
    def scope(self) -> Scope:
        return Scope(user_id=self.user.id, chat_id=self.chat_id)


@dataclass(frozen=True)
class Route:
    primary: str
    fallback: str | None


@dataclass(frozen=True)
class _Resumed:
    """A gateway video job that ran before a restart."""

    video_id: str
    model: str
    attempt: int
    started_at: float
    primary_error: str | None
    primary_model: str | None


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
    frame: bytes | None = None


# The verb of an answer, by tool.
VERBS = {"generate_image": "Created", "edit_image": "Edited", "generate_video": "Created"}
VIDEO_TOOL = "generate_video"
# A video resumed after a restart gets at least this long to finish, also when its time is up.
MIN_RESUME_SECONDS = 60.0


def _job_work(tool: str, work: Callable[[Progress], Awaitable[Done]]) -> Work:
    """The work of a job: a tool error becomes the job's error."""

    @functools.wraps(work)
    async def run(progress: Progress) -> Done:
        try:
            return await work(progress)
        except ToolError as exc:
            raise JobFailed(str(exc)) from None
        except (OSError, StoreDirectoryError) as exc:
            logger.error("tool=%s outcome=failed store_error=%s", tool, exc)
            raise JobFailed("The server could not store the result (the disk may be full).") from None

    return run


class LinkSigner:
    """Signed, expiring links (only when a public URL is configured): download links to stored results,
    and each user's gallery link. One key signs both, each with its own message, so that neither can stand
    for the other.

    A gallery token is `<user id, base64url>.<expiry, Unix seconds>.<HMAC-SHA256, base64url>`. It names one
    user and needs no state on the server: it works until its expiry, also after a restart, as long as the
    key is kept.
    """

    def __init__(
        self,
        public_url: str,
        secret: bytes,
        *,
        gallery_seconds: float = GALLERY_LINK_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._public_url = public_url.rstrip("/")
        self._secret = secret
        self._gallery_seconds = max(2, int(gallery_seconds))
        self._clock = clock

    def url(self, entry: StoredMedia) -> str:
        expires = int(entry.expires_at)
        if entry.pinned:
            # A pinned result outlives its expiry: its link lasts as long as a gallery link.
            expires = max(expires, self._current_expiry())
        return (
            f"{self._public_url}/images/{entry.handle}?exp={expires}&sig={self._sign(entry.handle, expires)}"
        )

    def verify(self, handle: str, expires: str, signature: str) -> bool:
        if not expires.isdigit() or int(expires) < self._clock():
            return False
        return hmac.compare_digest(self._sign(handle, int(expires)), signature)

    def _sign(self, handle: str, expires: int) -> str:
        return hmac.new(self._secret, f"{handle}:{expires}".encode(), hashlib.sha256).hexdigest()

    # --- gallery links ---------------------------------------------------------------------------------

    def gallery_url(self, user_id: str, *, fresh: bool = False) -> tuple[str, float]:
        """The gallery link of `user_id` and its expiry.

        The current link is the same for every answer of a period of half the link's lifetime, so that
        answers do not change it each time, and always has more than half of its lifetime left. A `fresh`
        link has the whole lifetime from now. Links made before keep working until their own expiry.
        """
        now = self._clock()
        expires = math.ceil(now + self._gallery_seconds) if fresh else self._current_expiry()
        return f"{self._public_url}{GALLERY_PATH}/{self.gallery_token(user_id, expires)}/", expires

    def gallery_token(self, user_id: str, expires: int) -> str:
        user = base64.urlsafe_b64encode(user_id.encode()).rstrip(b"=").decode()
        return f"{user}.{expires}.{self._gallery_mac(user_id, expires)}"

    def gallery_user(self, token: str) -> str | None:
        """The user a gallery token names, when it is genuine and not expired; else None."""
        parts = token.split(".")
        if len(parts) != 3:
            return None
        user, expires, mac = parts
        if not (_BASE64URL.fullmatch(user) and expires.isdigit() and len(expires) <= MAX_EXPIRY_DIGITS):
            return None
        try:
            user_id = base64.urlsafe_b64decode(user + "=" * (-len(user) % 4)).decode()
        except ValueError:
            return None
        if not hmac.compare_digest(self._gallery_mac(user_id, int(expires)), mac):
            return None
        return user_id if int(expires) >= self._clock() else None

    def form_token(self, gallery_token: str, handle: str) -> str:
        """The token a form of a gallery page carries, bound to the gallery link and to one result."""
        message = f"gallery-form\0{gallery_token}\0{handle}".encode()
        return _base64url(hmac.new(self._secret, message, hashlib.sha256).digest())

    def check_form_token(self, gallery_token: str, handle: str, value: str) -> bool:
        return hmac.compare_digest(self.form_token(gallery_token, handle), value)

    def _current_expiry(self) -> int:
        half = self._gallery_seconds // 2
        return (int(self._clock()) // half + 2) * half

    def _gallery_mac(self, user_id: str, expires: int) -> str:
        message = f"gallery\0{user_id}\0{expires}".encode()
        return _base64url(hmac.new(self._secret, message, hashlib.sha256).digest())


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def route_for(settings: Settings, *, quality: str | None, masked: bool) -> Route:
    if masked:
        if not settings.mask_model:
            raise ToolError("Masked edits are not enabled on this server. Edit without a mask instead.")
        return Route(settings.mask_model, _other(settings.mask_fallback_model, settings.mask_model))
    primary = settings.high_quality_model if quality == "high" else settings.default_model
    return Route(primary, _other(settings.fallback_model, primary))


def video_route(settings: Settings) -> Route:
    if not settings.video_model:
        raise ToolError("Video generation is not enabled on this server.")
    return Route(settings.video_model, _other(settings.video_fallback_model, settings.video_model))


def _other(fallback: str | None, primary: str) -> str | None:
    return fallback if fallback and fallback != primary else None


class MediaService:
    def __init__(
        self,
        settings: Settings,
        *,
        store: MediaStore,
        openwebui: OpenWebUI,
        gateway: Gateway,
        links: LinkSigner | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._openwebui = openwebui
        self._gateway = gateway
        self._links = links

    @property
    def store(self) -> MediaStore:
        return self._store

    @property
    def links(self) -> LinkSigner | None:
        return self._links

    def gallery_field(self, user_id: str) -> str:
        """The short field with the user's current gallery link that answers naming a result end with."""
        if self._links is None:
            return ""
        return f" Gallery of all your results: {self._links.gallery_url(user_id)[0]}"

    async def generate(
        self,
        caller: Caller,
        *,
        prompt: str,
        aspect: str | None = None,
        quality: str | None = None,
        reference_images: list[str] | None = None,
    ) -> Plan:
        prompt = _check_prompt(prompt)
        size = ASPECT_SIZES.get(aspect) if aspect else None
        if aspect and size is None:
            raise ToolError(f"aspect must be one of {', '.join(ASPECT_SIZES)}")
        refs = reference_images or []
        self._check_count(len(refs))
        references = await self._load_all(caller, [(ref, "reference_images") for ref in refs])
        route = route_for(self._settings, quality=quality, masked=False)
        arguments = self._arguments(
            caller, prompt=prompt, aspect=aspect, quality=quality, reference_images=refs
        )

        async def work(progress: Progress) -> Done:
            if references:
                inputs = await anyio.to_thread.run_sync(_gateway_inputs, references)

                def call(model: str) -> Awaitable[Image]:
                    return self._gateway.edit(
                        model=model, prompt=prompt, images=inputs, mask=None, size=size, user=caller.user.id
                    )
            else:

                def call(model: str) -> Awaitable[Image]:
                    return self._gateway.generate(model=model, prompt=prompt, size=size, user=caller.user.id)

            result = await self._run_image("generate_image", route, call)
            return await self._keep_image(caller, result, prompt=prompt, job_id=progress.job_id)

        return Plan("generate_image", arguments, _job_work("generate_image", work))

    async def edit(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str,
        reference_images: list[str] | None = None,
        mask: str | None = None,
    ) -> Plan:
        prompt = _check_prompt(prompt)
        if not image or not image.strip():
            raise ToolError("image is required: a handle (img_...), `last`, or an Open WebUI file URL")
        refs = reference_images or []
        self._check_count(1 + len(refs))
        route = route_for(self._settings, quality=None, masked=bool(mask))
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
                raise ToolError(f"mask: {exc}") from None
        arguments = self._arguments(caller, prompt=prompt, image=image, reference_images=refs, mask=mask)

        async def work(progress: Progress) -> Done:
            def call(model: str) -> Awaitable[Image]:
                return self._gateway.edit(
                    model=model, prompt=prompt, images=inputs, mask=mask_png, size=None, user=caller.user.id
                )

            result = await self._run_image("edit_image", route, call)
            return await self._keep_image(caller, result, prompt=prompt, job_id=progress.job_id)

        return Plan("edit_image", arguments, _job_work("edit_image", work))

    async def generate_video(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str | None = None,
        aspect: str | None = None,
        seconds: int | None = None,
    ) -> Plan:
        if self._links is None:
            raise ToolError("Video generation is off: this server has no public URL (MEDIA_MCP_PUBLIC_URL).")
        route = video_route(self._settings)
        prompt = _check_prompt(prompt)
        size = VIDEO_SIZES.get(aspect) if aspect else None
        if aspect and size is None:
            raise ToolError(f"aspect must be one of {', '.join(VIDEO_SIZES)}")
        max_seconds = self._settings.video_max_seconds
        if seconds is not None and not 1 <= seconds <= max_seconds:
            raise ToolError(f"seconds must be between 1 and {max_seconds}")
        start: InputImage | None = None
        if image and image.strip():
            data = await self._load(caller, image, "image")
            frame = await anyio.to_thread.run_sync(
                lambda: images.for_gateway(data, formats=images.VIDEO_FRAME_FORMATS)
            )
            start = InputImage(frame.data, frame.mime_type)
        arguments = self._arguments(caller, prompt=prompt, image=image, aspect=aspect, seconds=seconds)
        scope = caller.scope
        user_id = caller.user.id

        async def work(progress: Progress) -> Done:
            return await self._video_job(
                progress,
                route=route,
                scope=scope,
                user_id=user_id,
                prompt=prompt,
                size=size,
                seconds=seconds,
                frame=start,
            )

        return Plan(VIDEO_TOOL, arguments, _job_work(VIDEO_TOOL, work), None if start is None else start.data)

    def resume(self, job: Job, frame_data: bytes | None) -> Work | None:
        """The work that finishes a video job the gateway already runs (after a restart), or None.

        It follows the rules of a job that was never interrupted: when the recorded attempt fails, the
        fallback model is the next attempt.
        """
        if job.tool != VIDEO_TOOL or not job.gateway_video_id or not job.gateway_model or self._links is None:
            return None
        model = job.gateway_model
        attempt = job.gateway_attempt or 1
        route = Route(model, _other(self._settings.video_fallback_model, model) if attempt == 1 else None)
        arguments = job.arguments
        scope = Scope(job.user_id, job.chat_id)
        prompt = arguments.get("prompt")
        size = VIDEO_SIZES.get(arguments.get("aspect") or "")
        seconds = arguments.get("seconds")
        resumed = _Resumed(
            job.gateway_video_id,
            model,
            attempt,
            job.gateway_started_at or job.created_at,
            job.primary_error if attempt == 2 else None,
            job.primary_model if attempt == 2 else None,
        )

        async def work(progress: Progress) -> Done:
            frame: InputImage | None = None
            fallback = route.fallback
            if fallback and arguments.get("image"):
                frame = await self._resume_frame(frame_data)
                if frame is None:
                    fallback = None
            return await self._video_job(
                progress,
                route=Route(route.primary, fallback),
                scope=scope,
                user_id=job.user_id,
                prompt=prompt if isinstance(prompt, str) else "",
                size=size,
                seconds=seconds if isinstance(seconds, int) else None,
                frame=frame,
                resumed=resumed,
            )

        return _job_work(VIDEO_TOOL, work)

    @staticmethod
    async def _resume_frame(data: bytes | None) -> InputImage | None:
        if data is None:
            return None
        try:
            frame = await anyio.to_thread.run_sync(
                lambda: images.for_gateway(data, formats=images.VIDEO_FRAME_FORMATS)
            )
        except images.InvalidImageError:
            return None
        return InputImage(frame.data, frame.mime_type)

    async def _video_job(
        self,
        progress: Progress,
        *,
        route: Route,
        scope: Scope,
        user_id: str,
        prompt: str,
        size: str | None,
        seconds: int | None,
        frame: InputImage | None,
        resumed: _Resumed | None = None,
    ) -> Done:
        """Run a video job: the primary model, then the fallback once. `resumed` is a gateway job that is
        already running, which the first call finishes instead of starting a new one."""
        primary_error: GatewayError | None = None

        async def call(model: str, destination: Any) -> tuple[Video, str]:
            nonlocal resumed
            attempt = (resumed.attempt if resumed else 1) if model == route.primary else 2
            gateway = resumed if resumed and model == route.primary else None
            resumed = None
            if gateway is not None:
                video_id, cost = gateway.video_id, None
                limit = max(
                    self._settings.video_timeout - (time.time() - gateway.started_at), MIN_RESUME_SECONDS
                )
                logger.info("generate_video job=%s resumed model=%s", progress.job_id[:12], model)
            else:
                limit = self._settings.video_timeout
            with self._time_limit(limit):
                if gateway is None:
                    started = await self._gateway.start_video(
                        model=model, prompt=prompt, size=size, seconds=seconds, image=frame, user=user_id
                    )
                    video_id, cost = started.video_id, started.cost
                    await progress.gateway_started(
                        GatewayStart(
                            video_id,
                            model,
                            attempt,
                            time.time(),
                            None if primary_error is None else primary_error.reason,
                            None if primary_error is None else route.primary,
                        )
                    )
                video = await self._gateway.finish_video(
                    video_id,
                    poll_interval=self._settings.video_poll_interval,
                    destination=destination,
                    make_room=self._store.make_room,
                )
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
            (video, video_id), model, note = await self._run("generate_video", "Video", route, attempt)
            return await self._keep_video(
                scope, video, model, note or held_note, prompt, progress.job_id, video_id
            )

    @staticmethod
    @contextlib.contextmanager
    def _time_limit(seconds: float) -> Iterator[None]:
        """One model's whole video job must end within `seconds`."""
        try:
            with anyio.fail_after(seconds):
                yield
        except TimeoutError:
            raise GatewayError(f"no video after {seconds:g} seconds") from None

    async def _keep_video(
        self,
        scope: Scope,
        video: Video,
        model: str,
        note: str | None,
        prompt: str | None,
        job_id: str,
        video_id: str,
    ) -> Done:
        try:
            stored = await self._store.add(
                scope,
                video.path,
                kind="video",
                mime_type=video.mime_type,
                model=model,
                provenance=Provenance(
                    prompt=prompt, job_id=job_id, cost=video.cost, gateway_video_id=video_id
                ),
            )
        except StoreFullError:
            raise ToolError("The result video is too large to keep.") from None
        return Done(stored.handle, note)

    async def _keep_image(self, caller: Caller, result: ModelResult, *, prompt: str, job_id: str) -> Done:
        with self._store.temp_file() as temp:
            self._store.make_room(len(result.data))
            await anyio.to_thread.run_sync(temp.write_bytes, result.data)
            try:
                stored = await self._store.add(
                    caller.scope,
                    temp,
                    mime_type=result.info.mime_type,
                    width=result.info.width,
                    height=result.info.height,
                    model=result.model,
                    provenance=Provenance(prompt=prompt, job_id=job_id, cost=result.cost),
                )
            except StoreFullError:
                raise ToolError("The result image is too large to keep.") from None
        return Done(stored.handle, result.note)

    async def render(self, user_id: str, tool: str, done: Done) -> list[ContentBlock]:
        """The answer of the tool `tool` for its result `done`: what the call answers, and check_job too."""
        stored = self._store.get_unscoped(done.handle)
        if stored is None or stored.scope.user_id != user_id:
            what = "video" if done.handle.startswith("vid_") else "image"
            return [
                TextContent(
                    type="text",
                    text=f"The result {what} {done.handle} has expired since and is no longer available.",
                )
            ]
        verb = VERBS.get(tool, "Created")
        if stored.kind == "video":
            line = f"{verb} video {stored.handle} with {stored.model}"
            if done.note:
                line += f" ({done.note})"
            line += "."
            if self._links is not None:
                line += f" Video link for the user: {self._links.url(stored)}"
            line += self.gallery_field(user_id)
            return [TextContent(type="text", text=line)]
        try:
            data = await anyio.to_thread.run_sync(self._store.read, stored)
        except FileNotFoundError:
            return [
                TextContent(
                    type="text",
                    text=f"The result image {done.handle} has expired since and is no longer available.",
                )
            ]
        return await self._respond(stored, data, done.note, verb=verb)

    def _check_count(self, count: int) -> None:
        if count > self._settings.max_input_images:
            raise ToolError(f"Too many input images: at most {self._settings.max_input_images} per call.")

    def _arguments(self, caller: Caller, **values: Any) -> dict[str, Any]:
        last = self._store.last(caller.scope)
        return _arguments(None if last is None else last.handle, **values)

    async def _load_all(self, caller: Caller, refs: list[tuple[str, str]]) -> list[bytes]:
        """Load (reference, parameter name) pairs in order."""
        return [await self._load(caller, ref, what) for ref, what in refs]

    async def _load(self, caller: Caller, ref: str, what: str) -> bytes:
        ref = (ref or "").strip()
        if ref == "last":
            stored = self._store.last(caller.scope)
            if stored is None:
                raise ToolError(
                    "There is no earlier image from this server in this chat (or it has expired). "
                    "Use an image handle or the file URL of an image in the chat."
                )
            return await self._read(stored)
        if VIDEO_HANDLE.match(ref):
            raise ToolError(f"{what}: {ref} is a video. Only images can be used here.")
        if HANDLE.match(ref):
            stored = self._store.get(caller.scope, ref)
            if stored is None:
                raise ToolError(
                    f"Image {ref} is not available: it has expired or belongs to another chat. "
                    "Ask the user to attach the image again, or use its file URL."
                )
            return await self._read(stored)
        file_id = file_id_from_url(ref)
        if file_id is None:
            raise ToolError(
                f"{what}: {ref[:80]!r} is not an image reference. Use a handle (img_...), `last`, "
                "or an Open WebUI file URL (/api/v1/files/<id>/content)."
            )
        try:
            data = await self._openwebui.fetch_file(caller.token, file_id)
        except FileFetchError as exc:
            raise ToolError(f"{what}: {exc}") from None
        try:
            await anyio.to_thread.run_sync(images.inspect, data)
        except images.InvalidImageError as exc:
            raise ToolError(f"{what}: file {file_id} is {exc}") from None
        return data

    async def _read(self, stored: StoredMedia) -> bytes:
        try:
            return await anyio.to_thread.run_sync(self._store.read, stored)
        except FileNotFoundError:
            # Expired or evicted between finding it and reading it.
            raise ToolError(
                f"Image {stored.handle} is not available: it has expired. "
                "Ask the user to attach the image again, or use its file URL."
            ) from None

    async def _run_image(
        self, tool: str, route: Route, call: Callable[[str], Awaitable[Image]]
    ) -> ModelResult:
        (image, info), model, note = await self._run(
            tool, "Image", route, lambda model: self._attempt(model, call)
        )
        return ModelResult(image.data, info, model, note, image.cost)

    async def _run[T](
        self, tool: str, kind: str, route: Route, call: Callable[[str], Awaitable[T]]
    ) -> tuple[T, str, str | None]:
        """Call the primary model, and the fallback once after a failure: (result, model, note)."""
        started = time.monotonic()
        try:
            result = await call(route.primary)
        except GatewayError as first:
            if route.fallback is None:
                self._log(tool, route.primary, "failed", started, first)
                raise ToolError(f"{kind} request failed: {route.primary}: {first.reason}") from None
            try:
                result = await call(route.fallback)
            except GatewayError as second:
                self._log(tool, route.fallback, "failed", started, second, first_failure=first)
                raise ToolError(
                    f"{kind} request failed: {route.primary}: {first.reason}; "
                    f"fallback {route.fallback}: {second.reason}"
                ) from None
            self._log(tool, route.fallback, "ok", started, first_failure=first)
            return result, route.fallback, f"fallback after {route.primary} failed: {first.reason}"
        self._log(tool, route.primary, "ok", started)
        return result, route.primary, None

    async def _attempt(
        self, model: str, call: Callable[[str], Awaitable[Image]]
    ) -> tuple[Image, images.ImageInfo]:
        image = await call(model)
        try:
            info = await anyio.to_thread.run_sync(images.inspect, image.data)
        except images.InvalidImageError:
            raise GatewayError("the model returned data that is not a readable image") from None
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
        line += "."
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
            return [TextContent(type="text", text=line + self.gallery_field(stored.scope.user_id))]
        return [
            ImageContent(type="image", data=base64.b64encode(shown.data).decode(), mime_type=shown.mime_type),
            TextContent(type="text", text=line + self.gallery_field(stored.scope.user_id)),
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
        raise ToolError("prompt is required")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ToolError(f"prompt is too long (at most {MAX_PROMPT_CHARS} characters)")
    return prompt


def _reference(ref: str | None, last: str | None) -> str | None:
    """An image reference as a job records it: a handle as given, `last` as the handle it stood for, a file
    URL as its file id."""
    if ref is None:
        return None
    ref = ref.strip()
    if ref == "last":
        return last or ref
    file_id = file_id_from_url(ref)
    return f"file:{file_id}" if file_id else ref[:200]


def _arguments(last: str | None, **values: Any) -> dict[str, Any]:
    """A tool call's arguments as its job records them: no image bytes and no tokens."""
    arguments: dict[str, Any] = {}
    for name, value in values.items():
        if value is None or value == []:
            continue
        if name in ("image", "mask"):
            value = _reference(value, last)
        elif name == "reference_images":
            value = [_reference(ref, last) for ref in value]
        arguments[name] = value
    return arguments


def _gateway_inputs(datas: list[bytes]) -> list[InputImage]:
    converted = [images.for_gateway(data) for data in datas]
    return [InputImage(image.data, image.mime_type) for image in converted]
