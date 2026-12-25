"""The gallery: each user's results as web pages behind a personal signed link, with pins and deletes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any

import httpx2
import psycopg
import pytest
from PIL import Image

from bottega_mcp import db as database
from bottega_mcp import gallery, pages
from bottega_mcp.links import LinkSigner
from bottega_mcp.store import PinUsage, pin_refusal
from tests.mcp_client import McpClient, ToolResult
from tests.stubs import (
    ALICE_ID,
    ALICE_TOKEN,
    BOB_ID,
    BOB_TOKEN,
    Behaviour,
    apply_video_options,
    mp4,
    mp4_part,
)

PUBLIC_URL = "https://media.example.org"
GALLERY_LINK = re.compile(re.escape(PUBLIC_URL) + r"(/images/gallery/([A-Za-z0-9_-]+\.\d+\.[A-Za-z0-9_-]+)/)")
VIDEO_HANDLE = re.compile(r"\bvid_[0-9a-f]{10}\b")
FORM = re.compile(r'<form method="post" action="([^"]+)"><input type="hidden" name="form" value="([^"]+)">')
KEY = b"k" * 32
DAY = 86400


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def signer(clock: Clock, *, days: float = 30, key: bytes = KEY) -> LinkSigner:
    return LinkSigner(PUBLIC_URL, key, gallery_seconds=days * DAY, clock=clock)


def token_of(url: str) -> str:
    match = GALLERY_LINK.fullmatch(url) or GALLERY_LINK.search(url)
    assert match, url
    return match.group(2)


def expiry_of(token: str) -> int:
    return int(token.split(".")[1])


# --- links (no database) ---------------------------------------------------------------------------------


@pytest.mark.parametrize("user_id", ["user-alice", "6c3f0a1e-0d4b-4c51-9a3e-1f2e3d4c5b6a", "ünï.cödé/=+"])
def test_a_gallery_link_names_its_user_until_it_expires(user_id):
    clock = Clock()
    links = signer(clock)
    url, expires = links.gallery_url(user_id)
    assert url.startswith(PUBLIC_URL + "/images/gallery/")
    assert url.endswith("/")
    token = token_of(url)
    assert re.fullmatch(r"[A-Za-z0-9_.-]+", token), "the token must be URL-safe"
    assert expiry_of(token) == expires
    assert links.gallery_user(token) == user_id
    clock.now = expires
    assert links.gallery_user(token) == user_id
    clock.now = expires + 1
    assert links.gallery_user(token) is None


def tampered(token: str) -> list[str]:
    user, expires, mac = token.split(".")
    other_user = base64.urlsafe_b64encode(b"user-bob").rstrip(b"=").decode()
    flipped = ("A" if mac[0] != "A" else "B") + mac[1:]
    return [
        f"{other_user}.{expires}.{mac}",  # another user
        f"{user}.{int(expires) + 1}.{mac}",  # a later expiry
        f"{user}.{expires}.{flipped}",  # another signature
        f"{user}.{expires}.{mac[:-1]}",
        f"{user}.{expires}",
        f"{user}.{expires}.{mac}.x",
        f"{user}.-{expires}.{mac}",
        f"{user}.{expires}0000000000.{mac}",
        f"{user}!.{expires}.{mac}",
        "",
        "..",
    ]


def test_non_ascii_tokens_signatures_and_form_values_are_refused_not_crashed():
    clock = Clock()
    links = signer(clock)
    token = token_of(links.gallery_url("user-alice")[0])
    user, expires, mac = token.split(".")
    for bad in (
        f"{user}.{expires}.\u00e9{mac[1:]}",
        f"{user}.\u00b2{expires[1:]}.{mac}",
        f"{user}.\u0663.{mac}",
    ):
        assert links.gallery_user(bad) is None, bad
    assert links.check_form_token(token, "img_0000000000", "\u00e9") is False
    soon = int(clock.now) + 100
    assert links.verify("img_0000000000", f"\u00b2{soon}", "abc") is False
    assert links.verify("img_0000000000", str(soon), "\u00e9") is False


def test_a_changed_or_foreign_gallery_token_is_refused():
    clock = Clock()
    links = signer(clock)
    url, _ = links.gallery_url("user-alice")
    token = token_of(url)
    for bad in tampered(token):
        assert links.gallery_user(bad) is None, bad
    # a token signed with another key
    assert signer(clock, key=b"o" * 32).gallery_user(token) is None


def test_answers_reuse_the_link_while_more_than_half_its_lifetime_is_left():
    clock = Clock()
    days = 30
    links = signer(clock, days=days)
    lifetime = days * DAY
    seen: dict[str, int] = {}
    start = clock.now
    # Every hour over two lifetimes: the link changes only every half lifetime and always has more than
    # half of its lifetime left when it is given.
    while clock.now < start + 2 * lifetime:
        url, expires = links.gallery_url("user-alice")
        assert lifetime / 2 < expires - clock.now <= lifetime
        seen.setdefault(url, int(clock.now))
        clock.now += 3600
    starts = sorted(seen.values())
    assert len(seen) in (4, 5)
    assert all(later - earlier == lifetime // 2 for earlier, later in itertools.pairwise(starts[1:]))


def test_a_fresh_link_has_the_whole_lifetime_and_earlier_links_keep_working():
    clock = Clock()
    links = signer(clock, days=10)
    current, current_expiry = links.gallery_url("user-alice")
    fresh, fresh_expiry = links.gallery_url("user-alice", fresh=True)
    assert fresh != current
    assert fresh_expiry - clock.now == pytest.approx(10 * DAY, abs=1)
    later = signer(clock, days=10)
    clock.now += 4 * DAY
    assert later.gallery_user(token_of(current)) == "user-alice"
    assert later.gallery_user(token_of(fresh)) == "user-alice"
    clock.now = current_expiry + 1
    assert later.gallery_user(token_of(current)) is None
    assert later.gallery_user(token_of(fresh)) == "user-alice"


def test_the_link_lifetime_follows_the_setting():
    clock = Clock()
    _, short = signer(clock, days=2).gallery_url("user-alice", fresh=True)
    _, long = signer(clock, days=60).gallery_url("user-alice", fresh=True)
    assert short - clock.now == pytest.approx(2 * DAY, abs=1)
    assert long - clock.now == pytest.approx(60 * DAY, abs=1)


def test_form_tokens_are_bound_to_the_link_and_the_result():
    clock = Clock()
    links = signer(clock)
    token = token_of(links.gallery_url("user-alice")[0])
    other = token_of(links.gallery_url("user-alice", fresh=True)[0])
    value = links.form_token(token, "img_0123456789")
    assert links.check_form_token(token, "img_0123456789", value)
    assert not links.check_form_token(token, "img_9876543210", value)
    assert not links.check_form_token(other, "img_0123456789", value)
    assert not links.check_form_token(token, "img_0123456789", value[:-1] + "x")
    assert not signer(clock, key=b"o" * 32).check_form_token(token, "img_0123456789", value)


def test_a_gallery_signature_never_signs_a_download_link():
    clock = Clock()
    links = signer(clock)
    token = token_of(links.gallery_url("img_0123456789")[0])
    _, expires, mac = token.split(".")
    assert not links.verify("img_0123456789", expires, mac)


# --- the stack -------------------------------------------------------------------------------------------


@pytest.fixture
def started(stack):
    return stack.start(public_url=PUBLIC_URL)


def connect(stack, token: str, chat_id: str | None = None) -> McpClient:
    client = stack.client(token, chat_id=chat_id)
    client.initialize()
    return client


@pytest.fixture
def alice(started):
    return connect(started, ALICE_TOKEN, chat_id="chat-1")


@pytest.fixture
def bob(started):
    return connect(started, BOB_TOKEN)


def ok(result: ToolResult) -> ToolResult:
    assert not result.is_error, result.text
    return result


def gallery_path(client: McpClient) -> str:
    """The user's gallery, as the user gets it: asked for."""
    result = ok(client.call("gallery_link"))
    match = GALLERY_LINK.search(result.text)
    assert match, result.text
    return match.group(1)


