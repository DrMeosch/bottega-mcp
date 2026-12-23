"""The gallery: each user's results as plain web pages, reached with a personal signed link.

It works without Open WebUI. A gallery link (see LinkSigner) names one user and is valid until its expiry;
whoever has it sees that user's results from every chat, newest first, and can open, download, pin, unpin
and delete them. The pages are rendered on the server: no script, no third-party asset, and a strict
Content-Security-Policy. Every path is under the link's token, and every handle in it must belong to the
link's user, so that a link for one user never shows another user's results: another user's handle is
answered like one that does not exist (404). The forms carry a token derived from the link and the result.

All links in the pages are relative, so that the pages work behind a reverse proxy that serves this server
under a path. A result that is not kept (deleted, expired) answers 404 on every route but its page, which
shows it as history.

`ResultPages` holds what the gallery shares with the admin pages (`admin.py`), which show every user's
results with the same result page, files, thumbnails, pins and deletes: the scope is the viewer's `owner`,
one user (the gallery) or None (every user, the admin). Only how a viewer is found and what a form carries
differ.
"""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import ClassVar
from urllib.parse import parse_qs, urlencode

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from . import images, videos
from .db import DatabaseUnavailable, utc
from .service import GALLERY_PATH, LinkSigner
from .serving import ranged
from .store import Kind, MediaStore, PinLimitError, PinUsage, ResultRow, StoredMedia, megabytes, pin_refusal

logger = logging.getLogger(__name__)

# How many results one page lists.
PAGE_SIZE = 50
# How much of a prompt a gallery entry shows.
PROMPT_START_CHARS = 80
# Thumbnails: the longest side and the most bytes of the small copy of an image, how many are kept in
# memory, and how many are made at once.
THUMB_SIDE = 480
THUMB_BYTES = 96 * 1024
THUMB_CACHE_ENTRIES = 256
THUMB_WORKERS = 2
# The largest form body accepted (a form holds one token).
MAX_FORM_BYTES = 4096

_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")
_ACTIONS = ("pin", "unpin")
# The query of a result page after its pin was refused for the pin limit: the page says why.
PIN_REFUSED = "refused=pin"
_EVERY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
FORM_FIELD = "form"

