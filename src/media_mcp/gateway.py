"""Client for an OpenAI-compatible media API: /images/generations, /images/edits and /videos."""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx2

from . import images, videos
from .store import write_making_room

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputImage:
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class Image:
    """An image the model returned, and what the gateway says it cost (None when it does not say)."""

    data: bytes
    cost: Decimal | None = None


@dataclass(frozen=True)
class StartedVideo:
    """A video job the gateway accepted: its id, and what the gateway says it costs."""

    video_id: str
    cost: Decimal | None = None


@dataclass(frozen=True)
class Video:
    """A downloaded video: the file it was written to."""

    path: Path
    size: int
    mime_type: str
    cost: Decimal | None = None


# States of a video job, as in the OpenAI videos API (queued, in_progress, completed, failed) and
# LiteLLM (processing). Any state that is neither done nor failed counts as still running.
VIDEO_DONE = "completed"
VIDEO_FAILED = frozenset({"failed", "cancelled", "canceled", "expired"})
# A video job runs for minutes and is billed, so a status check or download that fails for a reason that may
# pass is tried again until the caller's time limit, instead of giving up on the job.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
# Bytes at the start of a video that are enough to recognise its type.
VIDEO_HEAD_BYTES = 12
# The codes (or types) of an error that says the model refused the request for its content policy, as the
# OpenAI API has them. LiteLLM sends the HTTP status as the code, and names its own exception at the very
# start of the message, mostly after that of its base class: that name counts too. No other words in a
# message do.
REFUSAL_CODES = frozenset({"content_policy_violation", "moderation_blocked", "content_filter"})
LITELLM_REFUSALS = (
    "litellm.BadRequestError: litellm.ContentPolicyViolationError:",
    "litellm.ContentPolicyViolationError:",
)
# The header in which LiteLLM reports what a call cost, in US dollars.
COST_HEADER = "x-litellm-response-cost"
MAX_VIDEO_ID_CHARS = 4096
# Veo's reference image type for a character or object to keep ("style" takes one image, on few models).
VEO_REFERENCE_TYPE = "asset"