def video_of(result: ToolResult) -> str:
    match = VIDEO_HANDLE.search(result.text)
    assert match, result.text
    return match.group(0)


def listed(client: McpClient, **arguments: Any) -> dict[str, Any]:
    return json.loads(ok(client.call("list_results", **arguments)).text)


def get(stack, path: str, **kwargs: Any) -> httpx2.Response:
    return httpx2.get(stack.url + path, **kwargs)


def post(stack, path: str, data: dict[str, str] | None = None, **kwargs: Any) -> httpx2.Response:
    return httpx2.post(stack.url + path, data=data, **kwargs)


def store_signer(stack) -> LinkSigner:
    """A signer with the server's key, to make links and form tokens the server accepts."""
    key = (stack.store_dir / "link-signing.key").read_bytes()
    return LinkSigner(PUBLIC_URL, key)


def row(stack, handle: str) -> dict[str, Any]:
    with psycopg.connect(stack.database_url) as connection:
        connection.row_factory = psycopg.rows.dict_row
        found = connection.execute("SELECT * FROM result WHERE handle = %s", (handle,)).fetchone()
    assert found is not None, handle
    return found


def form(page: httpx2.Response, action: str) -> str:
    """The form token of the form of `page` that posts to an address ending in `action`."""
    for target, value in FORM.findall(page.text):
        if html.unescape(target).endswith(action):
            return html.unescape(value)
    raise AssertionError(f"no form for {action} in the page")


def assert_page_headers(response: httpx2.Response) -> None:
    policy = response.headers["content-security-policy"]
    assert policy.startswith("default-src 'none';")
    assert "script-src" not in policy
    assert "unsafe-inline" not in policy
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"].startswith("private")
    assert response.headers["content-type"].startswith("text/html")
    # the page's own style is the only one the policy allows, by its hash
    [style] = re.findall(r"<style>(.*?)</style>", response.text, re.S)
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert f"style-src 'sha256-{digest}'" in policy
    assert "<script" not in response.text
    assert "http://" not in response.text
    assert "https://" not in response.text