STYLE = """
:root{color-scheme:light dark;--bg:#f4f5f7;--card:#fff;--text:#1c1f24;--muted:#5d6570;--line:#dde1e6;
--accent:#2c63d4;--on-accent:#fff;--danger:#c0362c;--pin:#9a6200;--ok:#1d7a3a}
@media (prefers-color-scheme:dark){:root{--bg:#111317;--card:#1b1e23;--text:#e7e9ec;--muted:#9aa2ad;
--line:#2d323a;--accent:#7ba5ff;--on-accent:#0d1626;--danger:#ff7b6f;--pin:#e3b14f;--ok:#5cc98a}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
a{color:var(--accent)}
time{white-space:nowrap}
header{background:var(--card);border-bottom:1px solid var(--line)}
.bar{max-width:1200px;margin:0 auto;padding:12px 16px;display:flex;flex-wrap:wrap;gap:10px 16px;
align-items:center}
h1{font-size:18px;line-height:1.3;margin:0;flex:1 1 auto}
.back{text-decoration:none;font-weight:600}
nav.filters{display:flex;gap:6px}
nav.filters a{padding:5px 12px;border-radius:999px;border:1px solid var(--line);color:var(--muted);
text-decoration:none;font-size:14px}
nav.filters a[aria-current=page]{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
main{max-width:1200px;margin:0 auto;padding:16px}
.grid{list-style:none;margin:0;padding:0;display:grid;gap:12px;
grid-template-columns:repeat(auto-fill,minmax(150px,1fr))}
@media (min-width:600px){.grid{grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:16px}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;
display:flex;flex-direction:column;min-width:0}
.card>a{color:inherit;text-decoration:none;display:flex;flex-direction:column;flex:1 1 auto}
.card>a:hover .thumb img{opacity:.92}
.thumb{aspect-ratio:1/1;background:var(--line);display:flex;align-items:center;justify-content:center;
overflow:hidden;color:var(--muted)}
.thumb{position:relative}
.play{position:absolute;right:8px;bottom:8px;width:30px;height:30px;border-radius:50%;
background:rgba(0,0,0,.62);color:#fff;display:flex;align-items:center;justify-content:center}
.thumb .play svg{width:14px;height:14px}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb svg{width:44px;height:44px}
.thumb.gone svg{opacity:.45}
.meta{padding:8px 10px 10px;display:flex;flex-direction:column;gap:3px;min-width:0}
.prompt{margin:0;font-size:14px;overflow-wrap:anywhere}
.small{margin:0;font-size:12.5px;color:var(--muted);overflow-wrap:anywhere}
.badges{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 2px}
.badge{display:inline-block;font-size:11.5px;font-weight:600;line-height:1.5;padding:0 7px;
border-radius:999px;border:1px solid currentColor;color:var(--muted)}
.badge.pin{color:var(--pin)}
.badge.deleted{color:var(--danger)}
.pager{display:flex;justify-content:space-between;gap:12px;margin:20px 0 4px}
.empty{color:var(--muted);text-align:center;padding:48px 16px}
.button,button{display:inline-flex;align-items:center;justify-content:center;min-height:38px;
padding:7px 16px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--text);
font:inherit;font-weight:600;text-decoration:none;cursor:pointer}
.button.primary,button.primary{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
.button.danger,button.danger{color:var(--danger);border-color:var(--danger)}
button.danger.solid{background:var(--danger);color:var(--card)}
.media{background:#000;border-radius:10px;overflow:hidden;display:flex;justify-content:center}
.media img,.media video{display:block;max-width:100%;max-height:78vh;width:auto;height:auto}
.media.gone{background:var(--card);border:1px solid var(--line);color:var(--muted);padding:40px 16px;
text-align:center}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
.actions form{margin:0}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;margin:8px 0 0;
background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
dt{color:var(--muted)}
dd{margin:0;overflow-wrap:anywhere;white-space:pre-wrap}
.notice{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px 16px;
max-width:640px;margin:24px auto}
.notice h2{margin:0 0 8px;font-size:18px}
.notice p{margin:0 0 12px}
.notice>:last-child{margin-bottom:0}
.confirm .thumb{width:160px;border-radius:8px;margin:0 0 14px}
@media (max-width:480px){dl{grid-template-columns:1fr;gap:2px}dd{margin-bottom:8px}}
nav.top{background:var(--card);border-bottom:1px solid var(--line)}
nav.top .bar{padding:8px 16px;gap:6px 16px}
nav.top a{text-decoration:none;font-weight:600}
nav.top form{margin:0}
nav.top .links{display:flex;gap:16px;order:1;flex-basis:100%}
@media (min-width:600px){nav.top .links{order:0;flex-basis:auto}}
nav.top button{min-height:32px;padding:4px 12px}
.brand{font-weight:700;margin-right:auto}
h2{font-size:16px;margin:22px 0 8px}
nav.filters{flex-wrap:wrap;align-items:center}
nav.filters span{color:var(--muted);font-size:13px;margin-right:2px}
.choices{display:flex;flex-wrap:wrap;gap:8px 24px;margin:0 0 10px}
label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--muted)}
input,select{font:inherit;font-size:16px;color:var(--text);background:var(--bg);border:1px solid var(--line);
border-radius:8px;min-height:38px;padding:6px 10px;width:100%;min-width:0}
form.filter{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px 12px;
align-items:end;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;
margin:0 0 16px}
.go{display:flex;gap:8px}
.rows{list-style:none;margin:0;padding:0;background:var(--card);border:1px solid var(--line);
border-radius:10px;overflow:hidden}
.rows li+li{border-top:1px solid var(--line)}
.rows a{display:flex;flex-direction:column;gap:3px;padding:10px 14px;color:inherit;text-decoration:none}
.rows a:hover{background:var(--bg)}
.line{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center;min-width:0}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;overflow-wrap:anywhere}
.who{color:var(--text);font-weight:600}
.badge.running{color:var(--accent)}
.badge.succeeded{color:var(--ok)}
.badge.failed{color:var(--danger)}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:0;
font-size:13px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.table{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:7px 12px;text-align:left;border-top:1px solid var(--line);white-space:nowrap}
thead th{border-top:0;color:var(--muted);font-weight:600}
tbody th{font-weight:600}
.num{text-align:right;font-variant-numeric:tabular-nums}
tr.sub td:first-child{padding-left:26px;color:var(--muted);white-space:normal;overflow-wrap:anywhere;
min-width:120px}
.signin form{display:flex;flex-direction:column;gap:12px}
.error{color:var(--danger);font-weight:600}
.pins{margin:0 0 14px}
.alert{margin:14px 0 0}
"""

STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; img-src 'self'; media-src 'self'; "
    f"style-src 'sha256-{STYLE_HASH}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
# Every response of the gallery: the token is in the address, so nothing may send it on as a referrer or
# keep it in a shared cache.
COMMON_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
PAGE_HEADERS = {
    **COMMON_HEADERS,
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Frame-Options": "DENY",
}
# A thumbnail never changes for its handle.
THUMB_HEADERS = {**COMMON_HEADERS, "Cache-Control": "private, max-age=86400, immutable"}

IMAGE_ICON = (
    '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2.5"/>'
    '<circle cx="9" cy="9.5" r="1.8"/><path d="M3.5 18l5.5-5.5 4 4 2.5-2.5 5 5"/></svg>'
)
VIDEO_ICON = (
    '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="14" rx="2.5"/>'
    '<path d="M10 9.2v5.6l4.8-2.8z" fill="currentColor"/></svg>'
)

# What a video without a poster frame shows instead, served as an image of its own: the outline of a
# screen, with room around it so that it looks like the other placeholder icons when it fills a thumbnail.
VIDEO_FALLBACK = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-26 -26 76 76" fill="none" stroke="#8a929c" '
    b'stroke-width="1.6" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="14" rx="2.5"/></svg>'
)
PLAY_MARKER = (
    '<span class="play"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" '
    'fill="currentColor"/></svg></span>'
)

FORBIDDEN = (
    "This gallery link does not work",
    "It may have expired. Ask the assistant in the chat for a new link to your gallery.",
)


@dataclass(frozen=True)
class Viewer:
    """Who looks at the pages: whose results they show and change, and who acts.

    `owner` is whose results the pages show: one user's (the gallery), or None for every user's (the admin).
    `user_id` is who acts, as a pin or a delete records it. `token` is what the forms are bound to: the
    gallery link's token, or the admin session's.
    """

    user_id: str
    token: str
    owner: str | None

    @property
    def everyone(self) -> bool:
        """Whether the viewer sees every user's results (the admin), so the pages also name their user."""
        return self.owner is None


class Thumbnails:
    """The small copies of images that the lists show, made on the server once and then kept in memory; for
    a video, its poster frame. Shared by the gallery and the admin pages."""

    def __init__(self) -> None:
        self._cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._limiter = anyio.CapacityLimiter(THUMB_WORKERS)

    async def response(self, store: MediaStore, entry: StoredMedia, headers: dict[str, str]) -> Response:
        """The thumbnail of `entry` (an icon for a video without a poster frame), or a 404 page."""
        if entry.kind == "video":
            poster = await store.poster(entry)
            if poster is None:
                return Response(
                    VIDEO_FALLBACK, media_type="image/svg+xml", headers={**headers, **COMMON_HEADERS}
                )
            return Response(poster, media_type="image/jpeg", headers=headers)
        cached = self._cache.get(entry.handle)
        if cached is None:
            try:
                cached = await anyio.to_thread.run_sync(_thumbnail, entry, limiter=self._limiter)
            except FileNotFoundError:
                return _not_found()
            except images.InvalidImageError:
                logger.warning("result %s is not a readable image; no thumbnail", entry.handle)
                return _not_found()
            self._cache[entry.handle] = cached
            while len(self._cache) > THUMB_CACHE_ENTRIES:
                self._cache.popitem(last=False)
        else:
            self._cache.move_to_end(entry.handle)
        data, mime_type = cached
        return Response(data, media_type=mime_type, headers=headers)

    def forget(self, handle: str) -> None:
        self._cache.pop(handle, None)


