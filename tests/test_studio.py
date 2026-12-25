"""The admin's studio: every media tool as a form of the admin pages, run as an ordinary job."""

from __future__ import annotations

import html
import io
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2
import pytest
from PIL import Image

from bottega_mcp import pages, studio
from bottega_mcp.admin_auth import SESSION_COOKIE
from bottega_mcp.images import mask_for
from tests.stubs import ALICE_TOKEN, GROUND, MARK, Behaviour, mask_png, noisy_png, png, turned_photo
from tests.test_admin import (
    ACTOR,
    ADMIN,
    PUBLIC_URL,
    Browser,
    admin_settings,
    connect,
    execute,
    form_of,
    location,
    ok,
    query,
    stats_row,
)
from tests.test_video_features import CAPABILITIES

STUDIO = ADMIN + "studio/"
IMAGE_TOOLS = ("generate_image", "edit_image")
VIDEO_TOOLS = ("generate_video", "extend_video", "remix_video")
# The studio's form: the session's token is its first field.
STUDIO_FORM = re.compile(
    r'<form class="studio" method="post" action="([a-z_]+)" enctype="multipart/form-data"[^>]*>'
    r'<input type="hidden" name="form" value="([^"]+)">'
)
SCRIPT = re.compile(r'<script src="([^"]+)" defer></script>')
HANDLE = re.compile(r"\b(?:img|vid)_[0-9a-f]{10}\b")
REFRESH = re.compile(r'<meta http-equiv="refresh" content="(\d+)">')


@pytest.fixture
def started(stack):
    return stack.start(**admin_settings(**CAPABILITIES))


@pytest.fixture
def signed_in(started):
    browser = Browser(started)
    assert location(browser.sign_in()) == ADMIN
    yield browser
    browser.close()


@pytest.fixture
def alice(started):
    return connect(started, ALICE_TOKEN, chat_id="chat-1")


def token_of(page: httpx2.Response) -> str:
    match = STUDIO_FORM.search(page.text)
    assert match, page.text[:2000]
    return html.unescape(match.group(2))


