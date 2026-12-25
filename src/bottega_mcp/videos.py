"""Recognising video files by their first bytes. No decoding: the server only stores and serves videos."""

from __future__ import annotations

EXTENSIONS = {"video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}

_WEBM_MAGIC = b"\x1a\x45\xdf\xa3"  # EBML header (WebM, Matroska)


def mime_type(data: bytes) -> str | None:
    """The type of an MP4, QuickTime or WebM file, or None for anything else."""
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"
    if data.startswith(_WEBM_MAGIC):
        return "video/webm"
    return None
