"""Client for an OpenAI-compatible image API: /images/generations and /images/edits."""

from __future__ import annotations

import base64
import binascii
import logging
from dataclasses import dataclass

import httpx2

from . import images

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputImage:
    data: bytes
    mime_type: str


class GatewayError(Exception):
    """One model call failed. The message is short and safe to show to the chat."""

    def __init__(self, reason: str, *, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class Gateway:
    def __init__(self, client: httpx2.AsyncClient, *, max_image_bytes: int) -> None:
        self._client = client
        self._max_image_bytes = max_image_bytes

    async def generate(self, *, model: str, prompt: str, size: str | None, user: str) -> bytes:
        body: dict[str, object] = {"model": model, "prompt": prompt, "n": 1, "user": user}
        if size:
            body["size"] = size
        response = await self._post("images/generations", json=body)
        return await self._first_image(response)

    async def edit(
        self,
        *,
        model: str,
        prompt: str,
        images: list[InputImage],
        mask: bytes | None,
        size: str | None,
        user: str,
    ) -> bytes:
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
        return await self._first_image(response)

    async def _post(self, path: str, **kwargs: object) -> httpx2.Response:
        try:
            response = await self._client.post(path, **kwargs)  # type: ignore[arg-type]
        except httpx2.TimeoutException:
            raise GatewayError("the gateway timed out") from None
        except httpx2.HTTPError as exc:
            raise GatewayError(f"the gateway could not be reached ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise GatewayError(_error_text(response), status=response.status_code)
        return response

    async def _first_image(self, response: httpx2.Response) -> bytes:
        try:
            items = response.json().get("data") or []
            item = items[0] if items else {}
        except ValueError, AttributeError, TypeError:
            raise GatewayError("the gateway answered with something that is not JSON") from None
        b64 = item.get("b64_json") if isinstance(item, dict) else None
        url = item.get("url") if isinstance(item, dict) else None
        if isinstance(b64, str) and b64:
            data = _decode_b64(b64)
        elif isinstance(url, str) and url.startswith("data:") and "," in url:
            data = _decode_b64(url.split(",", 1)[1])
        elif isinstance(url, str) and url.startswith(("https://", "http://")):
            data = await self._download(url)
        else:
            raise GatewayError("the model returned no image")
        if len(data) > self._max_image_bytes:
            raise GatewayError("the model returned an image that is too large")
        return data

    async def _download(self, url: str) -> bytes:
        # A result URL can point anywhere: fetch it without the gateway's credentials.
        try:
            async with (
                httpx2.AsyncClient(timeout=self._client.timeout, follow_redirects=True) as plain,
                plain.stream("GET", url) as response,
            ):
                if response.status_code != 200:
                    raise GatewayError(
                        f"the result image could not be downloaded (HTTP {response.status_code})"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_image_bytes:
                        raise GatewayError("the model returned an image that is too large")
                    chunks.append(chunk)
        except httpx2.HTTPError:
            raise GatewayError("the result image could not be downloaded") from None
        return b"".join(chunks)


def _ext(mime_type: str) -> str:
    return images.EXTENSIONS.get(mime_type, "png")


def _decode_b64(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except binascii.Error, ValueError:
        raise GatewayError("the model returned an image that is not valid base64") from None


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