class ResultPages:
    """The pages of single results, shared by the gallery and the admin pages: a result's page, its file
    inline and as a download, its thumbnail, pin, unpin and delete (with a confirmation page).

    A subclass says how a request's viewer is found (`viewer`), what the forms carry (`form_field`,
    `form_ok`), and what stands above each page (`chrome`). Every route is relative to a list page at
    `base + "/"`, and a result's routes are `base + "/<handle>..."`.
    """

    # The headers of a thumbnail: the gallery lets the browser keep it (it never changes for its handle).
    thumb_headers: ClassVar[dict[str, str]] = THUMB_HEADERS

    def __init__(
        self,
        store: MediaStore,
        *,
        thumbs: Thumbnails | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._thumbs = thumbs or Thumbnails()
        self._clock = clock

    # --- what a subclass says --------------------------------------------------------------------------

    async def viewer(self, request: Request) -> Viewer | Response:
        """The viewer of the request, or the answer that refuses it."""
        raise NotImplementedError

    def form_field(self, viewer: Viewer, handle: str) -> str:
        """The hidden field a form about the result `handle` carries."""
        raise NotImplementedError

    def form_ok(self, viewer: Viewer, handle: str, value: str) -> bool:
        """Whether a form about the result `handle` carries the right value."""
        raise NotImplementedError

    async def refused_post(self, request: Request) -> Response | None:
        """The answer that refuses a form post before it is read (None: it may go on)."""
        return None

    def chrome(self, viewer: Viewer) -> str:
        """What stands above the header of every page (the admin's navigation)."""
        return ""

    def form_refused(self, viewer: Viewer) -> Response:
        """The answer to a form whose token is wrong."""
        return _forbidden()

    # --- routes ----------------------------------------------------------------------------------------

    def result_routes(self, base: str) -> list[Route]:
        return [
            Route(base + "/{handle}", self.result, methods=["GET"]),
            Route(base + "/{handle}/file", self.file, methods=["GET"]),
            Route(base + "/{handle}/download", self.download, methods=["GET"]),
            Route(base + "/{handle}/thumb", self.thumb, methods=["GET"]),
            Route(base + "/{handle}/delete", self.confirm_delete, methods=["GET"]),
            Route(base + "/{handle}/delete", self.delete, methods=["POST"]),
            Route(base + "/{handle}/{action}", self.pin, methods=["POST"]),
        ]

    # --- pages -----------------------------------------------------------------------------------------

    async def result(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        handle = request.path_params["handle"]
        found = await self._row(viewer, handle)
        if isinstance(found, Response):
            return found
        row = found
        entry = self._store.owned(viewer.owner, handle)
        usage = None
        if entry is not None and not row.deleted:
            try:
                usage = await self._store.pin_usage(viewer.owner)
            except DatabaseUnavailable:
                return _unavailable()
        refused = request.url.query == PIN_REFUSED
        return _page(self._result_html(viewer, row, entry, usage=usage, refused=refused))

    async def confirm_delete(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        handle = request.path_params["handle"]
        found = await self._row(viewer, handle)
        if isinstance(found, Response):
            return found
        entry = self._store.owned(viewer.owner, handle)
        if entry is None:
            return _not_found()
        what = "video" if entry.kind == "video" else "image"
        marker = PLAY_MARKER if entry.kind == "video" else ""
        preview = f'<div class="thumb"><img src="thumb" alt="">{marker}</div>'
        whose = f" of {_e(found.user_id)}" if viewer.everyone else ""
        body = (
            self.chrome(viewer)
            + _header(f"Delete this {what}?", back=f"../{handle}", back_label="Back")
            + '<main><div class="notice confirm">'
            + preview
            + f"<p>The {what} {handle}{whose} is deleted for good: its file and its prompt are removed and "
            "its links stop working. It stays listed in the gallery as deleted.</p>"
            + '<div class="actions">'
            + f'<form method="post" action="delete">{self.form_field(viewer, handle)}'
            + '<button class="danger solid" type="submit">Delete</button></form>'
            + f'<a class="button" href="../{handle}">Cancel</a></div></div></main>'
        )
        return _page(_document(f"Delete {handle}", body))

    # --- files -----------------------------------------------------------------------------------------

    async def file(self, request: Request) -> Response:
        return await self._serve(request, attachment=False)

    async def download(self, request: Request) -> Response:
        return await self._serve(request, attachment=True)

    async def _serve(self, request: Request, *, attachment: bool) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        entry = await self._entry(viewer, request.path_params["handle"])
        if isinstance(entry, Response):
            return entry
        try:
            file = self._store.open(entry)
        except FileNotFoundError:  # deleted since it was found
            return _not_found()
        extension = {**images.EXTENSIONS, **videos.EXTENSIONS}.get(entry.mime_type)
        filename = f"{entry.handle}.{extension}" if extension else entry.handle
        headers = {
            **COMMON_HEADERS,
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'{"attachment" if attachment else "inline"}; filename="{filename}"',
        }
        return ranged(request, file, media_type=entry.mime_type, headers=headers)

    async def thumb(self, request: Request) -> Response:
        """A small copy of an image for the list; for a video its poster frame, or an icon when none can be
        taken."""
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        entry = await self._entry(viewer, request.path_params["handle"])
        if isinstance(entry, Response):
            return entry
        return await self._thumbs.response(self._store, entry, self.thumb_headers)

    # --- actions ---------------------------------------------------------------------------------------

    async def pin(self, request: Request) -> Response:
        refused = await self.refused_post(request)
        if refused is not None:
            return refused
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        handle, action = request.path_params["handle"], request.path_params["action"]
        if action not in _ACTIONS:
            return _not_found()
        checked = await self._checked_form(request, viewer, handle)
        if checked is not None:
            return checked
        change = self._store.pin if action == "pin" else self._store.unpin
        try:
            entry = await change(viewer.owner, handle, by=viewer.user_id)
        except DatabaseUnavailable:
            return _unavailable()
        except PinLimitError:
            # Back to the result page, which says why with the usage of the moment.
            return _see_other(f"../{handle}?{PIN_REFUSED}")
        if entry is None:
            return _not_found()
        return _see_other(f"../{handle}")

    async def delete(self, request: Request) -> Response:
        refused = await self.refused_post(request)
        if refused is not None:
            return refused
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        handle = request.path_params["handle"]
        checked = await self._checked_form(request, viewer, handle)
        if checked is not None:
            return checked
        try:
            entry = await self._store.delete(viewer.owner, handle, by=viewer.user_id)
        except DatabaseUnavailable:
            return _unavailable()
        self._thumbs.forget(handle)
        if entry is None:
            return _not_found()
        return _see_other("../")

    async def _checked_form(self, request: Request, viewer: Viewer, handle: str) -> Response | None:
        """None when the form carries the right token for this viewer and result; else the refusal."""
        if not _HANDLE.fullmatch(handle):
            return _not_found()
        body = await form_body(request)
        value = (body or {}).get(FORM_FIELD, [""])[0]
        if not value or not self.form_ok(viewer, handle, value):
            return self.form_refused(viewer)
        return None

    # --- lookups ---------------------------------------------------------------------------------------

    async def _row(self, viewer: Viewer, handle: str) -> ResultRow | Response:
        if not _HANDLE.fullmatch(handle):
            return _not_found()
        try:
            row = await self._store.row(viewer.owner, handle)
        except DatabaseUnavailable:
            return _unavailable()
        return _not_found() if row is None else row

    async def _entry(self, viewer: Viewer, handle: str) -> StoredMedia | Response:
        """The kept result `handle` of the viewer; else the 404 answer."""
        if not _HANDLE.fullmatch(handle):
            return _not_found()
        entry = self._store.owned(viewer.owner, handle)
        return entry if entry is not None else _not_found()

    # --- HTML ------------------------------------------------------------------------------------------

    def grid(self, viewer: Viewer, rows: list[ResultRow]) -> str:
        """The results as a grid of cards, or a line that says there are none."""
        if not rows:
            return '<p class="empty">No results here yet.</p>'
        now = self._clock()
        return '<ul class="grid">' + "".join(self._card(viewer, row, now) for row in rows) + "</ul>"

    def _card(self, viewer: Viewer, row: ResultRow, now: float) -> str:
        entry = None if row.lapsed(now) else self._store.owned(viewer.owner, row.handle)
        badges = []
        if row.kind == "video":
            badges.append('<span class="badge">Video</span>')
        icon = VIDEO_ICON if row.kind == "video" else IMAGE_ICON
        if row.deleted:
            badges.append('<span class="badge deleted">Deleted</span>')
            picture = f'<div class="thumb gone">{icon}</div>'
        elif entry is None:
            badges.append('<span class="badge">Expired</span>')
            picture = f'<div class="thumb gone">{icon}</div>'
        else:
            if entry.pinned:
                badges.append('<span class="badge pin">Pinned</span>')
            marker = PLAY_MARKER if row.kind == "video" else ""
            shown = f'<img src="{row.handle}/thumb" alt="" loading="lazy">{marker}'
            picture = f'<div class="thumb">{shown}</div>'
        prompt = _prompt_start(row.prompt)
        if row.deleted:
            fate = f"Deleted {_when(row.expired_at)}"
        elif entry is not None and entry.pinned:
            fate = "Pinned, kept until unpinned"
        elif entry is not None:
            fate = f"Expires {_when(row.expires_at)}"
        else:
            fate = f"Expired {_when(row.expired_at or row.expires_at)}"
        whose = ""
        if viewer.everyone:
            caller = f" via {_e(row.caller)}" if row.caller else ""
            whose = (
                f'<p class="small who">{_e(row.user_id)}{caller}</p>'
                f'<p class="small">{_e(row.tool or "unknown tool")}</p>'
            )
        inner = (
            f'{picture}<div class="meta">'
            + (f'<p class="badges">{"".join(badges)}</p>' if badges else "")
            + (f'<p class="prompt">{_e(prompt)}</p>' if prompt else "")
            + whose
            + f'<p class="small">{_e(row.model)}</p><p class="small">Created {_when(row.created_at)}</p>'
            + f'<p class="small">{fate}</p></div>'
        )
        if row.deleted and not viewer.everyone:
            return f'<li class="card">{inner}</li>'
        return f'<li class="card"><a href="{row.handle}">{inner}</a></li>'

    def studio_actions(self, viewer: Viewer, row: ResultRow, entry: StoredMedia) -> str:
        """Links that make something new from a kept result (the admin's studio); none in the gallery."""
        return ""

    def _result_html(
        self,
        viewer: Viewer,
        row: ResultRow,
        entry: StoredMedia | None,
        *,
        usage: PinUsage | None = None,
        refused: bool = False,
    ) -> str:
        what = "Video" if row.kind == "video" else "Image"
        media, actions, info = self.result_view(viewer, row, entry, usage=usage, refused=refused)
        body = (
            self.chrome(viewer)
            + _header(f"{what} {row.handle}", back="./", back_label="All results")
            + f"<main>{media}{actions}{info}</main>"
        )
        return _document(f"{what} {row.handle}", body)

    def result_view(
        self,
        viewer: Viewer,
        row: ResultRow,
        entry: StoredMedia | None,
        *,
        prefix: str = "",
        usage: PinUsage | None = None,
        refused: bool = False,
    ) -> tuple[str, str, str]:
        """A result as its page shows it: the image or video, the actions (download, pin, delete) and the
        details. `prefix` leads from the page to the list of results, for a page elsewhere."""
        what = "Video" if row.kind == "video" else "Image"
        link = prefix + row.handle
        if row.deleted:
            deleted = _when(row.expired_at)
            media = f'<div class="media gone"><span>Deleted {deleted}. The file is gone.</span></div>'
        elif entry is None:
            expired = _when(row.expired_at or row.expires_at)
            media = f'<div class="media gone"><span>Expired {expired}. The file is gone.</span></div>'
        elif row.kind == "video":
            media = (
                f'<div class="media"><video src="{link}/file" controls playsinline preload="metadata">'
                "</video></div>"
            )
        else:
            alt = _e(_prompt_start(row.prompt))
            media = f'<div class="media"><img src="{link}/file" alt="{alt}"></div>'
        actions = ""
        if entry is not None and not row.deleted:
            action = "unpin" if entry.pinned else "pin"
            label = "Unpin" if entry.pinned else "Pin (keep for good)"
            alert = ""
            if refused and usage is not None and not entry.pinned:
                alert = f'<p class="error alert" role="alert">{_e(pin_refusal(usage, entry.disk_bytes))}</p>'
            actions = (
                alert + '<div class="actions">'
                f'<a class="button primary" href="{link}/download">Download</a>'
                f'<form method="post" action="{link}/{action}">{self.form_field(viewer, row.handle)}'
                f'<button type="submit">{label}</button></form>'
                f'<a class="button danger" href="{link}/delete">Delete</a>'
                f"{self.studio_actions(viewer, row, entry)}</div>"
                + ("" if usage is None else pins_html(usage))
            )
        details = [
            ("Prompt", _e(row.prompt) if row.prompt else "(not recorded)"),
            ("Model", _e(row.model)),
            ("Kind", what.lower()),
            ("Size", _e(_size(row))),
        ]
        if row.cost is not None:
            details.append(("Cost", _e(_cost(row.cost))))
        if viewer.everyone:
            details.append(("User", _e(row.user_id)))
            details.append(("Caller", _e(row.caller) if row.caller else "(not recorded)"))
            details.append(("Tool", _e(row.tool) if row.tool else "(not recorded)"))
            if row.chat_id:
                details.append(("Chat", _e(row.chat_id)))
        details.append(("Created", _when(row.created_at)))
        if row.deleted:
            deleted = _when(row.expired_at)
            if viewer.everyone and row.deleted_by:
                deleted += f" by {_e(row.deleted_by)}"
            details.append(("Deleted", deleted))
        elif entry is None:
            details.append(("Expired", _when(row.expired_at or row.expires_at)))
        elif entry.pinned:
            details.append(("Expires", f"never while pinned (without the pin: {_when(row.expires_at)})"))
        else:
            details.append(("Expires", _when(row.expires_at)))
        details.append(("Handle", row.handle))
        info = "<dl>" + "".join(f"<dt>{name}</dt><dd>{value}</dd>" for name, value in details) + "</dl>"
        return media, actions, info


class Gallery(ResultPages):
    """One user's results, behind the personal signed link in the address."""

    def __init__(
        self,
        store: MediaStore,
        links: LinkSigner,
        *,
        thumbs: Thumbnails | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(store, thumbs=thumbs, clock=clock)
        self._links = links

    def routes(self) -> list[Route]:
        base = GALLERY_PATH + "/{token}"
        return [
            Route(base, self.without_slash, methods=["GET"]),
            Route(base + "/", self.index, methods=["GET"]),
            *self.result_routes(base),
            # Anything else under the gallery, also another method, is answered here as a page.
            Route(GALLERY_PATH + "/{rest:path}", self.unknown, methods=_EVERY_METHOD),
        ]

    async def viewer(self, request: Request) -> Viewer | Response:
        token = request.path_params["token"]
        user_id = self._links.gallery_user(token)
        if user_id is None:
            return _forbidden()
        return Viewer(user_id=user_id, token=token, owner=user_id)

    def form_field(self, viewer: Viewer, handle: str) -> str:
        value = self._links.form_token(viewer.token, handle)
        return f'<input type="hidden" name="{FORM_FIELD}" value="{_e(value)}">'

    def form_ok(self, viewer: Viewer, handle: str, value: str) -> bool:
        return self._links.check_form_token(viewer.token, handle, value)

    async def unknown(self, request: Request) -> Response:
        return _not_found()

    async def without_slash(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        return _see_other(request.path_params["token"] + "/")

    async def index(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        params = request.query_params
        kind = _kind_or_none(params.get("kind"))
        before = _handle_or_none(params.get("before"))
        after = None if before else _handle_or_none(params.get("after"))
        try:
            rows = await self._store.find(
                viewer.owner, kind=kind, limit=PAGE_SIZE + 1, before=before, after=after
            )
            usage = await self._store.pin_usage(viewer.owner)
        except DatabaseUnavailable:
            return _unavailable()
        rows, newer, older = page_of(rows, before=before, after=after)
        return _page(self._index_html(viewer, rows, kind, usage, newer=newer, older=older))

    def _index_html(
        self,
        viewer: Viewer,
        rows: list[ResultRow],
        kind: str | None,
        usage: PinUsage,
        *,
        newer: bool,
        older: bool,
    ) -> str:
        filters = "".join(
            f'<a href="./{_query(kind=value)}"{" aria-current=page" if kind == value else ""}>{label}</a>'
            for value, label in ((None, "All"), ("image", "Images"), ("video", "Videos"))
        )
        header = (
            '<header><div class="bar"><h1>Your results</h1>'
            f'<nav class="filters" aria-label="Kind">{filters}</nav></div></header>'
        )
        pager = pager_html(
            newer=_query(kind=kind, after=rows[0].handle) if newer else None,
            older=_query(kind=kind, before=rows[-1].handle) if older else None,
        )
        pins = pins_html(usage)
        return _document("Your results", header + f"<main>{pins}{self.grid(viewer, rows)}{pager}</main>")


# --- helpers ---------------------------------------------------------------------------------------------


def _thumbnail(entry: StoredMedia) -> tuple[bytes, str]:
    data = MediaStore.read(entry)
    small = images.preview(data, max_side=THUMB_SIDE, max_bytes=THUMB_BYTES)
    return (data, entry.mime_type) if small is None else (small.data, small.mime_type)


def page_of[T](
    rows: list[T], *, before: object, after: object, size: int | None = None
) -> tuple[list[T], bool, bool]:
    """One page of a list fetched with `size` (PAGE_SIZE) + 1 rows: the rows, and whether there are newer
    and older ones. `after` (the page before) fetches oldest first; the rows come back newest first either
    way."""
    size = PAGE_SIZE if size is None else size
    if after:
        newer, older = len(rows) > size, True
        rows = rows[-size:]
    else:
        newer, older = before is not None, len(rows) > size
        rows = rows[:size]
    if not rows:
        newer = older = False
    return rows, newer, older


def pins_html(usage: PinUsage) -> str:
    """What pins take against the pin limit, which every user shares; with `usage.own`, also the user's."""
    if usage.own is None:
        text = f"Pinned {megabytes(usage.pinned)} of {megabytes(usage.limit)}, the limit of all users' pins."
    else:
        text = (
            f"Pinned {megabytes(usage.pinned)} of {megabytes(usage.limit)}, a limit all users share "
            f"(yours: {megabytes(usage.own)})."
        )
    if usage.over:
        text = (
            f'{_e(text)} <span class="error">Over the limit: new pins are refused until pinned results are '
            "unpinned or deleted.</span>"
        )
    else:
        text = _e(text)
    return f'<p class="small pins">{text}</p>'


def pager_html(*, newer: str | None, older: str | None) -> str:
    """The links to the newer and the older page (their queries), when there are such pages."""
    if newer is None and older is None:
        return ""
    newer_link = f'<a class="button" href="./{_e(newer)}">Newer</a>' if newer is not None else "<span></span>"
    older_link = f'<a class="button" href="./{_e(older)}">Older</a>' if older is not None else "<span></span>"
    return f'<nav class="pager" aria-label="Pages">{newer_link}{older_link}</nav>'


async def form_body(request: Request) -> dict[str, list[str]] | None:
    """The fields of an urlencoded form body, or None when it is too large or not a form."""
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    try:
        return parse_qs(body.decode("ascii"), max_num_fields=8)
    except ValueError:
        return None


def _kind_or_none(value: str | None) -> Kind | None:
    if value == "image":
        return "image"
    return "video" if value == "video" else None


def _handle_or_none(value: str | None) -> str | None:
    return value if value and _HANDLE.fullmatch(value) else None


def _query(**values: str | None) -> str:
    present = {name: value for name, value in values.items() if value}
    return "?" + urlencode(present) if present else ""


def _prompt_start(prompt: str | None) -> str:
    if not prompt:
        return ""
    prompt = " ".join(prompt.split())
    if len(prompt) <= PROMPT_START_CHARS:
        return prompt
    return prompt[: PROMPT_START_CHARS - 3].rstrip() + "..."


def _when(value: float | None) -> str:
    """A time as HTML, kept on one line."""
    if value is None:
        return ""
    moment = utc(value)
    return f'<time datetime="{moment.isoformat()}">{moment.strftime("%Y-%m-%d %H:%M UTC")}</time>'


def _size(row: ResultRow) -> str:
    size = _bytes(row.size)
    if row.width and row.height:
        return f"{row.width} x {row.height} px, {size}"
    return size


def _bytes(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024 / 1024 / 1024:.2f} GB"


def _cost(cost: Decimal) -> str:
    """The cost as the gateway reported it, without trailing zeros."""
    return f"{cost.normalize():f}"


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def _header(title: str, *, back: str, back_label: str) -> str:
    return (
        f'<header><div class="bar"><a class="back" href="{back}">&larr; {back_label}</a>'
        f"<h1>{_e(title)}</h1></div></header>"
    )


def _document(title: str, body: str) -> str:
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex, nofollow">'
        f"<title>{_e(title)}</title><style>{STYLE}</style></head><body>{body}</body></html>\n"
    )


def _page(document: str, *, status: int = 200) -> Response:
    return HTMLResponse(document, status_code=status, headers=PAGE_HEADERS)


def _notice(status: int, title: str, text: str) -> Response:
    body = f'<main><div class="notice"><h2>{_e(title)}</h2><p>{_e(text)}</p></div></main>'
    return _page(_document(title, body), status=status)


def _forbidden() -> Response:
    return _notice(403, *FORBIDDEN)


def _not_found() -> Response:
    return _notice(404, "Not found", "There is no such result in this gallery.")


def _unavailable() -> Response:
    return _notice(503, "Try again in a minute", "The media server cannot read its database right now.")


def _see_other(location: str) -> Response:
    """A redirect to a relative address, so that it works behind a proxy that serves this under a path."""
    return RedirectResponse(location, status_code=303, headers=COMMON_HEADERS)
