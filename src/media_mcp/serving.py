"""Serving result files over HTTP: the whole file, or one byte range, read from disk as it is sent."""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator
from typing import BinaryIO

import anyio
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

# One byte range, as browsers request to play and seek in a video: start-end, start- or -suffix.
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")
# Downloads are read from disk and sent in chunks of this size.
CHUNK_BYTES = 256 * 1024


def ranged(request: Request, file: BinaryIO, *, media_type: str, headers: dict[str, str]) -> Response:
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
        chunks(file, start, end + 1), status_code=status, media_type=media_type, headers=headers
    )


async def chunks(file: BinaryIO, start: int, stop: int) -> AsyncIterator[bytes]:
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
