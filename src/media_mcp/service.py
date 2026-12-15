"""The tools: resolve inputs, route to a model with one fallback, store and return the result."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Literal

import anyio
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent

from . import images
from .config import Settings
from .gateway import Gateway, GatewayError, InputImage, Video
from .openwebui import FileFetchError, OpenWebUI, User, file_id_from_url
from .store import MediaStore, Scope, StoreDirectoryError, StoredMedia, StoreFullError

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _disk_errors(tool: str) -> Iterator[None]:
    """Report a failure to write a result to the store as a tool error with a reason."""
    try:
        yield
    except (OSError, StoreDirectoryError) as exc:
        logger.error("tool=%s outcome=failed store_error=%s", tool, exc)
        raise ToolError("The server could not store the result (the disk may be full).") from None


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
class ModelResult:
    data: bytes
    info: images.ImageInfo
    model: str
    note: str | None


class LinkSigner:
    """Signed, expiring download links to stored results (only when a public URL is configured)."""

    def __init__(self, public_url: str, secret: bytes) -> None:
        self._public_url = public_url.rstrip("/")
        self._secret = secret

    def url(self, entry: StoredMedia) -> str:
        expires = int(entry.expires_at)
        return (
            f"{self._public_url}/images/{entry.handle}?exp={expires}&sig={self._sign(entry.handle, expires)}"
        )

    def verify(self, handle: str, expires: str, signature: str) -> bool:
        if not expires.isdigit() or int(expires) < time.time():
            return False
        return hmac.compare_digest(self._sign(handle, int(expires)), signature)

    def _sign(self, handle: str, expires: int) -> str:
        return hmac.new(self._secret, f"{handle}:{expires}".encode(), hashlib.sha256).hexdigest()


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

    async def generate(
        self,
        caller: Caller,
        *,
        prompt: str,
        aspect: str | None = None,
        quality: str | None = None,
        reference_images: list[str] | None = None,
    ) -> list[ContentBlock]:
        prompt = _check_prompt(prompt)
        size = ASPECT_SIZES.get(aspect) if aspect else None
        if aspect and size is None:
            raise ToolError(f"aspect must be one of {', '.join(ASPECT_SIZES)}")
        refs = reference_images or []
        self._check_count(len(refs))
        references = await self._load_all(caller, [(ref, "reference_images") for ref in refs])
        route = route_for(self._settings, quality=quality, masked=False)

        if references:
            inputs = await anyio.to_thread.run_sync(_gateway_inputs, references)

            def call(model: str) -> Awaitable[bytes]:
                return self._gateway.edit(
                    model=model, prompt=prompt, images=inputs, mask=None, size=size, user=caller.user.id
                )
        else:

            def call(model: str) -> Awaitable[bytes]:
                return self._gateway.generate(model=model, prompt=prompt, size=size, user=caller.user.id)

        result = await self._run_image("generate_image", route, call)
        return await self._respond(caller, result, verb="Created")

    async def edit(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str,
        reference_images: list[str] | None = None,
        mask: str | None = None,
    ) -> list[ContentBlock]:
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

        def call(model: str) -> Awaitable[bytes]:
            return self._gateway.edit(
                model=model, prompt=prompt, images=inputs, mask=mask_png, size=None, user=caller.user.id
            )

        result = await self._run_image("edit_image", route, call)
        return await self._respond(caller, result, verb="Edited")

    async def generate_video(
        self,
        caller: Caller,
        *,
        prompt: str,
        image: str | None = None,
        aspect: str | None = None,
        seconds: int | None = None,
    ) -> list[ContentBlock]:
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

        with _disk_errors("generate_video"), self._store.temp_file() as destination:

            async def call(model: str) -> Video:
                try:
                    return await self._gateway.generate_video(
                        model=model,
                        prompt=prompt,
                        size=size,
                        seconds=seconds,
                        image=start,
                        user=caller.user.id,
                        time_limit=self._settings.video_timeout,
                        poll_interval=self._settings.video_poll_interval,
                        destination=destination,
                        make_room=self._store.make_room,
                    )
                except GatewayError:
                    # Free the disk a failed download used while the fallback runs.
                    with contextlib.suppress(OSError):
                        os.truncate(destination, 0)
                    raise

            video, model, note = await self._run("generate_video", "Video", route, call)
            try:
                stored = self._store.add(
                    caller.scope, video.path, kind="video", mime_type=video.mime_type, model=model
                )
            except StoreFullError:
                raise ToolError("The result video is too large to keep.") from None
        line = f"Created video {stored.handle} with {stored.model}"
        if note:
            line += f" ({note})"
        line += "."
        line += f" Video link for the user: {self._links.url(stored)}"
        return [TextContent(type="text", text=line)]

    def _check_count(self, count: int) -> None:
        if count > self._settings.max_input_images:
            raise ToolError(f"Too many input images: at most {self._settings.max_input_images} per call.")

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
        self, tool: str, route: Route, call: Callable[[str], Awaitable[bytes]]
    ) -> ModelResult:
        (data, info), model, note = await self._run(
            tool, "Image", route, lambda model: self._attempt(model, call)
        )
        return ModelResult(data, info, model, note)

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
        self, model: str, call: Callable[[str], Awaitable[bytes]]
    ) -> tuple[bytes, images.ImageInfo]:
        data = await call(model)
        try:
            info = await anyio.to_thread.run_sync(images.inspect, data)
        except images.InvalidImageError:
            raise GatewayError("the model returned data that is not a readable image") from None
        return data, info

    async def _respond(self, caller: Caller, result: ModelResult, *, verb: str) -> list[ContentBlock]:
        with _disk_errors("respond"), self._store.temp_file() as temp:
            self._store.make_room(len(result.data))
            await anyio.to_thread.run_sync(temp.write_bytes, result.data)
            try:
                stored = self._store.add(
                    caller.scope,
                    temp,
                    mime_type=result.info.mime_type,
                    width=result.info.width,
                    height=result.info.height,
                    model=result.model,
                )
            except StoreFullError:
                raise ToolError("The result image is too large to keep.") from None
        small = await anyio.to_thread.run_sync(
            lambda: images.preview(
                result.data,
                max_side=self._settings.preview_max_side,
                max_bytes=self._settings.preview_max_bytes,
            )
        )
        line = f"{verb} image {stored.handle} with {stored.model}"
        if result.note:
            line += f" ({result.note})"
        line += "."
        if small is None:
            shown = images.EncodedImage(
                result.data, result.info.mime_type, result.info.width, result.info.height
            )
        else:
            shown = small
            line += (
                f" Showing a {small.width}x{small.height} preview of the"
                f" {result.info.width}x{result.info.height} image; edits use the full image."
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
        raise ToolError("prompt is required")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ToolError(f"prompt is too long (at most {MAX_PROMPT_CHARS} characters)")
    return prompt


def _gateway_inputs(datas: list[bytes]) -> list[InputImage]:
    converted = [images.for_gateway(data) for data in datas]
    return [InputImage(image.data, image.mime_type) for image in converted]