# --- the link in the answers ---------------------------------------------------------------------------


def test_only_the_gallery_link_tool_gives_the_link(started, alice, bob):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    started_job = ok(alice.call("generate_image", prompt="a lighthouse", background=True))
    [job_id] = re.findall(r"job_id (job_[A-Za-z0-9_-]{22})", started_job.text)
    for answer in (
        image,
        ok(alice.call("edit_image", prompt="night", image="last")),
        ok(alice.call("generate_video", prompt="waves")),
        started_job,
        ok(alice.call("check_job", job_id=job_id)),
        ok(alice.call("pin_result", handle=image.handle)),
        ok(alice.call("unpin_result", handle=image.handle)),
        ok(alice.call("list_results")),
        ok(alice.call("list_jobs")),
    ):
        assert "gallery" not in answer.text.lower()
    # each user has their own
    signer = store_signer(started)
    assert signer.gallery_user(token_of(PUBLIC_URL + gallery_path(alice))) == ALICE_ID
    assert signer.gallery_user(token_of(PUBLIC_URL + gallery_path(bob))) == BOB_ID


def test_gallery_link_gives_a_fresh_link_and_the_earlier_ones_keep_working(started, alice):
    answer = ok(alice.call("gallery_link"))
    assert "personal" in answer.text
    first = gallery_path(alice)
    assert expiry_of(token_of(PUBLIC_URL + first)) - time.time() == pytest.approx(
        started.settings.gallery_link_days * DAY, abs=60
    )
    time.sleep(1.1)
    second = gallery_path(alice)
    assert second != first
    for path in (first, second):
        assert get(started, path).status_code == 200


def test_without_a_public_url_there_is_no_gallery(stack):
    stack.start()
    alice = connect(stack, ALICE_TOKEN)
    assert "gallery_link" not in {tool["name"] for tool in alice.list_tools()}
    token = LinkSigner(PUBLIC_URL, KEY).gallery_token(ALICE_ID, int(time.time()) + DAY)
    # not served: like every other unknown address, it needs the MCP bearer token
    assert get(stack, f"/images/gallery/{token}/").status_code == 401


# --- the pages -------------------------------------------------------------------------------------------


def test_the_gallery_lists_the_users_results_newest_first(started, alice, bob):
    first = ok(alice.call("generate_image", prompt="a lighthouse " * 20))
    video = video_of(ok(alice.call("generate_video", prompt="waves on rocks")))
    other_chat = ok(connect(started, ALICE_TOKEN, chat_id="chat-2").call("generate_image", prompt="a fox"))
    secret = ok(bob.call("generate_image", prompt="bob's secret"))
    page = get(started, gallery_path(alice))
    assert page.status_code == 200
    assert_page_headers(page)
    handles = re.findall(r'<a href="((?:img|vid)_[0-9a-f]{10})">', page.text)
    assert handles == [other_chat.handle, video, first.handle]
    assert secret.handle not in page.text
    assert "bob&#x27;s secret" not in page.text
    # the start of the prompt, the model, when it was made and when it expires
    assert "a fox" in page.text
    assert ("a lighthouse " * 20)[:40].strip() in page.text
    assert ("a lighthouse " * 20).strip() not in page.text
    assert "model-default" in page.text
    assert "video-default" in page.text
    assert page.text.count("Created ") == 3
    assert page.text.count('<p class="small">Expires <time') == 3
    # every entry has a thumbnail or poster; a video also shows a play marker
    assert f'src="{first.handle}/thumb"' in page.text
    assert f'src="{video}/thumb"' in page.text
    assert page.text.count('class="play"') == 1
    # the filter
    images = get(started, gallery_path(alice) + "?kind=image")
    assert re.findall(r'<a href="((?:img|vid)_[0-9a-f]{10})">', images.text) == [
        other_chat.handle,
        first.handle,
    ]
    videos = get(started, gallery_path(alice) + "?kind=video")
    assert re.findall(r'<a href="((?:img|vid)_[0-9a-f]{10})">', videos.text) == [video]
    assert 'href="./?kind=video" aria-current=page' in videos.text
    # without its slash, the address is redirected to the gallery
    path = gallery_path(alice).rstrip("/")
    bare = get(started, path)
    assert bare.status_code == 303
    assert bare.headers["location"] == path.rsplit("/", 1)[1] + "/"


