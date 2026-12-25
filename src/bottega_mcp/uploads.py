"""A form post with files (multipart/form-data), read while it streams and within limits.

The admin studio's forms send images. Their body is parsed as it arrives (python-multipart's streaming
parser), and refused as soon as it breaks a limit, never after it was read whole: a declared length over
the total limit before any byte is read, a file over `file_bytes` or one file more than `files` as soon as
it comes, and anything that is not a field of the form. The files are kept in memory (at most `files` plus
the uncounted ones, each at most `file_bytes`), never written to disk. The form's token must be the first
part, and is checked as soon as it is read, before any file.

A file input left empty (a part with an empty filename and no content) is no file. The filename and the
declared type of a file are never used: what a file holds is decided by its content, later.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect, Request

# What a form's text fields may hold in all, how many parts a form may have, and how many bytes a part's
# headers may take; the room the parts' boundaries and headers take is added to the total limit.
MAX_TEXT_BYTES = 256 * 1024
MAX_PARTS = 200
MAX_PART_HEADER_BYTES = 4096
PART_OVERHEAD_BYTES = 1024


class UploadRefused(Exception):
    """The post is refused: `status` is the HTTP status (400, 403, 413), `message` says why."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class FormLimits:
    """What one form takes.

    `text` and `file_fields` are the names of its text fields and file fields. The fields of `single` take
    one file each. Every file counts against `files`, except those of `uncounted`, which take one file each
    beyond them (a mask is not an input image). Each file holds at most `file_bytes`.
    """

    text: Collection[str]
    file_fields: Collection[str]
    file_bytes: int
    files: int
    single: Collection[str] = ()
    uncounted: Collection[str] = ()

    @property
    def total_bytes(self) -> int:
        """The most a body of this form may hold."""
        largest = (self.files + len(self.uncounted)) * self.file_bytes
        return largest + MAX_TEXT_BYTES + MAX_PARTS * PART_OVERHEAD_BYTES


@dataclass
class Form:
    """A form that was read: its text fields and its files, by name, in the order they came."""

    fields: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, list[bytes]] = field(default_factory=dict)

    def text(self, name: str) -> str:
        """The first value of a text field, stripped; empty when it was not sent."""
        values = self.fields.get(name)
        return values[0].strip() if values else ""

    def texts(self, name: str) -> list[str]:
        """Every non-empty value of a text field (a group of checkboxes)."""
        return [value.strip() for value in self.fields.get(name, []) if value.strip()]


@dataclass
class _Part:
    headers: dict[str, str] = field(default_factory=dict)
    header_bytes: int = 0
    name: str = ""
    is_file: bool = False
    data: bytearray = field(default_factory=bytearray)
    field_name: bytearray = field(default_factory=bytearray)
    value: bytearray = field(default_factory=bytearray)


def boundary_of(request: Request) -> bytes | None:
    """The multipart boundary of a form post, or None when it is not multipart/form-data."""
    kind, options = parse_options_header(request.headers.get("content-type", ""))
    if kind != b"multipart/form-data":
        return None
    boundary = options.get(b"boundary", b"")
    return boundary if 0 < len(boundary) <= 200 else None


async def read_form(
    request: Request, limits: FormLimits, *, token_field: str, token_ok: Callable[[str], bool]
) -> Form:
    """The form of a multipart post. UploadRefused when it breaks a limit, when it is not such a form, or
    when its first part is not `token_field` with a value that `token_ok` accepts (403)."""
    boundary = boundary_of(request)
    if boundary is None:
        raise UploadRefused(400, "This form must be sent as multipart/form-data.")
    total = limits.total_bytes
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > total:
        raise UploadRefused(413, _too_large(limits))
    reader = _Reader(limits, token_field, token_ok)
    parser = MultipartParser(
        boundary,
        reader.callbacks(),  # type: ignore[arg-type]  # a plain dict of the callbacks it names
        max_header_count=8,
        max_header_size=MAX_PART_HEADER_BYTES,
    )
    received = 0
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > total:
                raise UploadRefused(413, _too_large(limits))
            try:
                parser.write(chunk)
            except UploadRefused:
                raise
            except Exception:
                raise UploadRefused(400, "The form could not be read.") from None
    except ClientDisconnect:
        raise UploadRefused(400, "The form was not received whole.") from None
    try:
        parser.finalize()
    except Exception:
        raise UploadRefused(400, "The form could not be read.") from None
    if not reader.ended:
        raise UploadRefused(400, "The form was not received whole.")
    if not reader.token_checked:
        raise UploadRefused(403, "This form has expired.")
    return reader.form


def _too_large(limits: FormLimits) -> str:
    return (
        f"The upload is too large: at most {limits.files} images of at most {_megabytes(limits.file_bytes)} "
        "each (BOTTEGA_MCP_MAX_INPUT_IMAGES, BOTTEGA_MCP_MAX_IMAGE_MB)."
    )


