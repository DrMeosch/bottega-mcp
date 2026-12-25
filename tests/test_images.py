from __future__ import annotations

import io

import pytest
from PIL import Image, PngImagePlugin

from bottega_mcp import images
from tests.stubs import GROUND, MARK, mask_png, png, turned_photo


def encode(image: Image.Image, fmt: str) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def test_inspect():
    info = images.inspect(png(30, 20))
    assert (info.format, info.mime_type, info.width, info.height) == ("PNG", "image/png", 30, 20)


@pytest.mark.parametrize("data", [b"", b"hello", png(10, 10)[:40]])
def test_inspect_rejects_non_images(data):
    with pytest.raises(images.InvalidImageError):
        images.inspect(data)


def test_for_gateway_keeps_png_and_converts_other_formats():
    data = png(10, 10)
    assert images.for_gateway(data).data == data
    gif = encode(Image.new("P", (12, 8)), "GIF")
    converted = images.for_gateway(gif)
    assert converted.mime_type == "image/png"
    assert images.inspect(converted.data).format == "PNG"


def test_video_frames_are_png_or_jpeg():
    webp = encode(Image.new("RGB", (12, 8), (10, 20, 30)), "WEBP")
    assert images.for_gateway(webp).mime_type == "image/webp"
    frame = images.for_gateway(webp, formats=images.VIDEO_FRAME_FORMATS)
    assert (frame.mime_type, frame.width, frame.height) == ("image/png", 12, 8)
    jpeg = encode(Image.new("RGB", (12, 8)), "JPEG")
    assert images.for_gateway(jpeg, formats=images.VIDEO_FRAME_FORMATS).data == jpeg


def test_preview_keeps_real_transparency_as_png():
    image = Image.new("RGBA", (400, 100), (40, 120, 200, 255))
    image.putpixel((0, 0), (0, 0, 0, 0))
    small = images.preview(encode(image, "PNG"), max_side=100, max_bytes=1024 * 1024)
    assert small is not None
    assert (small.mime_type, small.width, small.height) == ("image/png", 100, 25)


def test_preview_of_an_opaque_rgba_image_is_a_jpeg():
    small = images.preview(png(400, 100, alpha=True), max_side=100, max_bytes=1024 * 1024)
    assert small is not None
    assert (small.mime_type, small.width, small.height) == ("image/jpeg", 100, 25)
    assert images.inspect(small.data).format == "JPEG"


def test_no_preview_within_limits():
    assert images.preview(png(100, 100), max_side=100, max_bytes=1024 * 1024) is None


def test_mask_from_black_and_white():
    mask = images.mask_for(mask_png(50, 20), width=100, height=40)
    with Image.open(io.BytesIO(mask)) as image:
        assert (image.mode, image.size) == ("RGBA", (100, 40))
        assert image.getchannel("A").getpixel((5, 5)) == 0
        assert image.getchannel("A").getpixel((95, 5)) == 255


def test_mask_with_transparency_is_kept():
    source = Image.new("RGBA", (10, 10), (255, 255, 255, 255))
    source.paste((0, 0, 0, 0), (0, 0, 3, 10))
    mask = images.mask_for(encode(source, "PNG"), width=10, height=10)
    with Image.open(io.BytesIO(mask)) as image:
        assert image.getchannel("A").getpixel((1, 5)) == 0
        assert image.getchannel("A").getpixel((8, 5)) == 255


def near(color: tuple[int, ...], expected: tuple[int, int, int]) -> bool:
    return all(abs(int(a) - b) <= 40 for a, b in zip(color, expected, strict=False))


@pytest.mark.parametrize("formats", [images.GATEWAY_FORMATS, images.VIDEO_FRAME_FORMATS])
def test_a_turned_photo_reaches_the_gateway_upright(formats):
    # Stored 80 x 40 with orientation 6: shown (and sent) 40 x 80, the stored top-left at the top right.
    sent = images.for_gateway(turned_photo(80, 40), formats=formats)
    assert (sent.mime_type, sent.width, sent.height) == ("image/jpeg", 40, 80)
    with Image.open(io.BytesIO(sent.data)) as image:
        assert image.size == (40, 80)
        assert image.getexif().get(0x0112, 1) == 1
        rgb = image.convert("RGB")
        assert near(rgb.getpixel((30, 10)), MARK)
        assert near(rgb.getpixel((10, 10)), GROUND)
        assert near(rgb.getpixel((30, 70)), GROUND)


@pytest.mark.parametrize(
    ("orientation", "size", "marked"),
    [(3, (80, 40), (70, 30)), (6, (40, 80), (30, 10)), (8, (40, 80), (10, 70))],
)
def test_every_turn_is_undone(orientation, size, marked):
    sent = images.for_gateway(turned_photo(80, 40, orientation=orientation, fmt="PNG"))
    assert (sent.mime_type, (sent.width, sent.height)) == ("image/png", size)
    with Image.open(io.BytesIO(sent.data)) as image:
        assert image.size == size
        assert near(image.convert("RGB").getpixel(marked), MARK)


def test_an_upright_photo_is_sent_as_it_is():
    data = turned_photo(80, 40, orientation=1)
    assert images.for_gateway(data).data == data


def test_a_turned_mask_lines_up_with_the_turned_image():
    # A mask photo stored turned like the image: its white region is where it is shown.
    stored = Image.new("L", (80, 40), 0)
    stored.paste(255, (0, 0, 40, 20))
    exif = Image.Exif()
    exif[0x0112] = 6
    buffer = io.BytesIO()
    stored.save(buffer, format="PNG", exif=exif.tobytes())
    mask = images.mask_for(buffer.getvalue(), width=40, height=80)
    with Image.open(io.BytesIO(mask)) as image:
        alpha = image.getchannel("A")
        assert alpha.getpixel((30, 10)) == 0
        assert alpha.getpixel((10, 10)) == 255


def test_a_file_pillow_refuses_with_a_value_error_is_not_a_readable_image():
    text = PngImagePlugin.PngInfo()
    text.add_text("comment", "a" * (PngImagePlugin.MAX_TEXT_CHUNK + 1), zip=True)
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "PNG", pnginfo=text)
    with pytest.raises(images.InvalidImageError, match="not a readable image"):
        images.inspect(buffer.getvalue())


def test_an_image_with_too_many_pixels_says_so(monkeypatch):
    monkeypatch.setattr(images, "MAX_PIXELS", 63)
    with pytest.raises(images.InvalidImageError, match="too many pixels"):
        images.inspect(png(8, 8))