def test_the_gallery_pages_its_results(started, alice, monkeypatch):
    monkeypatch.setattr(pages, "PAGE_SIZE", 2)
    made = [ok(alice.call("generate_image", prompt=f"picture {number}")).handle for number in range(5)]
    newest_first = made[::-1]
    ok(alice.call("pin_result", handle=made[0]))
    path = gallery_path(alice)

    def page(query: str = "") -> tuple[list[str], dict[str, str]]:
        response = get(started, path + query)
        assert response.status_code == 200
        shown = re.findall(r'<a href="(img_[0-9a-f]{10})">', response.text)
        pager = dict(
            (label, html.unescape(href))
            for href, label in re.findall(
                r'<a class="button" href="([^"]+)">(Newer|Older)</a>', response.text
            )
        )
        return shown, pager

    shown, pager = page()
    assert shown == newest_first[:2]
    assert set(pager) == {"Older"}
    shown, pager = page(pager["Older"].removeprefix("./"))
    assert shown == newest_first[2:4]
    assert set(pager) == {"Newer", "Older"}
    middle_newer = pager["Newer"]
    shown, pager = page(pager["Older"].removeprefix("./"))
    assert shown == newest_first[4:]
    assert set(pager) == {"Newer"}
    shown, pager = page(pager["Newer"].removeprefix("./"))
    assert shown == newest_first[2:4]
    shown, pager = page(middle_newer.removeprefix("./"))
    assert shown == newest_first[:2]
    assert set(pager) == {"Older"}
    # the filter is kept across pages
    shown, pager = page("?kind=image")
    assert pager["Older"].startswith("./?kind=image&before=")


