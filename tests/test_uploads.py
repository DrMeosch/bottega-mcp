"""The studio's form reader: a multipart post read while it streams, refused at the first broken limit."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from starlette.requests import Request

from bottega_mcp.config import Settings
from bottega_mcp.uploads import MAX_TEXT_BYTES, FormLimits, UploadRefused, read_form

BOUNDARY = "studio-test-boundary"
TOKEN = "the-session-form-token"
CHUNK = 4096
pytestmark = pytest.mark.anyio
MINIMAL = {
    "BOTTEGA_MCP_GATEWAY_URL": "http://gateway:4000/v1/",
    "BOTTEGA_MCP_DEFAULT_MODEL": "some-model",
    "BOTTEGA_MCP_OPENWEBUI_URL": "http://open-webui:8080",
    "BOTTEGA_MCP_DATABASE_URL": "postgresql://media:secret@db:5432/media",
}
# Small limits from the configuration, so that the tests send little.
SETTINGS = Settings.from_env(
    {**MINIMAL, "BOTTEGA_MCP_MAX_IMAGE_MB": "1", "BOTTEGA_MCP_MAX_INPUT_IMAGES": "3"}
)
LIMITS = FormLimits(
    text=("prompt", "reference_images"),
    file_fields=("image_file", "reference_files", "mask_file"),
    file_bytes=SETTINGS.max_image_bytes,
    files=SETTINGS.max_input_images,
    single=("image_file", "mask_file"),
    uncounted=("mask_file",),
)


def text(name: str, value: str | bytes) -> bytes:
    data = value.encode() if isinstance(value, str) else value
    return f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + data + b"\r\n"


def upload(name: str, data: bytes, filename: str = "picture.png") -> bytes:
    return (
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + data
        + b"\r\n"
    )


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


@dataclass
class Sent:
    """A post sent in chunks; `read` counts the bytes the server took."""

    data: bytes
    length: bool = True
    content_type: str = f"multipart/form-data; boundary={BOUNDARY}"
    read: int = 0
    chunks: list[bytes] = field(default_factory=list)

    def request(self) -> Request:
        self.chunks = [self.data[i : i + CHUNK] for i in range(0, len(self.data), CHUNK)] or [b""]
        headers = [(b"content-type", self.content_type.encode())]
        if self.length:
            headers.append((b"content-length", str(len(self.data)).encode()))
        scope = {"type": "http", "method": "POST", "path": "/", "headers": headers, "query_string": b""}
        position = 0

        async def receive():
            nonlocal position
            chunk = self.chunks[position]
            position += 1
            self.read += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": position < len(self.chunks)}

        return Request(scope, receive)


async def read(sent: Sent, limits: FormLimits = LIMITS):
    return await read_form(sent.request(), limits, token_field="form", token_ok=lambda value: value == TOKEN)


async def refused(sent: Sent, limits: FormLimits = LIMITS) -> UploadRefused:
    with pytest.raises(UploadRefused) as caught:
        await read(sent, limits)
    return caught.value


def picture(size: int) -> bytes:
    return b"\x89PNG" + b"x" * (size - 4)


async def test_a_form_is_read_with_its_fields_and_files():
    image = picture(1000)
    references = [picture(10), picture(20)]
    sent = Sent(
        body(
            text("form", TOKEN),
            text("prompt", "  a red door é  "),
            text("reference_images", "img_0123456789"),
            text("reference_images", ""),
            upload("image_file", image),
            *(upload("reference_files", data) for data in references),
            upload("mask_file", b"", filename=""),
        )
    )
    form = await read(sent)
    assert form.text("prompt") == "a red door é"
    assert form.texts("reference_images") == ["img_0123456789"]
    assert form.files == {"image_file": [image], "reference_files": references}
    assert "form" not in form.fields
    assert form.text("missing") == ""


async def test_the_token_must_come_first_and_is_checked_before_any_file_is_read():
    big = picture(SETTINGS.max_image_bytes)
    late = Sent(body(upload("image_file", big), text("form", TOKEN)))
    assert (await refused(late)).status == 403
    assert late.read <= CHUNK
    wrong = Sent(body(text("form", "another-token"), upload("image_file", big)))
    assert (await refused(wrong)).status == 403
    assert wrong.read <= CHUNK
    missing = Sent(body(text("prompt", "x"), upload("image_file", big)))
    assert (await refused(missing)).status == 403
    assert missing.read <= CHUNK
    assert (await refused(Sent(body()))).status == 403


async def test_a_file_over_the_size_limit_is_refused_as_soon_as_it_is_too_large():
    limit = SETTINGS.max_image_bytes
    assert (await read(Sent(body(text("form", TOKEN), upload("image_file", picture(limit)))))).files
    # sent without a length, so only the reading itself can stop it
    sent = Sent(body(text("form", TOKEN), upload("image_file", picture(limit * 3))), length=False)
    error = await refused(sent)
    assert error.status == 413
    assert "BOTTEGA_MCP_MAX_IMAGE_MB" in error.message
    assert sent.read <= limit + 2 * CHUNK
    assert sent.read < len(sent.data)


async def test_one_image_more_than_the_limit_is_refused_when_it_starts():
    count = SETTINGS.max_input_images
    small = picture(100)
    allowed = body(
        text("form", TOKEN),
        upload("image_file", small),
        *(upload("reference_files", small) for _ in range(count - 1)),
        # a mask is not an input image
        upload("mask_file", small),
    )
    assert len((await read(Sent(allowed))).files["reference_files"]) == count - 1
    # count files after the token, then a large one that is never read
    over = Sent(
        body(
            text("form", TOKEN),
            *(upload("reference_files", small) for _ in range(count)),
            upload("reference_files", picture(SETTINGS.max_image_bytes)),
        ),
        length=False,
    )
    error = await refused(over)
    assert error.status == 413
    assert "BOTTEGA_MCP_MAX_INPUT_IMAGES" in error.message
    assert over.read < len(over.data)


@pytest.mark.parametrize("name", ["image_file", "mask_file"])
async def test_a_single_file_field_takes_one_file(name):
    small = picture(100)
    error = await refused(Sent(body(text("form", TOKEN), upload(name, small), upload(name, small))))
    assert error.status == 400


async def test_a_declared_length_over_the_total_is_refused_before_reading():
    total = LIMITS.total_bytes
    assert total >= (SETTINGS.max_input_images + 1) * SETTINGS.max_image_bytes + MAX_TEXT_BYTES
    sent = Sent(b"x" * (total + 1))
    error = await refused(sent)
    assert error.status == 413
    assert sent.read == 0


async def test_a_body_streamed_past_the_total_is_refused_while_it_streams():
    text_limited = FormLimits(text=("prompt",), file_fields=(), file_bytes=SETTINGS.max_image_bytes, files=0)
    endless = text("form", TOKEN) + text("prompt", "y" * (text_limited.total_bytes * 2))
    sent = Sent(body(endless), length=False)
    assert (await refused(sent, text_limited)).status == 413
    assert sent.read < len(sent.data)


async def test_text_over_its_limit_is_refused():
    sent = Sent(body(text("form", TOKEN), text("prompt", "y" * (MAX_TEXT_BYTES + 1))))
    assert (await refused(sent)).status == 413


@pytest.mark.parametrize(
    "part",
    [
        text("other", "x"),
        upload("other_file", b"data"),
        upload("prompt", b"a file where text belongs"),
        text("prompt", b"\xff\xfe not utf-8"),
    ],
)
async def test_what_is_not_a_field_of_the_form_is_refused(part):
    assert (await refused(Sent(body(text("form", TOKEN), part)))).status == 400


@pytest.mark.parametrize(
    "content_type",
    ["application/x-www-form-urlencoded", "multipart/form-data", "text/plain", ""],
)
async def test_a_post_that_is_not_a_multipart_form_is_refused(content_type):
    sent = Sent(body(text("form", TOKEN)), content_type=content_type)
    assert (await refused(sent)).status == 400
    assert sent.read == 0


async def test_a_form_cut_short_is_refused():
    whole = body(text("form", TOKEN), upload("image_file", picture(5000)))
    assert (await refused(Sent(whole[: len(whole) // 2]))).status == 400
    assert (await refused(Sent(b"not a multipart body at all"))).status == 400