class GatewayError(Exception):
    """One model call failed. The message is short and safe to show to the chat."""

    def __init__(
        self,
        reason: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        timed_out: bool = False,
        cost: Decimal | None = None,
        refused: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.retryable = retryable
        self.timed_out = timed_out
        # What the call cost although it failed: an answer that is not usable is billed like any other.
        self.cost = cost
        # The model refused the request for its content policy.
        self.refused = refused


@dataclass
class Trouble:
    """Why the last status check or download of a video failed, while it is tried again (None: it did not)."""

    reason: str | None = None


class Gateway:
    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        timeout_seconds: float,
        max_image_bytes: int,
        max_video_bytes: int,
    ) -> None:
        """`timeout_seconds` limits a whole call but the download of a video (the client's own timeout limits
        only each wait for data, so an answer that trickles in would never end)."""
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._max_image_bytes = max_image_bytes
        self._max_video_bytes = max_video_bytes

    async def check(self, wait_seconds: float) -> str | None:
        """Whether the gateway answers and takes the key: None when it does, else why not. Asks its model
        list, which costs nothing."""
        response = None
        try:
            with anyio.move_on_after(wait_seconds):
                response = await self._client.get("models", timeout=wait_seconds)
        except httpx2.HTTPError as exc:
            return _transport_error(exc).reason
        if response is None:
            return "the gateway timed out"
        if response.status_code in (401, 403):
            return f"the gateway refused the key (HTTP {response.status_code})"
        if response.status_code >= 500:
            return f"the gateway failed (HTTP {response.status_code})"
        return None

    async def generate(self, *, model: str, prompt: str, size: str | None, user: str) -> Image:
        body: dict[str, object] = {"model": model, "prompt": prompt, "n": 1, "user": user}
        if size:
            body["size"] = size
        response = await self._post("images/generations", json=body)
        return self._first_image(response)

    async def edit(
        self,
        *,
        model: str,
        prompt: str,
        images: list[InputImage],
        mask: bytes | None,
        size: str | None,
        user: str,
    ) -> Image:
        fields: dict[str, str] = {"model": model, "prompt": prompt, "n": "1", "user": user}
        if size:
            fields["size"] = size
        # One image goes as `image`, several as `image[]`, like the OpenAI SDK sends them.
        name = "image" if len(images) == 1 else "image[]"
        files: list[tuple[str, tuple[str, bytes, str]]] = [
            (name, (f"image-{index}.{_ext(image.mime_type)}", image.data, image.mime_type))
            for index, image in enumerate(images, start=1)
        ]
        if mask is not None:
            files.append(("mask", ("mask.png", mask, "image/png")))
        response = await self._post("images/edits", data=fields, files=files)
        return self._first_image(response)

    async def start_video(
        self,
        *,
        model: str,
        prompt: str,
        size: str | None,
        seconds: int | None,
        image: InputImage | None,
        last_frame: InputImage | None = None,
        references: Sequence[InputImage] = (),
        user: str,
    ) -> StartedVideo:
        """Start a video job (never tried again: each start may be billed) and return its id.

        A starting frame alone goes as the file `input_reference`, as the OpenAI SDK sends it. A last frame
        and reference images have no field in the OpenAI videos API: they go, with the starting frame, in
        Veo's form in `extra_body.instances`, which LiteLLM merges into the request to Vertex AI.
        """
        fields: dict[str, object] = {"model": model, "prompt": prompt, "user": user}
        if size:
            fields["size"] = size
        if seconds is not None:
            fields["seconds"] = str(seconds)
        if last_frame is not None or references:
            instance: dict[str, object] = {}
            if image is not None:
                instance["image"] = _veo_image(image)
            if last_frame is not None:
                instance["lastFrame"] = _veo_image(last_frame)
            if references:
                instance["referenceImages"] = [
                    {"image": _veo_image(reference), "referenceType": VEO_REFERENCE_TYPE}
                    for reference in references
                ]
            fields["extra_body"] = {"instances": instance}
            response = await self._post("videos", json=fields)
        elif image is None:
            response = await self._post("videos", json=fields)
        else:
            upload = (f"start.{_ext(image.mime_type)}", image.data, image.mime_type)
            response = await self._post(
                "videos",
                data={key: str(value) for key, value in fields.items()},
                files=[("input_reference", upload)],
            )
        return _started(response)

    async def extend_video(self, *, model: str, video_id: str, prompt: str, user: str) -> StartedVideo:
        """Start a job that continues the gateway's video `video_id` (never tried again) and return its id.

        LiteLLM extends a Veo video through the videos edits endpoint: it reads the video from the gateway's
        job and asks Veo for its continuation. The model is the one that made the video.
        """
        body = {"model": model, "prompt": prompt, "video": {"id": video_id}, "user": user}
        return _started(await self._post("videos/edits", json=body))

    async def remix_video(self, *, model: str, video_id: str, prompt: str, user: str) -> StartedVideo:
        """Start a job that remakes the gateway's video `video_id` from a prompt (never tried again) and
        return its id, through the OpenAI videos API's remix endpoint."""
        body = {"model": model, "prompt": prompt, "user": user}
        return _started(await self._post("videos/" + quote(video_id, safe="") + "/remix", json=body))

    async def finish_video(
        self,
        video_id: str,
        *,
        poll_interval: float,
        destination: Path,
        make_room: Callable[[int], int],
        on_cost: Callable[[Decimal], None],
        trouble: Trouble | None = None,
    ) -> Video:
        """Wait for the video job `video_id` to complete, and download the video.

        A failure that may pass is tried again without end, so the caller must set a time limit; `trouble`
        then tells it what went wrong last.

        Also after a restart: the job is only looked at, never started again. The video is streamed into
        the file `destination`, which the caller creates and deletes. When the disk is full,
        `make_room(bytes)` deletes old results (returning how many) and the write goes on from the byte
        where it stopped. `on_cost` gets each cost a status check reports, at once: the job may still fail.
        """
        # The id is opaque (LiteLLM's are base64), so it is escaped as one path segment.
        path = "videos/" + quote(video_id, safe="")
        cost: Decimal | None = None
        trouble = trouble or Trouble()

        async def check() -> tuple[httpx2.Response, dict[str, object]]:
            response = await self._request("GET", path)
            return response, _json_object(response)

        while True:
            response, job = await self._retrying(check, poll_interval, trouble)
            if (reported := _cost(response, job)) is not None:
                cost = reported
                on_cost(cost)
            status = job.get("status")
            if status == VIDEO_DONE:
                break
            if status in VIDEO_FAILED:
                raise GatewayError(_failure_text(job), refused=_is_refusal(job.get("error")))
            await anyio.sleep(poll_interval)
        video = await self._retrying(
            lambda: self._download(path + "/content", destination, make_room), poll_interval, trouble
        )
        return Video(video.path, video.size, video.mime_type, cost)

    async def _retrying[T](self, call: Callable[[], Awaitable[T]], pause: float, trouble: Trouble) -> T:
        """Run a status check or download, again after each failure that may pass (never a create)."""
        while True:
            try:
                result = await call()
            except GatewayError as exc:
                if not exc.retryable:
                    raise
                if trouble.reason != exc.reason:
                    logger.warning("video gateway call failed, trying again: %s", exc.reason)
                trouble.reason = exc.reason
            else:
                trouble.reason = None
                return result
            await anyio.sleep(pause)

    async def _download(self, path: str, destination: Path, make_room: Callable[[int], int]) -> Video:
        """Stream the video into `destination`, within the size limit."""
        head = b""
        size = 0
        try:
            async with (
                await anyio.open_file(destination, "wb", buffering=0) as file,
                self._client.stream("GET", path) as response,
            ):
                if not response.is_success:
                    await response.aread()
                    raise _status_error(response)
                declared = response.headers.get("content-length")
                if declared and declared.isdigit():
                    if int(declared) > self._max_video_bytes:
                        raise GatewayError("the model returned a video that is too large")
                    make_room(int(declared))
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_video_bytes:
                        raise GatewayError("the model returned a video that is too large")
                    if len(head) < VIDEO_HEAD_BYTES:
                        head += chunk[: VIDEO_HEAD_BYTES - len(head)]
                    await write_making_room(file, chunk, make_room)
        except httpx2.HTTPError as exc:
            raise _transport_error(exc) from None
        if not size:
            raise GatewayError("the model returned no video")
        mime_type = videos.mime_type(head)
        if mime_type is None:
            raise GatewayError("the model returned data that is not a video")
        return Video(destination, size, mime_type)

    async def _post(self, path: str, **kwargs: object) -> httpx2.Response:
        return await self._request("POST", path, **kwargs)

    async def _request(self, method: str, path: str, **kwargs: object) -> httpx2.Response:
        try:
            with anyio.fail_after(self._timeout_seconds):
                response = await self._client.request(method, path, **kwargs)  # type: ignore[arg-type]
        except TimeoutError:
            raise _timed_out() from None
        except httpx2.HTTPError as exc:
            raise _transport_error(exc) from None
        if not response.is_success:
            raise _status_error(response)
        return response

    def _first_image(self, response: httpx2.Response) -> Image:
        cost = _cost(response, None)
        try:
            body = response.json()
            items = body.get("data") or []
            item = items[0] if items else {}
        except ValueError, AttributeError, TypeError:
            raise GatewayError("the gateway answered with something that is not JSON", cost=cost) from None
        cost = _cost(response, body)
        b64 = item.get("b64_json") if isinstance(item, dict) else None
        url = item.get("url") if isinstance(item, dict) else None
        if isinstance(url, str) and url.startswith("data:") and "," in url and not b64:
            b64 = url.split(",", 1)[1]
        if not isinstance(b64, str) or not b64:
            raise GatewayError("the model returned no image", cost=cost)
        try:
            data = base64.b64decode(b64, validate=True)
        except binascii.Error, ValueError:
            raise GatewayError("the model returned an image that is not valid base64", cost=cost) from None
        if len(data) > self._max_image_bytes:
            raise GatewayError("the model returned an image that is too large", cost=cost)
        return Image(data, cost)