def test_the_result_page_shows_the_image_and_its_details(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.04", size=(640, 480))
    prompt = "a lighthouse on a cliff at dusk, <b>bold</b> & " + "very detailed " * 12 + "end"
    image = ok(alice.call("generate_image", prompt=prompt))
    path = gallery_path(alice)
    page = get(started, path + image.handle)
    assert page.status_code == 200
    assert_page_headers(page)
    assert html.escape(prompt) in page.text  # the whole prompt, escaped
    assert "<b>bold</b>" not in page.text
    assert "model-default" in page.text
    assert "640 x 480 px" in page.text
    assert "<dt>Cost</dt><dd>0.04</dd>" in page.text
    assert "<dt>Created</dt>" in page.text
    assert "<dt>Expires</dt>" in page.text
    assert f'<img src="{image.handle}/file"' in page.text
    assert f'href="{image.handle}/download"' in page.text
    assert f'href="{image.handle}/delete"' in page.text
    assert form(page, f"{image.handle}/pin")
    assert 'href="./"' in page.text
    # the image itself, inline and as a download
    shown = get(started, path + image.handle + "/file")
    assert shown.status_code == 200
    assert shown.headers["content-type"] == "image/png"
    assert shown.headers["content-disposition"] == f'inline; filename="{image.handle}.png"'
    assert shown.headers["x-content-type-options"] == "nosniff"
    assert shown.headers["referrer-policy"] == "no-referrer"
    assert shown.headers["cache-control"].startswith("private")
    download = get(started, path + image.handle + "/download")
    assert download.headers["content-disposition"] == f'attachment; filename="{image.handle}.png"'
    assert download.content == shown.content
    assert Image.open(io.BytesIO(shown.content)).size == (640, 480)


def test_a_thumbnail_is_a_small_copy_of_the_image(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(size=(1200, 900), noise=True)
    image = ok(alice.call("generate_image", prompt="noise"))
    path = gallery_path(alice)
    full = get(started, path + image.handle + "/file").content
    for _ in range(2):  # made once, then kept
        thumb = get(started, path + image.handle + "/thumb")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] in ("image/jpeg", "image/png")
        assert thumb.headers["cache-control"].startswith("private")
        assert len(thumb.content) < len(full)
        assert max(Image.open(io.BytesIO(thumb.content)).size) <= gallery.THUMB_SIDE


def test_the_video_page_plays_the_video_with_byte_ranges(started, alice):
    video = video_of(ok(alice.call("generate_video", prompt="waves")))
    path = gallery_path(alice)
    page = get(started, path + video)
    assert page.status_code == 200
    assert f'<video src="{video}/file" controls' in page.text
    data = mp4(4096, "video-default")
    whole = get(started, path + video + "/file")
    assert whole.status_code == 200
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-type"] == "video/mp4"
    assert whole.content == data
    part = get(started, path + video + "/file", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.headers["content-range"] == "bytes 100-199/4096"
    assert part.content == data[100:200]
    # a download that resumes where it stopped
    rest = get(started, path + video + "/download", headers={"Range": "bytes=4000-"})
    assert rest.status_code == 206
    assert rest.headers["content-range"] == "bytes 4000-4095/4096"
    assert rest.headers["content-disposition"] == f'attachment; filename="{video}.mp4"'
    assert rest.content == data[4000:]
    assert get(started, path + video + "/file", headers={"Range": "bytes=5000-"}).status_code == 416


# --- refusals --------------------------------------------------------------------------------------------


def test_a_bad_or_expired_link_shows_a_plain_403(started, alice):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    path = gallery_path(alice)
    token = token_of(PUBLIC_URL + path)
    expired = store_signer(started).gallery_token(ALICE_ID, int(time.time()) - 5)
    for bad in [*tampered(token)[:4], expired]:
        for suffix in ("", image.handle, image.handle + "/file", image.handle + "/download"):
            response = get(started, f"/images/gallery/{bad}/{suffix}")
            assert response.status_code == 403, (bad, suffix)
            assert_page_headers(response)
            assert ALICE_ID not in response.text
            assert image.handle not in response.text
            assert "a lighthouse" not in response.text
        signer = store_signer(started)
        response = post(
            started,
            f"/images/gallery/{bad}/{image.handle}/pin",
            {"form": signer.form_token(bad, image.handle)},
        )
        assert response.status_code == 403
    assert row(started, image.handle)["pinned_at"] is None


def test_another_users_results_are_not_found_on_every_gallery_route(started, alice, bob):
    image = ok(alice.call("generate_image", prompt="alice's"))
    video = video_of(ok(alice.call("generate_video", prompt="alice's video")))
    ok(bob.call("generate_image", prompt="bob's"))
    bobs = gallery_path(bob)
    token = token_of(PUBLIC_URL + bobs)
    signer = store_signer(started)
    for handle in (image.handle, video):
        for suffix in ("", "/file", "/download", "/thumb", "/delete"):
            response = get(started, bobs + handle + suffix)
            assert response.status_code == 404, suffix
            assert "alice" not in response.text
        for action in ("pin", "unpin", "delete"):
            response = post(started, f"{bobs}{handle}/{action}", {"form": signer.form_token(token, handle)})
            assert response.status_code == 404, action
        assert bob.call("pin_result", handle=handle).is_error
        assert bob.call("unpin_result", handle=handle).is_error
        found = row(started, handle)
        assert found["pinned_at"] is None
        assert found["expired_at"] is None
    assert get(started, gallery_path(alice) + image.handle + "/file").status_code == 200


def test_pin_and_delete_need_the_form_token_of_the_page(started, alice):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    other = ok(alice.call("generate_image", prompt="another"))
    path = gallery_path(alice)
    token = token_of(PUBLIC_URL + path)
    page = get(started, path + image.handle)
    right = form(page, f"{image.handle}/pin")
    signer = store_signer(started)
    fresh = signer.gallery_token(ALICE_ID, expiry_of(token) + 60)  # another link of the same user
    for action in ("pin", "delete"):
        target = f"{path}{image.handle}/{action}"
        refused = [
            post(started, target),
            post(started, target, {"form": ""}),
            post(started, target, {"form": right[:-2]}),
            post(started, target, {"form": signer.form_token(token, other.handle)}),  # another result's
            post(started, target, {"form": signer.form_token(fresh, image.handle)}),  # another link's
            post(
                started,
                target,
                content=json.dumps({"form": right}),
                headers={"content-type": "application/json"},
            ),
            post(
                started,
                target,
                content="form=" + right + "&x=" + "y" * 5000,
                headers={"content-type": "application/x-www-form-urlencoded"},
            ),
        ]
        assert [response.status_code for response in refused] == [403] * len(refused), action
    for method in ("GET", "PUT"):
        assert httpx2.request(method, f"{started.url}{path}{image.handle}/pin").status_code == 404
    assert get(started, "/images/gallery/").status_code == 404
    assert get(started, f"{path}{image.handle}/other/path").status_code == 404
    found = row(started, image.handle)
    assert found["pinned_at"] is None
    assert found["expired_at"] is None


# --- pins ------------------------------------------------------------------------------------------------


def test_pin_and_unpin_on_the_result_page(started, alice):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    path = gallery_path(alice)
    page = get(started, path + image.handle)
    assert "Pin (keep for good)" in page.text
    pinned = post(started, f"{path}{image.handle}/pin", {"form": form(page, f"{image.handle}/pin")})
    assert pinned.status_code == 303
    assert pinned.headers["location"] == f"../{image.handle}"
    found = row(started, image.handle)
    assert found["pinned_at"] is not None
    assert found["pinned_by"] == ALICE_ID
    page = get(started, path + image.handle)
    assert "never while pinned" in page.text
    assert ">Unpin</button>" in page.text
    index = get(started, path)
    assert '<span class="badge pin">Pinned</span>' in index.text
    assert "Pinned, kept until unpinned" in index.text
    [item] = listed(alice)["results"]
    assert item["pinned"] is True
    unpinned = post(started, f"{path}{image.handle}/unpin", {"form": form(page, f"{image.handle}/unpin")})
    assert unpinned.status_code == 303
    assert row(started, image.handle)["pinned_at"] is None
    assert listed(alice)["results"][0]["pinned"] is False
    # pinning twice, or unpinning what is not pinned, changes nothing and is no error
    assert (
        post(
            started, f"{path}{image.handle}/unpin", {"form": form(page, f"{image.handle}/unpin")}
        ).status_code
        == 303
    )
    assert "Unpinned" in ok(alice.call("unpin_result", handle=image.handle)).text


def test_a_pinned_result_outlives_its_ttl_and_unpinning_restores_its_expiry(stack):
    ttl = 2
    started = stack.start(public_url=PUBLIC_URL, store_ttl_seconds=ttl)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    kept = ok(alice.call("generate_image", prompt="keep me"))
    lost = ok(alice.call("generate_image", prompt="let me go"))
    answer = ok(alice.call("pin_result", handle=kept.handle))
    assert answer.text.startswith(f"Pinned {kept.handle}")
    expires_at = row(started, kept.handle)["expires_at"]
    time.sleep(ttl + 0.5)
    path = gallery_path(alice)
    assert get(started, path + lost.handle + "/file").status_code == 404
    assert get(started, path + kept.handle + "/file").status_code == 200
    assert not alice.call("edit_image", prompt="night", image=kept.handle).is_error
    items = {item["handle"]: item for item in listed(alice)["results"]}
    assert items[kept.handle]["expired"] is False
    assert items[kept.handle]["pinned"] is True
    assert items[lost.handle]["expired"] is True
    # its download link stays valid while it is pinned
    assert get(started, items[kept.handle]["link"].removeprefix(PUBLIC_URL)).status_code == 200
    # unpinned, it has its original expiry again, which has passed
    answer = ok(alice.call("unpin_result", handle=kept.handle))
    assert "within a minute" in answer.text
    assert row(started, kept.handle)["expires_at"] == expires_at
    assert get(started, path + kept.handle + "/file").status_code == 404
    started.stop()
    started.start(public_url=PUBLIC_URL, store_ttl_seconds=ttl)  # the next sweep runs at the start
    found = row(started, kept.handle)
    assert found["expired_reason"] == "retention"
    assert not (started.store_dir / kept.handle).exists()


def test_pin_and_unpin_tools_answer_for_unknown_and_other_results(started, alice, bob):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    for tool in ("pin_result", "unpin_result"):
        for handle in ("img_0000000000", "nonsense", image.handle):
            result = bob.call(tool, handle=handle)
            assert result.is_error, (tool, handle)
            assert image.handle not in result.text or handle == image.handle
    unpinned = ok(alice.call("unpin_result", handle=image.handle))
    assert "It expires at " in unpinned.text


def test_a_pin_over_the_limit_is_refused_on_the_result_page_and_the_usage_is_shown(stack):
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    kept = ok(alice.call("generate_image", prompt="keep me"))
    other = ok(alice.call("generate_image", prompt="and me"))
    ok(alice.call("pin_result", handle=kept.handle))
    path = gallery_path(alice)
    pinned, needed = row(started, kept.handle)["size_bytes"], row(started, other.handle)["size_bytes"]
    # the next server lets pins take just what is pinned now
    started.start(public_url=PUBLIC_URL, pin_max_bytes=pinned)
    usage = PinUsage(pinned=pinned, limit=pinned, own=pinned)
    index = get(started, path)
    assert html.unescape(index.text).count(html.unescape(pages.pins_html(usage))) == 1
    assert "Over the limit" not in index.text
    page = get(started, path + other.handle)
    assert pages.pins_html(usage) in page.text
    refused = post(started, f"{path}{other.handle}/pin", {"form": form(page, f"{other.handle}/pin")})
    assert refused.status_code == 303
    assert refused.headers["location"] == f"../{other.handle}?refused=pin"
    assert row(started, other.handle)["pinned_at"] is None
    page = get(started, path + other.handle + "?refused=pin")
    assert page.status_code == 200
    assert_page_headers(page)
    alert = f'<p class="error alert" role="alert">{html.escape(pin_refusal(usage, needed))}</p>'
    assert alert in page.text
    assert "Unpin or delete a pinned result first" in page.text
    assert ">Pin (keep for good)</button>" in page.text  # it can be tried again
    # the result page of a pinned result, or without the query, says nothing of it
    assert 'role="alert"' not in get(started, path + other.handle).text
    assert 'role="alert"' not in get(started, path + kept.handle + "?refused=pin").text
    # the tool refuses it with the same words
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    answer = alice.call("pin_result", handle=other.handle)
    assert answer.is_error
    assert pin_refusal(usage, needed) in answer.text
    # unpinning is always allowed, and makes room for the other pin
    page = get(started, path + kept.handle)
    assert post(started, f"{path}{kept.handle}/unpin", {"form": form(page, "unpin")}).status_code == 303
    page = get(started, path + other.handle)
    assert post(started, f"{path}{other.handle}/pin", {"form": form(page, "pin")}).headers["location"] == (
        f"../{other.handle}"
    )
    assert row(started, other.handle)["pinned_at"] is not None


def test_a_result_larger_than_the_pin_limit_is_refused_with_its_own_message(stack):
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    image = ok(alice.call("generate_image", prompt="too big to pin"))
    needed = row(started, image.handle)["size_bytes"]
    started.start(public_url=PUBLIC_URL, pin_max_bytes=needed - 1)
    answer = connect(started, ALICE_TOKEN, chat_id="chat-1").call("pin_result", handle=image.handle)
    assert answer.is_error
    assert "is larger than the pin limit" in answer.text
    assert "Unpin" not in answer.text
    assert row(started, image.handle)["pinned_at"] is None


def test_pins_over_a_lowered_limit_stay_and_the_pages_say_so(stack):
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    kept = ok(alice.call("generate_image", prompt="keep me"))
    other = ok(alice.call("generate_image", prompt="and me"))
    ok(alice.call("pin_result", handle=kept.handle))
    path = gallery_path(alice)
    started.start(public_url=PUBLIC_URL, pin_max_bytes=1)
    index = get(started, path)
    assert "Over the limit: new pins are refused until pinned results are unpinned or deleted." in index.text
    assert '<span class="badge pin">Pinned</span>' in index.text
    assert row(started, kept.handle)["pinned_at"] is not None
    page = get(started, path + other.handle)
    refused = post(started, f"{path}{other.handle}/pin", {"form": form(page, "pin")})
    assert refused.headers["location"] == f"../{other.handle}?refused=pin"
    # pinning what is pinned already is no change, and no refusal
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    assert ok(alice.call("pin_result", handle=kept.handle)).text.startswith(f"Pinned {kept.handle}")
    ok(alice.call("unpin_result", handle=kept.handle))
    assert "Over the limit" not in get(started, path).text


# --- deletes ---------------------------------------------------------------------------------------------


def test_delete_removes_the_file_and_keeps_the_history(started, alice):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    pinned = video_of(ok(alice.call("generate_video", prompt="waves")))
    ok(alice.call("pin_result", handle=pinned))
    link = {item["handle"]: item["link"] for item in listed(alice)["results"]}
    path = gallery_path(alice)
    for handle in (image.handle, pinned):
        confirm = get(started, f"{path}{handle}/delete")
        assert confirm.status_code == 200
        assert_page_headers(confirm)
        assert "Delete this" in confirm.text
        assert f'href="../{handle}">Cancel</a>' in confirm.text
        deleted = post(started, f"{path}{handle}/delete", {"form": form(confirm, "delete")})
        assert deleted.status_code == 303
        assert deleted.headers["location"] == "../"
        assert not (started.store_dir / handle).exists()
        found = row(started, handle)
        assert found["expired_reason"] == "deleted"
        assert found["deleted_by"] == ALICE_ID
        assert found["expired_at"] is not None
        assert found["pinned_at"] is None
        # it is no longer kept: its content routes answer 404, its page shows the history
        assert get(started, path + handle).status_code == 200
        for suffix in ("/file", "/download", "/thumb", "/delete"):
            assert get(started, path + handle + suffix).status_code == 404, suffix
        assert post(started, f"{path}{handle}/delete", {"form": form(confirm, "delete")}).status_code == 404
        assert post(started, f"{path}{handle}/pin", {"form": form(confirm, "delete")}).status_code == 404
        assert get(started, link[handle].removeprefix(PUBLIC_URL)).status_code == 404
        assert alice.call("pin_result", handle=handle).is_error
    page = get(started, path + image.handle)
    # One flex item, so the space before the time is kept.
    assert '<div class="media gone"><span>Deleted <time ' in page.text
    assert "a lighthouse" not in page.text  # the history stays, without the prompt
    assert image.handle in page.text
    assert "/file" not in page.text
    index = get(started, path)
    assert index.text.count('<span class="badge deleted">Deleted</span>') == 2
    assert f'href="{image.handle}"' not in index.text
    assert "a lighthouse" not in index.text
    items = listed(alice)["results"]
    assert [item["deleted"] for item in items] == [True, True]
    assert all(item["expired"] and "link" not in item for item in items)
    assert alice.call("edit_image", prompt="x", image=image.handle).is_error


# --- restarts --------------------------------------------------------------------------------------------


def test_links_and_pins_survive_a_restart_and_a_new_server_on_the_same_store(stack):
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    image = ok(alice.call("generate_image", prompt="keep me"))
    other = ok(alice.call("generate_image", prompt="let me go"))
    ok(alice.call("pin_result", handle=image.handle))
    path = gallery_path(alice)
    fresh = gallery_path(alice)
    started.stop()
    # the next server keeps results for a second only: the pin outlives that
    started.start(public_url=PUBLIC_URL, store_ttl_seconds=1)
    time.sleep(1.2)
    for link in (path, fresh):
        index = get(started, link)
        assert index.status_code == 200
        assert '<span class="badge pin">Pinned</span>' in index.text
    assert get(started, path + image.handle + "/file").status_code == 200
    assert get(started, path + other.handle + "/file").status_code == 404
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    ok(alice.call("generate_image", prompt="new"))
    assert {item["handle"]: item["pinned"] for item in listed(alice)["results"]}[image.handle] is True


# --- posters ---------------------------------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("CI"), reason="ffmpeg is not installed"
)


def real_video(tmp_path, width: int = 640, height: int = 360) -> bytes:
    """A one second MP4 of a test pattern, made by ffmpeg (the external oracle for a decodable video)."""
    out = tmp_path / "pattern.mp4"
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    source = f"testsrc=size={width}x{height}:rate=5"
    command = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, "-t", "1", "-pix_fmt", "yuv420p", str(out)]
    subprocess.run(command, check=True)  # noqa: S603
    return out.read_bytes()