def _megabytes(size: int) -> str:
    return f"{size / 1024 / 1024:g} MB"


class _Reader:
    """The callbacks of the parser: they collect the parts and refuse the form at the first broken limit."""

    def __init__(self, limits: FormLimits, token_field: str, token_ok: Callable[[str], bool]) -> None:
        self.limits = limits
        self.token_field = token_field
        self.token_ok = token_ok
        self.form = Form()
        self.part: _Part | None = None
        self.parts = 0
        self.files = 0
        self.text_bytes = 0
        self.token_checked = False
        self.ended = False

    def callbacks(self) -> dict[str, Callable[..., None]]:
        return {
            "on_part_begin": self.part_begin,
            "on_header_field": self.header_field,
            "on_header_value": self.header_value,
            "on_header_end": self.header_end,
            "on_headers_finished": self.headers_finished,
            "on_part_data": self.part_data,
            "on_part_end": self.part_end,
            "on_end": self.end,
        }

    def part_begin(self) -> None:
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise UploadRefused(400, "The form has too many fields.")
        self.part = _Part()

    def _current(self) -> _Part:
        if self.part is None:
            raise UploadRefused(400, "The form could not be read.")
        return self.part

    def _header_bytes(self, part: _Part, count: int) -> None:
        part.header_bytes += count
        if part.header_bytes > MAX_PART_HEADER_BYTES:
            raise UploadRefused(400, "The form could not be read.")

    def header_field(self, data: bytes, start: int, end: int) -> None:
        part = self._current()
        self._header_bytes(part, end - start)
        part.field_name += data[start:end]

    def header_value(self, data: bytes, start: int, end: int) -> None:
        part = self._current()
        self._header_bytes(part, end - start)
        part.value += data[start:end]

    def header_end(self) -> None:
        part = self._current()
        name = part.field_name.decode("latin-1").strip().lower()
        part.headers[name] = part.value.decode("latin-1").strip()
        part.field_name = bytearray()
        part.value = bytearray()

    def headers_finished(self) -> None:
        part = self._current()
        kind, options = parse_options_header(part.headers.get("content-disposition", ""))
        if kind != b"form-data" or b"name" not in options:
            raise UploadRefused(400, "The form could not be read.")
        part.name = options[b"name"].decode("utf-8", "replace")
        part.is_file = b"filename" in options
        if not self.token_checked and (part.name != self.token_field or part.is_file):
            # The token comes first, so that a post without it is refused before any file is read.
            raise UploadRefused(403, "This form has expired.")
        if part.is_file:
            if part.name not in self.limits.file_fields:
                raise UploadRefused(400, f"The form has no file field {part.name[:40]!r}.")
        elif part.name != self.token_field and part.name not in self.limits.text:
            raise UploadRefused(400, f"The form has no field {part.name[:40]!r}.")

    def part_data(self, data: bytes, start: int, end: int) -> None:
        part = self._current()
        if not part.data and part.is_file and end > start:
            # The first byte of a file: it counts from now.
            self._count_file(part)
        part.data += data[start:end]
        if part.is_file:
            if len(part.data) > self.limits.file_bytes:
                raise UploadRefused(
                    413,
                    f"A file is larger than {_megabytes(self.limits.file_bytes)} (BOTTEGA_MCP_MAX_IMAGE_MB).",
                )
        else:
            self.text_bytes += end - start
            if self.text_bytes > MAX_TEXT_BYTES:
                raise UploadRefused(413, "The text of the form is too long.")

    def _count_file(self, part: _Part) -> None:
        one = part.name in self.limits.single or part.name in self.limits.uncounted
        if one and self.form.files.get(part.name):
            raise UploadRefused(400, f"Send one file at most as {part.name}.")
        if part.name in self.limits.uncounted:
            return
        self.files += 1
        if self.files > self.limits.files:
            raise UploadRefused(
                413,
                f"Too many images: at most {self.limits.files} per request (BOTTEGA_MCP_MAX_INPUT_IMAGES).",
            )

    def part_end(self) -> None:
        part = self._current()
        self.part = None
        if part.is_file:
            if part.data:
                self.form.files.setdefault(part.name, []).append(bytes(part.data))
            return
        try:
            value = part.data.decode("utf-8")
        except UnicodeDecodeError:
            raise UploadRefused(400, "The form's text is not UTF-8.") from None
        if not self.token_checked:
            if not self.token_ok(value):
                raise UploadRefused(403, "This form has expired.")
            self.token_checked = True
            return
        self.form.fields.setdefault(part.name, []).append(value)

    def end(self) -> None:
        self.ended = True