def _started(response: httpx2.Response) -> StartedVideo:
    """The id of a video job the gateway answered a start with, and its cost."""
    job = _json_object(response)
    cost = _cost(response, job)
    video_id = job.get("id")
    if (
        not isinstance(video_id, str)
        or not video_id.strip(".")
        or len(video_id) > MAX_VIDEO_ID_CHARS
        or not video_id.isprintable()
    ):
        raise GatewayError("the gateway answered without a video id", cost=cost)
    if job.get("status") in VIDEO_FAILED:
        raise GatewayError(_failure_text(job), refused=_is_refusal(job.get("error")), cost=cost)
    return StartedVideo(video_id, cost)


def _veo_image(image: InputImage) -> dict[str, str]:
    """An image as Veo takes it in a request instance."""
    return {"bytesBase64Encoded": base64.b64encode(image.data).decode("ascii"), "mimeType": image.mime_type}


def _json_object(response: httpx2.Response) -> dict[str, object]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        # Such as a proxy's error page, which may pass (a start is never tried again, whatever this says).
        raise GatewayError(
            "the gateway answered with something that is not JSON", retryable=True, cost=_cost(response, None)
        )
    return body


def _cost(response: httpx2.Response, body: object) -> Decimal | None:
    """What the call cost as the gateway reports it: LiteLLM's cost header, else a `cost` in the body."""
    candidates: list[object] = [response.headers.get(COST_HEADER)]
    if isinstance(body, dict):
        usage = body.get("usage")
        candidates += [body.get("cost"), usage.get("cost") if isinstance(usage, dict) else None]
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            continue
        try:
            cost = Decimal(str(value).strip())
        except InvalidOperation:
            continue
        if cost.is_finite() and 0 <= cost < 10**9:
            return cost
    return None