@needs_ffmpeg
def test_a_video_gets_a_poster_frame_when_it_is_saved_and_it_goes_with_the_video(stack, tmp_path):
    stack.gateway.behaviours["video-default"] = Behaviour(video=real_video(tmp_path))
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    video = video_of(ok(alice.call("generate_video", prompt="waves")))
    poster_file = started.store_dir / f"{video}.poster.jpg"
    assert poster_file.exists()  # made at save, not at the first request
    assert row(started, video)["poster_bytes"] == poster_file.stat().st_size  # it counts in the store
    path = gallery_path(alice)
    thumb = get(started, path + video + "/thumb")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    picture = Image.open(io.BytesIO(thumb.content))
    assert picture.format == "JPEG"
    assert picture.size == (480, 270)  # longest side 480, aspect kept
    confirm = get(started, f"{path}{video}/delete")
    post(started, f"{path}{video}/delete", {"form": form(confirm, "delete")})
    assert not poster_file.exists()


@needs_ffmpeg
def test_an_older_video_without_a_poster_gets_one_on_first_use(stack, tmp_path):
    stack.gateway.behaviours["video-default"] = Behaviour(video=real_video(tmp_path))
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    video = video_of(ok(alice.call("generate_video", prompt="waves")))
    poster_file = started.store_dir / f"{video}.poster.jpg"
    poster_file.unlink()  # a video saved before posters existed
    path = gallery_path(alice)
    thumb = get(started, path + video + "/thumb")
    assert thumb.headers["content-type"] == "image/jpeg"
    assert poster_file.read_bytes() == thumb.content