def multipart(data: list[tuple[str, str]], files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    """A multipart body as a browser sends a form: its fields in order, then its files."""
    boundary = "----studio-test-boundary"
    body = b""
    for name, value in data:
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    for name, content in files:
        body += (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="picture.png"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
            + content
            + b"\r\n"
        )
    return body + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def post(
    browser: Browser,
    path: str,
    data: list[tuple[str, str]],
    files: list[tuple[str, bytes]] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    body, content_type = multipart(data, files or [])
    return browser.request(
        "POST", path, content=body, headers={"Content-Type": content_type, **(headers or {})}
    )


def send(
    browser: Browser,
    tool: str,
    fields: dict[str, Any] | None = None,
    files: list[tuple[str, bytes]] | None = None,
    *,
    token: str | None = None,
    site: str | None = "same-origin",
) -> httpx2.Response:
    """Send the studio form of `tool` as a browser does: the token first, then the fields, then the files."""
    if token is None:
        token = token_of(browser.get(STUDIO + tool))
    data: list[tuple[str, str]] = [("form", token)]
    for name, value in (fields or {}).items():
        for each in value if isinstance(value, list) else [value]:
            data.append((name, str(each)))
    return post(browser, STUDIO + tool, data, files, {} if site is None else {"Sec-Fetch-Site": site})


def job_of(response: httpx2.Response) -> str:
    target = location(response)
    assert target.startswith(STUDIO + "jobs/"), target
    return target.rsplit("/", 1)[1]


def finished(browser: Browser, job_id: str, timeout: float = 20.0) -> httpx2.Response:
    """The job's studio page once the job has finished (the page stops reloading itself)."""
    deadline = time.monotonic() + timeout
    while True:
        page = browser.get(STUDIO + f"jobs/{job_id}")
        assert page.status_code == 200, page.text[:500]
        if not REFRESH.search(page.text):
            return page
        assert time.monotonic() < deadline, f"job {job_id} did not finish"
        time.sleep(0.05)


def job_row(stack, job_id: str) -> dict[str, Any]:
    [row] = query(stack, "SELECT * FROM job WHERE id = %s", job_id)
    return row


def ended_row(stack, job_id: str, seconds: float = 20.0) -> dict[str, Any]:
    """The job's row once it says that the job ended: the server answers with the end before it is written."""
    deadline = time.monotonic() + seconds
    while (row := job_row(stack, job_id))["state"] == "running":
        assert time.monotonic() < deadline, f"the end of job {job_id} was not written"
        time.sleep(0.02)
    return row


def made(
    browser: Browser, stack, tool: str, fields: dict[str, Any], files=None
) -> tuple[dict[str, Any], str]:
    """Run `tool` from its form to the end: the job's row and the handle of its result."""
    job_id = job_of(send(browser, tool, fields, files))
    page = finished(browser, job_id)
    row = ended_row(stack, job_id)
    assert row["state"] == "succeeded", (row["state"], row["error"])
    assert row["result_handle"] in page.text
    return row, row["result_handle"]


def image_of(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def assert_studio_headers(response: httpx2.Response) -> None:
    assert response.headers["content-security-policy"] == studio.STUDIO_CSP
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


# --- what the studio is (no database) ------------------------------------------------------------------


def test_the_studio_policy_is_the_admin_policy_with_its_own_script_only():
    policy = studio.STUDIO_CSP
    assert "script-src 'self';" in policy
    for word in ("unsafe-inline", "unsafe-eval", "nonce-", "strict-dynamic", "http:", "https:", "data:", "*"):
        assert word not in policy
    assert "connect-src" not in policy  # default-src 'none' forbids every request of a script
    admin = pages.CONTENT_SECURITY_POLICY
    assert "script-src" not in admin
    # the same policy, plus the studio's style, images of a chosen file and the script
    assert (
        policy.replace(" blob:", "")
        .replace(f" 'sha256-{studio.STUDIO_STYLE_HASH}'", "")
        .replace(" script-src 'self';", "")
        == admin
    )
    assert re.fullmatch(r"studio-[0-9a-f]{16}\.js", studio.SCRIPT_NAME)


# --- access (database) ---------------------------------------------------------------------------------


def test_without_the_admin_account_there_is_no_studio(stack):
    stack.start(public_url=PUBLIC_URL, **CAPABILITIES)
    for method in ("GET", "POST"):
        for path in (
            "studio",
            "studio/",
            "studio/generate_image",
            "studio/jobs/x",
            f"static/{studio.SCRIPT_NAME}",
        ):
            response = httpx2.request(method, stack.url + ADMIN + path)
            assert response.status_code == 404, (method, path)
    response = httpx2.get(stack.url + STUDIO + f"static/{studio.SCRIPT_NAME}")
    assert response.status_code == 404


def test_every_studio_page_and_form_needs_the_admin_session(started, alice, signed_in):
    image = ok(alice.call("generate_image", prompt="alice's"))
    signed_out = Browser(started)
    for path in (
        "studio",
        "studio/",
        "studio/generate_image",
        "studio/edit_image?image=" + image.handle,
        "studio/jobs/job_" + "a" * 22,
        f"studio/static/{studio.SCRIPT_NAME}",
    ):
        response = signed_out.get(ADMIN + path)
        assert location(response) == ADMIN + "sign-in", path
        assert response.headers["cache-control"] == "no-store"
    token = token_of(signed_in.get(STUDIO + "generate_image"))
    for tool in (*IMAGE_TOOLS, *VIDEO_TOOLS):
        refused = send(signed_out, tool, {"prompt": "x"}, token=token)
        assert refused.status_code == 403, tool
    cancel = signed_out.post(STUDIO + "jobs/job_" + "a" * 22 + "/cancel", {"form": token})
    assert cancel.status_code == 403
    assert query(started, "SELECT count(*) AS n FROM job WHERE user_id = %s", ACTOR) == [{"n": 0}]
    signed_out.close()


def test_the_studio_is_in_the_admin_navigation_and_lists_every_tool(started, signed_in):
    listing = signed_in.get(ADMIN + "results/")
    assert '<a href="../studio/">Studio</a>' in listing.text
    assert location(signed_in.get(ADMIN + "studio")) == STUDIO
    page = signed_in.get(STUDIO)
    assert page.status_code == 200
    assert_studio_headers(page)
    for tool in (*IMAGE_TOOLS, *VIDEO_TOOLS):
        assert f'<a href="{tool}">' in page.text
        form = signed_in.get(STUDIO + tool)
        assert form.status_code == 200, tool
        assert_studio_headers(form)
        token_of(form)
    assert signed_in.get(STUDIO + "list_results").status_code == 404
    assert signed_in.get(STUDIO + "nothing/here").status_code == 404


def test_video_forms_are_offered_only_with_their_models(stack):
    stack.start(**admin_settings(video_model=None, video_fallback_model=None))
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    home = browser.get(STUDIO)
    for tool in IMAGE_TOOLS:
        assert f'<a href="{tool}">' in home.text
    for tool in VIDEO_TOOLS:
        assert tool not in home.text
        assert browser.get(STUDIO + tool).status_code == 404
        assert (
            send(
                browser, tool, {"prompt": "x"}, token=token_of(browser.get(STUDIO + "generate_image"))
            ).status_code
            == 404
        )
    browser.close()
    # with the video model, but no model that takes frames, references, extends or remixes
    stack.start(**admin_settings())
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    form = browser.get(STUDIO + "generate_video")
    assert 'name="image_file"' in form.text
    assert 'name="last_frame_file"' not in form.text
    assert 'name="reference_files"' not in form.text
    for tool in ("extend_video", "remix_video"):
        assert browser.get(STUDIO + tool).status_code == 404
    browser.close()


# --- every tool from its form ------------------------------------------------------------------------------


def test_generate_image_from_the_form_is_a_job_of_the_admin_with_the_forms_arguments(started, signed_in):
    response = send(
        signed_in, "generate_image", {"prompt": "a lighthouse at dawn", "aspect": "16:9", "quality": "high"}
    )
    job_id = job_of(response)
    page = finished(signed_in, job_id)
    assert_studio_headers(page)
    row = ended_row(started, job_id)
    assert (row["user_id"], row["caller"], row["tool"], row["state"]) == (
        ACTOR,
        "studio",
        "generate_image",
        "succeeded",
    )
    assert row["arguments"]["prompt"] == "a lighthouse at dawn"
    assert row["arguments"]["aspect"] == "16:9"
    assert row["arguments"]["quality"] == "high"
    [call] = started.gateway.calls("/images/generations")
    assert call["prompt"] == "a lighthouse at dawn"
    assert call["model"] == started.settings.quality_model
    [result] = query(started, "SELECT * FROM result WHERE handle = %s", row["result_handle"])
    assert (result["user_id"], result["caller"], result["tool"]) == (ACTOR, "studio", "generate_image")
    # the result with the admin's own actions, and the studio's next steps
    handle = row["result_handle"]
    assert f'src="../../results/{handle}/file"' in page.text
    assert f'href="../../results/{handle}/download"' in page.text
    assert f'action="../../results/{handle}/pin"' in page.text
    assert f'href="../../results/{handle}/delete"' in page.text
    assert f'href="../../studio/edit_image?image={handle}"' in page.text
    assert f'href="../../studio/generate_video?image={handle}"' in page.text
    assert signed_in.get(ADMIN + f"results/{handle}/file").content[:4] == b"\x89PNG"


def test_edit_image_with_a_picked_result_and_an_uploaded_mask(started, alice, signed_in):
    # the admin may pick any user's result
    source = ok(alice.call("generate_image", prompt="alice's picture", aspect="3:2"))
    form = signed_in.get(STUDIO + f"edit_image?image={source.handle}")
    assert f'value="{source.handle}" data-source="../results/{source.handle}/file" checked' in form.text
    width, height = image_of(signed_in.get(ADMIN + f"results/{source.handle}/file").content).size
    # a mask of another size, as a phone's canvas may send it: scaled to the image's size
    mask = mask_png(width // 2, height // 2)
    row, handle = made(
        signed_in,
        started,
        "edit_image",
        {"prompt": "make it night", "image": source.handle},
        [("mask_file", mask)],
    )
    assert row["arguments"]["image"] == source.handle
    assert row["arguments"]["mask"] == "upload:mask"
    [call] = started.gateway.calls("/images/edits")
    assert call["model"] == started.settings.mask_model
    assert call["mask"] == mask_for(mask, width=width, height=height)
    alpha = image_of(call["mask"]).getchannel("A")
    assert alpha.getpixel((0, 0)) == 0  # the left half is the region to change
    assert alpha.getpixel((width - 1, height - 1)) == 255
    assert handle.startswith("img_")


def test_edit_image_with_an_uploaded_image_and_the_editors_mask(started, signed_in):
    source = png(300, 200, (200, 30, 30))
    # what the editor sends: an opaque PNG of the image's size, black with the painted region white
    painted = Image.new("RGB", (300, 200), (0, 0, 0))
    painted.paste((255, 255, 255), (100, 50, 220, 150))
    buffer = io.BytesIO()
    painted.save(buffer, format="PNG")
    editor_mask = buffer.getvalue()
    row, _ = made(
        signed_in,
        started,
        "edit_image",
        {"prompt": "a blue box"},
        [("image_file", source), ("mask_file", editor_mask)],
    )
    assert row["arguments"]["image"] == "upload:image"
    assert row["arguments"]["mask"] == "upload:mask"
    [call] = started.gateway.calls("/images/edits")
    assert image_of(call["images"][0]).tobytes() == image_of(source).tobytes()
    assert call["mask"] == mask_for(editor_mask, width=300, height=200)
    alpha = image_of(call["mask"]).getchannel("A")
    assert alpha.getpixel((150, 100)) == 0
    assert alpha.getpixel((10, 10)) == 255
    # nothing of the upload is kept but the result
    assert query(started, "SELECT count(*) AS n FROM result") == [{"n": 1}]


def near(color: tuple[int, ...], expected: tuple[int, int, int]) -> bool:
    return all(abs(int(a) - b) <= 40 for a, b in zip(color, expected, strict=False))


def test_a_photo_stored_turned_is_sent_upright_and_its_mask_lines_up(started, signed_in):
    # A phone's photo: stored 80 x 40 with EXIF orientation 6, shown (and painted on) 40 x 80, with the
    # stored top-left quadrant (MARK) at the top right.
    photo = turned_photo(80, 40)
    # what the editor sends for it: a mask of the shown size, its top-right quadrant painted
    painted = Image.new("L", (40, 80), 0)
    painted.paste(255, (20, 0, 40, 40))
    buffer = io.BytesIO()
    painted.save(buffer, format="PNG")
    editor_mask = buffer.getvalue()
    made(
        signed_in,
        started,
        "edit_image",
        {"prompt": "the red corner"},
        [("image_file", photo), ("mask_file", editor_mask)],
    )
    [call] = started.gateway.calls("/images/edits")
    sent = image_of(call["images"][0]).convert("RGB")
    assert sent.size == (40, 80)
    assert near(sent.getpixel((30, 10)), MARK)
    assert near(sent.getpixel((10, 10)), GROUND)
    assert call["mask"] == mask_for(editor_mask, width=40, height=80)
    alpha = image_of(call["mask"]).getchannel("A")
    assert alpha.getpixel((30, 10)) == 0  # the region to change is the red corner, as painted
    assert alpha.getpixel((10, 10)) == 255
    assert alpha.getpixel((30, 60)) == 255


def test_an_uploaded_image_stands_before_a_picked_one(started, alice, signed_in):
    picked = ok(alice.call("generate_image", prompt="alice's"))
    uploaded = png(64, 48, (10, 200, 10))
    row, _ = made(
        signed_in, started, "edit_image", {"prompt": "x", "image": picked.handle}, [("image_file", uploaded)]
    )
    assert row["arguments"]["image"] == "upload:image"
    [call] = started.gateway.calls("/images/edits")
    assert image_of(call["images"][0]).size == (64, 48)


def test_generate_image_with_reference_picks_and_uploads(started, alice, signed_in):
    picked = ok(alice.call("generate_image", prompt="style"))
    uploads = [png(40, 40, (n * 40, 0, 0)) for n in range(1, 3)]
    row, _ = made(
        signed_in,
        started,
        "generate_image",
        {"prompt": "in this style", "reference_images": [picked.handle]},
        [("reference_files", data) for data in uploads],
    )
    assert row["arguments"]["reference_images"] == [picked.handle, "upload:reference-1", "upload:reference-2"]
    [call] = started.gateway.calls("/images/edits")
    assert len(call["images"]) == 3


def test_generate_video_with_an_uploaded_first_frame_and_a_picked_last_frame(started, alice, signed_in):
    last = ok(alice.call("generate_image", prompt="the end", aspect="16:9"))
    first = png(1280, 720, (0, 0, 200))
    seconds = started.settings.video_max_seconds
    row, handle = made(
        signed_in,
        started,
        "generate_video",
        {
            "prompt": "a slow pan",
            "image": "",
            "last_frame": last.handle,
            "aspect": "16:9",
            "seconds": seconds,
        },
        [("image_file", first)],
    )
    assert handle.startswith("vid_")
    assert (row["user_id"], row["caller"]) == (ACTOR, "studio")
    arguments = row["arguments"]
    assert (arguments["image"], arguments["last_frame"], arguments["seconds"]) == (
        "upload:image",
        last.handle,
        seconds,
    )
    [create] = started.gateway.video_calls("create")
    assert create["prompt"] == "a slow pan"
    assert create["seconds"] in (seconds, str(seconds))


def test_extend_and_remix_a_video_picked_in_the_form(started, signed_in):
    _, video = made(signed_in, started, "generate_video", {"prompt": "a wave"})
    for tool in ("extend_video", "remix_video"):
        form = signed_in.get(STUDIO + f"{tool}?video={video}")
        assert f'value="{video}" checked' in form.text
        row, handle = made(signed_in, started, tool, {"prompt": f"{tool} it", "video": video})
        assert row["arguments"]["video"] == video
        assert (row["user_id"], row["caller"], row["tool"]) == (ACTOR, "studio", tool)
        assert handle.startswith("vid_")
        assert handle != video
    assert [call["prompt"] for call in started.gateway.video_calls("edit")] == ["extend_video it"]
    assert [call["prompt"] for call in started.gateway.video_calls("remix")] == ["remix_video it"]


def test_studio_results_are_in_the_admin_list_the_gallery_and_the_statistics(started, signed_in):
    _, image = made(signed_in, started, "generate_image", {"prompt": "for the lists"})
    _, video = made(signed_in, started, "generate_video", {"prompt": "for the lists too"})
    listing = signed_in.get(ADMIN + f"results/?user={ACTOR}")
    assert image in listing.text
    assert video in listing.text
    home = signed_in.get(STUDIO)
    for job_id in (row["id"] for row in query(started, "SELECT id FROM job WHERE user_id = %s", ACTOR)):
        assert f'href="jobs/{job_id}"' in home.text
    gallery_link = re.search(r'href="(\.\./\.\./gallery/[A-Za-z0-9_.-]+/)"', home.text)
    assert gallery_link, home.text
    gallery_page = httpx2.get(urljoin(str(home.url), gallery_link.group(1)))
    assert gallery_page.status_code == 200
    assert image in gallery_page.text
    assert video in gallery_page.text
    by_user = signed_in.get(ADMIN + "stats?by=user")
    assert stats_row(by_user, ACTOR)[:3] == ["2", "0", "2"]
    by_tool = signed_in.get(ADMIN + "stats?by=tool")
    assert stats_row(by_tool, "generate_video")[:3] == ["1", "0", "1"]
    metrics = httpx2.get(started.url + "/metrics").text
    assert 'surface="studio"' in metrics


# --- uploads -------------------------------------------------------------------------------------------


def test_an_upload_over_the_size_limit_is_refused(stack):
    stack.start(**admin_settings(max_image_bytes=64 * 1024))
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    limit = stack.settings.max_image_bytes
    large = noisy_png(200, 200)
    assert len(large) > limit
    refused = send(browser, "edit_image", {"prompt": "x"}, [("image_file", large)])
    assert refused.status_code == 413
    assert_studio_headers(refused)
    assert "BOTTEGA_MCP_MAX_IMAGE_MB" in refused.text
    # the form is shown again, to send it right
    token_of(refused)
    assert query(stack, "SELECT count(*) AS n FROM job") == [{"n": 0}]
    browser.close()


def test_more_images_than_the_limit_are_refused(started, signed_in):
    count = started.settings.max_input_images
    small = png(8, 8)
    refused = send(signed_in, "generate_image", {"prompt": "x"}, [("reference_files", small)] * (count + 1))
    assert refused.status_code == 413
    assert "BOTTEGA_MCP_MAX_INPUT_IMAGES" in refused.text
    # the tool counts the image to edit with its references, as on every surface
    edit = send(
        signed_in,
        "edit_image",
        {"prompt": "x"},
        [("image_file", small)] + [("reference_files", small)] * count,
    )
    assert edit.status_code == 413
    assert query(started, "SELECT count(*) AS n FROM job") == [{"n": 0}]


@pytest.mark.parametrize(
    "data",
    [b"%PDF-1.7 not an image", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"\x89PNG\r\n\x1a\n broken"],
)
def test_a_file_that_is_not_an_image_is_refused_with_a_clear_message(started, signed_in, data):
    refused = send(signed_in, "edit_image", {"prompt": "<b>x</b>"}, [("image_file", data)])
    assert refused.status_code == 400
    assert_studio_headers(refused)
    assert "the uploaded file is" in refused.text
    assert "&lt;b&gt;x&lt;/b&gt;" in refused.text  # the prompt is kept, escaped
    mask = send(signed_in, "edit_image", {"prompt": "x"}, [("image_file", png(10, 10)), ("mask_file", data)])
    assert mask.status_code == 400
    assert query(started, "SELECT count(*) AS n FROM job") == [{"n": 0}]
    assert started.gateway.calls() == []


def test_an_invalid_form_is_shown_again_with_the_tools_message(started, signed_in):
    missing = send(signed_in, "edit_image", {"prompt": "no image"})
    assert missing.status_code == 400
    assert 'role="alert"' in missing.text
    wrong = send(signed_in, "generate_image", {"prompt": "x", "aspect": "7:5"})
    assert wrong.status_code == 400
    too_long = send(
        signed_in, "generate_video", {"prompt": "x", "seconds": started.settings.video_max_seconds + 1}
    )
    assert too_long.status_code == 400
    assert query(started, "SELECT count(*) AS n FROM job") == [{"n": 0}]


# --- the form's token and the same site ----------------------------------------------------------------


def test_a_studio_post_needs_the_sessions_token_first_and_the_same_site(started, signed_in):
    page = signed_in.get(STUDIO + "generate_image")
    token = token_of(page)
    big = [("reference_files", png(16, 16))]
    for site in ("cross-site", "same-site"):
        refused = send(signed_in, "generate_image", {"prompt": "x"}, big, token=token, site=site)
        assert refused.status_code == 403, site
    assert send(signed_in, "generate_image", {"prompt": "x"}, big, token="forged").status_code == 403
    assert send(signed_in, "generate_image", {"prompt": "x"}, big, token="").status_code == 403
    # the token after another field
    late = post(
        signed_in,
        STUDIO + "generate_image",
        [("prompt", "x"), ("form", token)],
        big,
        {"Sec-Fetch-Site": "same-origin"},
    )
    assert late.status_code == 403
    # a cross-site post with an Origin header and no fetch metadata, as older browsers send it
    origin = post(
        signed_in, STUDIO + "generate_image", [("form", token)], big, {"Origin": "https://evil.example.com"}
    )
    assert origin.status_code == 403
    # a form the admin pages send without files is not taken either
    plain = signed_in.post(STUDIO + "generate_image", {"form": token, "prompt": "x"})
    assert plain.status_code == 400
    assert query(started, "SELECT count(*) AS n FROM job") == [{"n": 0}]
    assert job_of(send(signed_in, "generate_image", {"prompt": "x"}, token=token))


@pytest.mark.anyio
async def test_a_cross_site_post_is_refused_before_its_body_is_read(started, signed_in):
    app = started.app
    chunks = [b"x" * 1024] * 64
    taken = 0

    async def receive():
        nonlocal taken
        taken += 1
        return {"type": "http.request", "body": chunks[0], "more_body": taken < len(chunks)}

    sent: list[dict[str, Any]] = []

    async def send_message(message):
        sent.append(message)

    cookie = f"{SESSION_COOKIE}={signed_in.cookies[SESSION_COOKIE]}"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": STUDIO + "generate_image",
        "raw_path": (STUDIO + "generate_image").encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", urlsplit(started.url).netloc.encode()),
            (b"content-type", b"multipart/form-data; boundary=x"),
            (b"sec-fetch-site", b"cross-site"),
            (b"cookie", cookie.encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    await app(scope, receive, send_message)
    assert sent[0]["status"] == 403
    assert taken == 0


# --- the job's page ------------------------------------------------------------------------------------


def test_a_running_jobs_page_reloads_itself_and_can_be_cancelled(started, signed_in):
    started.gateway.behaviours[started.settings.video_model] = Behaviour(seconds=60)
    job_id = job_of(send(signed_in, "generate_video", {"prompt": "slow <i>clip</i>"}))
    page = signed_in.get(STUDIO + f"jobs/{job_id}")
    assert_studio_headers(page)
    assert REFRESH.search(page.text).group(1) == str(studio.VIDEO_REFRESH_SECONDS)  # type: ignore[union-attr]
    assert "slow &lt;i&gt;clip&lt;/i&gt;" in page.text
    assert "<i>clip" not in page.text
    action, token = form_of(page, "/cancel")
    assert action == f"{job_id}/cancel"
    assert (
        signed_in.post(STUDIO + f"jobs/{job_id}/cancel", {"form": token}, site="cross-site").status_code
        == 403
    )
    assert location(signed_in.submit(page, "/cancel")) == STUDIO + f"jobs/{job_id}"
    assert job_row(started, job_id)["state"] == "cancelled"
    done = signed_in.get(STUDIO + f"jobs/{job_id}")
    assert not REFRESH.search(done.text)
    assert "cancelled" in done.text


def test_a_failed_jobs_page_shows_the_error(started, signed_in):
    for model in (started.settings.default_model, started.settings.fallback_model):
        started.gateway.behaviours[model] = Behaviour(mode="http")
    job_id = job_of(send(signed_in, "generate_image", {"prompt": "fails"}))
    page = finished(signed_in, job_id)
    row = ended_row(started, job_id)
    assert row["state"] == "failed"
    assert html.escape(row["error"]) in page.text
    assert 'href="../generate_image"' in page.text
    assert signed_in.get(STUDIO + "jobs/job_" + "b" * 22).status_code == 404
    assert signed_in.get(STUDIO + "jobs/not-a-job").status_code == 404


def test_the_admin_sends_a_refused_request_to_the_other_model_with_a_button(started, signed_in, alice):
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    started.gateway.behaviours[started.settings.default_model] = refusal
    job_id = job_of(send(signed_in, "generate_image", {"prompt": "a kite"}))
    page = finished(signed_in, job_id)
    # in words for the person at the page, not the instructions for a chat model
    assert "refused it for its content policy" in page.text
    assert "It was not sent to another model.</p>" in page.text
    assert "retry_with_fallback" not in page.text
    action, token = form_of(page, "/retry")
    assert action == f"{job_id}/retry"
    path = STUDIO + f"jobs/{job_id}/retry"
    assert signed_in.post(path, {"form": token}, site="cross-site").status_code == 403
    assert signed_in.post(path, {"form": "wrong"}).status_code == 403
    assert len(started.gateway.requests) == 1
    again = job_of(signed_in.submit(page, "/retry"))
    assert job_row(started, again)["user_id"] == job_row(started, job_id)["user_id"]
    finished(signed_in, again)
    assert ended_row(started, again)["state"] == "succeeded"
    assert [call["model"] for call in started.gateway.requests] == [
        started.settings.default_model,
        started.settings.fallback_model,
    ]
    # Not for a user's request: that is the user's to decide.
    refused = alice.call("generate_image", prompt="x")
    [theirs] = re.findall(r"job_[A-Za-z0-9_-]{22}", refused.text)
    assert "/retry" not in signed_in.get(STUDIO + f"jobs/{theirs}").text
    assert signed_in.post(STUDIO + f"jobs/{theirs}/retry", {"form": token}).status_code == 404


# --- headers and the script ----------------------------------------------------------------------------


def test_only_the_studio_pages_allow_a_script_and_every_other_admin_page_keeps_its_policy(started, signed_in):
    _, handle = made(signed_in, started, "generate_image", {"prompt": "x"})
    for path in ("", "results/", f"results/{handle}", f"results/{handle}/thumb", "jobs/", "stats", "nothing"):
        response = signed_in.get(ADMIN + path)
        assert response.headers["content-security-policy"] == pages.CONTENT_SECURITY_POLICY, path
        assert "<script" not in response.text
    for path in ("", "generate_image", "edit_image", "generate_video", "jobs/job_" + "c" * 22):
        assert_studio_headers(signed_in.get(STUDIO + path))
    signed_out = Browser(started)
    assert (
        signed_out.get(ADMIN + "sign-in").headers["content-security-policy"] == pages.CONTENT_SECURITY_POLICY
    )
    signed_out.close()


def test_the_script_is_served_from_the_server_by_its_hash(started, signed_in):
    form = signed_in.get(STUDIO + "edit_image")
    [src] = SCRIPT.findall(form.text)
    assert src == f"../studio/static/{studio.SCRIPT_NAME}"
    script = signed_in.get(urljoin(str(form.url), src))
    assert script.status_code == 200
    assert script.content == studio.SCRIPT_FILE.read_bytes()
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert script.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert script.headers["x-content-type-options"] == "nosniff"
    assert signed_in.get(STUDIO + "static/studio-0000000000000000.js").status_code == 404
    # the editor's controls, each with a name a screen reader says
    for control in (
        'data-tool="brush" aria-pressed="true">Brush',
        'data-tool="eraser" aria-pressed="false">Eraser',
        '<label>Size<input type="range"',
        "data-editor-undo disabled>Undo",
        "data-editor-clear disabled>Clear",
        'aria-label="Paint the region to change"',
        '<label data-mask-file>Or upload a mask image<input type="file" name="mask_file"',
    ):
        assert control in form.text, control


def test_without_a_mask_model_the_edit_form_offers_no_mask(stack):
    stack.start(**admin_settings(mask_model=None, mask_fallback_model=None))
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    form = browser.get(STUDIO + "edit_image")
    assert "data-mask" not in form.text
    assert 'name="mask_file"' not in form.text
    assert 'name="image_file"' in form.text
    browser.close()


def test_stored_text_is_escaped_on_the_studio_pages(started, alice, signed_in):
    image = ok(alice.call("generate_image", prompt='<img src=x onerror=alert(1)> "quoted"'))
    for page in (
        signed_in.get(STUDIO + "edit_image"),
        signed_in.get(STUDIO + f"edit_image?image={image.handle}"),
    ):
        assert "<img src=x" not in page.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in page.text
    assert "<b>x</b>" not in signed_in.get(STUDIO + 'edit_image?image="><b>x</b>').text


# --- picking from every kept result ----------------------------------------------------------------------

PAGE_KEPT = re.compile(r'<input type="hidden" name="([a-z_]+_page)" value="([^"]*)">')


def picks_of(page: httpx2.Response, name: str) -> list[str]:
    """The results the list `name` of a form offers, in its order."""
    return re.findall(
        rf'<input type="(?:radio|checkbox)" name="{name}" value="((?:img|vid)_[0-9a-f]{{10}})"', page.text
    )


def checked_of(page: httpx2.Response, name: str) -> list[str]:
    return re.findall(rf'name="{name}" value="((?:img|vid)_[0-9a-f]{{10}})"[^>]* checked', page.text)


def shown_by(page: httpx2.Response, name: str, direction: str) -> str | None:
    """The value of the list's Newer (after) or Older (before) button, when it has one."""
    match = re.search(
        rf'<button type="submit" name="show" value="({name}:{direction}:[^"]+)" '
        rf'formaction="[a-z_]+#{name}-picks" formnovalidate>',
        page.text,
    )
    return html.unescape(match.group(1)) if match else None


def show(
    browser: Browser, tool: str, page: httpx2.Response, shown: str, fields: dict[str, Any], files=None
) -> httpx2.Response:
    """Press a list's button as a browser does: the form's fields, with where each list stands."""
    kept = {name: html.unescape(value) for name, value in PAGE_KEPT.findall(page.text)}
    return send(browser, tool, {**fields, **kept, "show": shown}, files, token=token_of(page))


def test_every_kept_image_can_be_picked_page_by_page(started, alice, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 3)
    handles = [ok(alice.call("generate_image", prompt=f"picture {n}")).handle for n in range(7)]
    newest_first = handles[::-1]
    jobs = query(started, "SELECT count(*) AS n FROM job")
    page = signed_in.get(STUDIO + "edit_image")
    assert picks_of(page, "image") == newest_first[:3]
    assert shown_by(page, "image", "after") is None
    assert shown_by(page, "image", "before") == f"image:before:{newest_first[2]}"
    # the form's first button starts the request (Enter in a field), not a list's button
    assert re.search(
        STUDIO_FORM.pattern
        + r'<button class="default" type="submit" tabindex="-1" aria-hidden="true">Start</button>',
        page.text,
    )
    # page through the image list, with one of the first page chosen, the prompt and a reference kept
    fields = {"prompt": "keep <this>", "image": newest_first[0], "reference_images": newest_first[1]}
    seen: list[str] = []
    while True:
        seen += [handle for handle in picks_of(page, "image") if handle not in seen]
        older = shown_by(page, "image", "before")
        if older is None:
            break
        page = show(signed_in, "edit_image", page, older, fields)
        assert page.status_code == 200
        assert_studio_headers(page)
        assert "keep &lt;this&gt;</textarea>" in page.text
        assert picks_of(page, "image")[0] == newest_first[0]  # the chosen one stays, first
        assert checked_of(page, "image") == [newest_first[0]]
        assert checked_of(page, "reference_images") == [newest_first[1]]
        assert '<input type="hidden" name="image_page" value="before:' in page.text
        assert "reference_images_page" not in page.text  # the other list stays where it was
        assert shown_by(page, "image", "after") is not None
    assert seen == newest_first
    assert query(started, "SELECT count(*) AS n FROM job") == jobs  # only shown again, no job
    assert started.gateway.calls("/images/edits") == []
    # Newer leads back
    newer = shown_by(page, "image", "after")
    assert newer is not None
    back = show(signed_in, "edit_image", page, newer, fields)
    assert set(picks_of(back, "image")) >= set(newest_first[3:6])
    # and the oldest, picked on the last page, is what the request edits
    row, _ = made(
        signed_in,
        started,
        "edit_image",
        {"prompt": "the oldest", "image": handles[0], "image_page": f"before:{newest_first[5]}"},
    )
    assert row["arguments"] == {"prompt": "the oldest", "image": handles[0]}


def test_the_lists_of_a_form_page_on_their_own(started, alice, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 2)
    handles = [ok(alice.call("generate_image", prompt=f"frame {n}")).handle for n in range(5)][::-1]
    page = signed_in.get(STUDIO + "generate_video")
    for name in ("image", "last_frame", "reference_images"):
        assert picks_of(page, name) == handles[:2], name
    page = show(signed_in, "generate_video", page, f"reference_images:before:{handles[1]}", {"prompt": "x"})
    assert picks_of(page, "reference_images") == handles[2:4]
    assert picks_of(page, "image") == handles[:2]
    assert picks_of(page, "last_frame") == handles[:2]
    # the paged list is open, back where it was pressed (#reference_images-picks)
    assert (
        '<details open><summary>Reference images</summary><fieldset id="reference_images-picks">' in page.text
    )
    page = show(signed_in, "generate_video", page, f"last_frame:before:{handles[1]}", {"prompt": "x"})
    assert picks_of(page, "last_frame") == handles[2:4]
    assert picks_of(page, "reference_images") == handles[2:4]  # kept where it stood
    assert picks_of(page, "image") == handles[:2]


def test_the_lists_page_over_kept_results_only(started, alice, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 2)
    handles = [ok(alice.call("generate_image", prompt=f"p {n}")).handle for n in range(6)]
    newest_first = handles[::-1]
    gone, lapsed = newest_first[:2], newest_first[2:4]
    execute(
        started, "UPDATE result SET expired_at = now(), expired_reason = 'deleted' WHERE handle = %s", gone[0]
    )
    execute(
        started,
        "UPDATE result SET expired_at = now(), expired_reason = 'retention' WHERE handle = %s",
        gone[1],
    )
    execute(
        started, "UPDATE result SET expires_at = now() - interval '1 hour' WHERE handle = ANY(%s)", lapsed
    )
    page = signed_in.get(STUDIO + "edit_image")
    assert picks_of(page, "image") == newest_first[4:]
    assert shown_by(page, "image", "before") is None
    execute(started, "UPDATE result SET pinned_at = now() WHERE handle = %s", lapsed[1])
    page = signed_in.get(STUDIO + "edit_image")
    assert picks_of(page, "image") == [lapsed[1], newest_first[4]]


def test_a_video_list_pages_over_the_models_that_can_do_it(started, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 2)
    videos = [made(signed_in, started, "generate_video", {"prompt": f"wave {n}"})[1] for n in range(5)][::-1]
    capable = started.settings.video_remix_models
    unlisted = "model-without-remix"
    assert unlisted not in capable
    execute(started, "UPDATE result SET model = %s WHERE handle = ANY(%s)", unlisted, videos[:3])
    execute(started, "UPDATE result SET model = %s WHERE handle = ANY(%s)", capable[0], videos[3:])
    page = signed_in.get(STUDIO + "remix_video")
    assert picks_of(page, "video") == videos[3:]
    assert shown_by(page, "video", "before") is None


def test_the_video_list_pages_too(started, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 1)
    videos = [made(signed_in, started, "generate_video", {"prompt": f"wave {n}"})[1] for n in range(2)][::-1]
    page = signed_in.get(STUDIO + "extend_video")
    assert picks_of(page, "video") == videos[:1]
    page = show(signed_in, "extend_video", page, f"video:before:{videos[0]}", {"prompt": "x"})
    assert picks_of(page, "video") == videos[1:]
    assert checked_of(page, "video") == videos[1:]


def test_showing_other_results_keeps_no_file_and_needs_the_token(started, alice, signed_in, monkeypatch):
    monkeypatch.setattr(studio, "PICKS", 1)
    handles = [ok(alice.call("generate_image", prompt=f"p {n}")).handle for n in range(2)][::-1]
    page = signed_in.get(STUDIO + "edit_image")
    shown = show(
        signed_in,
        "edit_image",
        page,
        f"image:before:{handles[0]}",
        {"prompt": "x"},
        [("image_file", png(8, 8))],
    )
    assert shown.status_code == 200
    assert "Files are not kept while other results are shown" in shown.text
    assert picks_of(shown, "image") == handles[1:]
    assert started.gateway.calls("/images/edits") == []
    forged = send(signed_in, "edit_image", {"show": f"image:before:{handles[0]}"}, token="forged")
    assert forged.status_code == 403


@pytest.mark.parametrize(
    "position",
    ["image:before:img_0000000000", "image:sideways:img_0000000000", "image:before:../x", "other:before:x"],
)
def test_a_position_that_names_no_result_shows_the_newest(started, alice, signed_in, monkeypatch, position):
    monkeypatch.setattr(studio, "PICKS", 1)
    handles = [ok(alice.call("generate_image", prompt=f"p {n}")).handle for n in range(2)][::-1]
    page = send(signed_in, "edit_image", {"prompt": "x", "show": position})
    assert page.status_code == 200
    assert picks_of(page, "image") == handles[:1]
    assert "image_page" not in page.text


def test_the_retry_button_is_shown_only_when_the_request_can_be_sent_on(stack):
    started = stack.start(**admin_settings(**CAPABILITIES, mask_fallback_model=None))
    browser = Browser(started)
    browser.sign_in()
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    started.gateway.behaviours.update({"model-default": refusal, "model-mask": refusal})
    can = finished(browser, job_of(send(browser, "generate_image", {"prompt": "x"})))
    assert "Send to the other model" in can.text
    image = [("image_file", png(64, 64, (1, 2, 3)))]
    cannot = finished(browser, job_of(send(browser, "edit_image", {"prompt": "x"}, image)))
    assert "content policy" in cannot.text
    assert "Send to the other model" not in cannot.text
    browser.close()