def _failure_text(job: dict[str, object]) -> str:
    error = job.get("error")
    detail = error.get("message") if isinstance(error, dict) else error
    detail = " ".join(str(detail or "").split())[:200]
    return "the video failed" + (f": {detail}" if detail else "")


def _timed_out() -> GatewayError:
    return GatewayError("the gateway timed out", retryable=True, timed_out=True)


def _transport_error(exc: httpx2.HTTPError) -> GatewayError:
    if isinstance(exc, httpx2.TimeoutException):
        return _timed_out()
    return GatewayError(f"the gateway could not be reached ({type(exc).__name__})", retryable=True)


def _status_error(response: httpx2.Response) -> GatewayError:
    try:
        body = response.json()
    except ValueError:
        body = None
    return GatewayError(
        _error_text(response),
        status=response.status_code,
        retryable=response.status_code in RETRYABLE_STATUSES,
        refused=_is_refusal(body.get("error") if isinstance(body, dict) else None),
        cost=_cost(response, body),
    )


def _is_refusal(error: object) -> bool:
    """Whether an error of the gateway says that the model refused the request for its content policy."""
    if not isinstance(error, dict):
        return False
    message = error.get("message")
    if isinstance(message, str) and message.startswith(LITELLM_REFUSALS):
        return True
    return any(
        isinstance(value, str) and value.lower() in REFUSAL_CODES
        for value in (error.get("code"), error.get("type"))
    )


def _ext(mime_type: str) -> str:
    return images.EXTENSIONS.get(mime_type, "png")


def _error_text(response: httpx2.Response) -> str:
    if response.status_code in (401, 403):
        # Never echo an authentication error: some gateways quote (part of) the key.
        return f"HTTP {response.status_code}: the gateway refused this server's credentials"
    detail = ""
    try:
        body = response.json()
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            detail = str(error.get("message") or "")
        elif isinstance(error, str):
            detail = error
        elif isinstance(body, dict) and isinstance(body.get("detail"), str):
            detail = body["detail"]
    except ValueError:
        pass
    detail = " ".join(detail.split())[:200]
    return f"HTTP {response.status_code}" + (f": {detail}" if detail else "")
