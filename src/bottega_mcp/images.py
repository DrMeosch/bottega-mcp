"""Image inspection and conversion (Pillow). All functions are synchronous and CPU-bound."""

from __future__ import annotations

import io
from collections.abc import Mapping
from dataclasses import dataclass

from PIL import ExifTags, Image, ImageOps, UnidentifiedImageError

# Formats sent to the gateway unchanged; anything else is converted to PNG first.
GATEWAY_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
# Formats every video model takes as a starting frame (Veo takes no WebP).
VIDEO_FRAME_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg"}
MIME_TYPES = {**GATEWAY_FORMATS, "GIF": "image/gif", "BMP": "image/bmp", "TIFF": "image/tiff"}
_MIN_PREVIEW_SIDE = 64
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}

# Refuse images whose pixel count could exhaust memory when decoded.
MAX_PIXELS = 64 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class InvalidImageError(ValueError):
    """The bytes are not an image this server can read."""


@dataclass(frozen=True)
class ImageInfo:
    format: str
    mime_type: str
    width: int
    height: int


@dataclass(frozen=True)
class EncodedImage:
    data: bytes
    mime_type: str
    width: int
    height: int


def inspect(data: bytes) -> ImageInfo:
    """Identify an image and check that it decodes completely."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise InvalidImageError("an image with too many pixels")
            fmt = image.format or ""
            width, height = image.size
            image.load()
    except InvalidImageError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        # Pillow also refuses damaged or oversized parts of a file with a plain ValueError.
        raise InvalidImageError("not a readable image") from exc
    mime_type = MIME_TYPES.get(fmt)
    if mime_type is None:
        raise InvalidImageError(f"an image in an unsupported format ({fmt or 'unknown'})")
    return ImageInfo(format=fmt, mime_type=mime_type, width=width, height=height)


def for_gateway(data: bytes, *, formats: Mapping[str, str] = GATEWAY_FORMATS) -> EncodedImage:
    """The image in a format the gateway accepts (by default PNG, JPEG or WebP); others become PNG.

    An image whose EXIF orientation says to turn it (a phone's photo) is turned upright first, as a browser
    shows it, so that the gateway sees what the user saw and a mask drawn over it lines up: a JPEG stays a
    JPEG (encoded again), any other becomes PNG.
    """
    info = inspect(data)
    with Image.open(io.BytesIO(data)) as image:
        turned = _turned(image)
        if turned is None:
            if info.format in formats:
                return EncodedImage(data, info.mime_type, info.width, info.height)
            converted = image.convert("RGBA" if _has_alpha(image) else "RGB")
            return EncodedImage(_encode(converted, "PNG"), "image/png", info.width, info.height)
    if info.format == "JPEG" and "JPEG" in formats and turned.mode in ("RGB", "L"):
        profile = turned.info.get("icc_profile")
        encoded = _encode(turned, "JPEG", quality=95, subsampling=0, icc_profile=profile)
        return EncodedImage(encoded, "image/jpeg", turned.width, turned.height)
    converted = turned.convert("RGBA" if _has_alpha(turned) else "RGB")
    return EncodedImage(_encode(converted, "PNG"), "image/png", turned.width, turned.height)


def preview(data: bytes, *, max_side: int, max_bytes: int) -> EncodedImage | None:
    """A smaller copy for the chat, or None when the image is already within both limits.

    The copy fits in max_side x max_side; it is JPEG (PNG when the image has transparency), and is
    shrunk further until it fits in max_bytes.
    """
    info = inspect(data)
    if max(info.width, info.height) <= max_side and len(data) <= max_bytes:
        return None
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        transparent = _is_transparent(image)
        source = image.convert("RGBA" if transparent else "RGB")
    side = max_side
    while True:
        small = source.copy()
        small.thumbnail((side, side), Image.Resampling.LANCZOS)
        if transparent:
            encoded, mime_type = _encode(small, "PNG", optimize=True), "image/png"
        else:
            encoded, mime_type = _encode(small, "JPEG", quality=80, optimize=True), "image/jpeg"
        if len(encoded) <= max_bytes or side <= _MIN_PREVIEW_SIDE:
            return EncodedImage(encoded, mime_type, small.width, small.height)
        side = max(_MIN_PREVIEW_SIDE, int(side * 0.75))


def mask_for(mask_data: bytes, *, width: int, height: int) -> bytes:
    """Turn a mask into the OpenAI form: an RGBA PNG of the image's size, transparent where to edit.

    A mask with transparent pixels is used as it is. A mask without transparency is read as
    black and white: white (light) pixels mark the region to change.
    """
    inspect(mask_data)
    with Image.open(io.BytesIO(mask_data)) as opened:
        opened.load()
        turned = _turned(opened)
        source = opened if turned is None else turned
        if _is_transparent(source):
            alpha = source.convert("RGBA").getchannel("A")
        else:
            light = source.convert("L").point(lambda value: 255 if value >= 128 else 0)
            alpha = ImageOps.invert(light)
    if alpha.size != (width, height):
        alpha = alpha.resize((width, height), Image.Resampling.NEAREST)
    mask = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    mask.putalpha(alpha)
    return _encode(mask, "PNG")


def _turned(image: Image.Image) -> Image.Image | None:
    """The image turned upright as its EXIF orientation says, or None when it says nothing to turn."""
    try:
        orientation = image.getexif().get(ExifTags.Base.Orientation, 1)
    except OSError, SyntaxError, ValueError:  # unreadable EXIF: shown as it is stored
        return None
    if orientation not in range(2, 9):
        return None
    image.load()
    return ImageOps.exif_transpose(image)


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)


def _is_transparent(image: Image.Image) -> bool:
    if not _has_alpha(image):
        return False
    lowest, _ = image.convert("RGBA").getchannel("A").getextrema()
    return isinstance(lowest, int | float) and lowest < 255


def _encode(image: Image.Image, fmt: str, **options: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()
