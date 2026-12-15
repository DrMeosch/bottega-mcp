"""A poster frame of a video, taken with ffmpeg from the stored file."""

from __future__ import annotations

import logging
from pathlib import Path

import anyio

logger = logging.getLogger(__name__)

POSTER_SIDE = 480
EXTRACT_SECONDS = 30
MAX_POSTER_BYTES = 512 * 1024
CONCURRENT = 2


class PosterError(Exception):
    """No frame could be taken: ffmpeg is missing, or the file is not a video it can read."""


_limiter: anyio.CapacityLimiter | None = None


async def extract(path: Path) -> bytes:
    """A small JPEG of the first frame of the video file `path`, longest side `POSTER_SIDE` pixels.

    ffmpeg reads the file itself (it needs to seek), so the video is never held in memory here.
    """
    global _limiter
    if _limiter is None:
        _limiter = anyio.CapacityLimiter(CONCURRENT)
    scale = f"scale={POSTER_SIDE}:{POSTER_SIDE}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", f"file:{path}",
        "-frames:v", "1", "-vf", scale, "-q:v", "6", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
    ]  # fmt: skip
    try:
        async with _limiter:
            with anyio.fail_after(EXTRACT_SECONDS):
                result = await anyio.run_process(command, stdin=None, check=False)
    except TimeoutError:
        raise PosterError("ffmpeg took too long") from None
    except OSError as exc:
        raise PosterError(f"ffmpeg cannot run: {exc}") from None
    if result.returncode != 0 or not result.stdout or len(result.stdout) > MAX_POSTER_BYTES:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise PosterError(detail[-1][:200] if detail else "no frame")
    return result.stdout