def test_a_video_ffmpeg_cannot_read_shows_the_icon_and_is_logged_once(started, alice, caplog):
    video = video_of(ok(alice.call("generate_video", prompt="waves")))
    path = gallery_path(alice)
    for _ in range(3):
        thumb = get(started, path + video + "/thumb")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/svg+xml"
        assert b"<svg" in thumb.content
    assert not (started.store_dir / f"{video}.poster.jpg").exists()
    assert sum(f"no poster for {video}" in record.getMessage() for record in caplog.records) == 1


def test_the_stub_streams_a_large_video_with_byte_ranges(stack):
    apply_video_options(stack.gateway, [], ["video-default=3"])
    size = 3 * 1024 * 1024
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    video = video_of(ok(alice.call("generate_video", prompt="waves")))
    path = gallery_path(alice)
    whole = get(started, path + video + "/file")
    assert whole.content == mp4_part(size, "video-default", 0, size)
    tail = get(started, path + video + "/file", headers={"Range": f"bytes={size - 1000}-"})
    assert tail.status_code == 206
    assert tail.content == mp4_part(size, "video-default", size - 1000, size)


# --- ending the earlier links -------------------------------------------------------------------------------


def test_a_user_ends_all_their_earlier_links_and_nobody_elses(started, alice, bob):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    old, bobs = gallery_path(alice), gallery_path(bob)
    old_page = get(started, old + image.handle)
    download = listed(alice)["results"][0]["link"].removeprefix(PUBLIC_URL)
    answer = ok(alice.call("gallery_link", end_earlier_links=True))
    assert "Earlier gallery links no longer work." in answer.text
    new = GALLERY_LINK.search(answer.text).group(1)  # type: ignore[union-attr]
    assert get(started, old).status_code == 403
    # nor does a form of a page that was open
    old_form = {"form": form(old_page, f"{image.handle}/pin")}
    assert post(started, f"{old}{image.handle}/pin", old_form).status_code == 403
    for path in (new, bobs, download):
        assert get(started, path).status_code == 200
    # also after a restart, and again
    started.stop()
    started.start(public_url=PUBLIC_URL)
    assert get(started, old).status_code == 403
    assert get(started, new).status_code == 200
    ok(connect(started, ALICE_TOKEN).call("gallery_link", end_earlier_links=True))
    assert get(started, new).status_code == 403


def test_a_link_from_before_the_generations_is_signed_as_it_was():
    expires = int(time.time()) + DAY
    mac = hmac.new(KEY, f"gallery\0{ALICE_ID}\0{expires}".encode(), hashlib.sha256).digest()
    token = LinkSigner(PUBLIC_URL, KEY).gallery_token(ALICE_ID, expires)
    assert token.split(".")[2] == base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def test_links_are_not_ended_while_the_database_is_away(stack, proxy, monkeypatch):
    monkeypatch.setattr(database, "POOL_TIMEOUT_SECONDS", 0.5)
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN)
    path = gallery_path(alice)
    proxy.cut()
    assert alice.call("gallery_link", end_earlier_links=True).is_error
    # the page needs the database, but the link is still good (403 when it is not)
    assert get(started, path).status_code == 503
