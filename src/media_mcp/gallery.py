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

import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from . import images, pages, videos
from .db import DatabaseUnavailable
from .links import GALLERY_PATH, LinkSigner
from .pages import (
    COMMON_HEADERS,
    EVERY_METHOD,
    FORM_FIELD,
    IMAGE_ICON,
    PLAY_MARKER,
    RESULT_HANDLE,
    VIDEO_ICON,
    document,
    esc,
    form_body,
    handle_or_none,
    kind_or_none,
    moment,
    notice_page,
    page_header,
    page_of,
    page_response,
    pager_html,
    pins_html,
    plain_cost,
    prompt_start,
    query,
    unavailable_page,
)
from .serving import ranged
from .store import MediaStore, PinLimitError, PinUsage, ResultRow, StoredMedia, pin_refusal

logger = logging.getLogger(__name__)

# Thumbnails: the longest side and the most bytes of the small copy of an image, how many are kept in
# memory, and how many are made at once.
THUMB_SIDE = 480
THUMB_BYTES = 96 * 1024
THUMB_CACHE_ENTRIES = 256
THUMB_WORKERS = 2

_ACTIONS = ("pin", "unpin")
# The query of a result page after its pin was refused for the pin limit: the page says why.
PIN_REFUSED = "refused=pin"


# A thumbnail never changes for its handle.
THUMB_HEADERS = {**COMMON_HEADERS, "Cache-Control": "private, max-age=86400, immutable"}


# What a video without a poster frame shows instead, served as an image of its own: the outline of a
# screen, with room around it so that it looks like the other placeholder icons when it fills a thumbnail.
VIDEO_FALLBACK = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-26 -26 76 76" fill="none" stroke="#8a929c" '
    b'stroke-width="1.6" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="14" rx="2.5"/></svg>'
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
                return unavailable_page()
        refused = request.url.query == PIN_REFUSED
        return page_response(self._result_html(viewer, row, entry, usage=usage, refused=refused))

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
        whose = f" of {esc(found.user_id)}" if viewer.everyone else ""
        body = (
            self.chrome(viewer)
            + page_header(f"Delete this {what}?", back=f"../{handle}", back_label="Back")
            + '<main><div class="notice confirm">'
            + preview
            + f"<p>The {what} {handle}{whose} is deleted for good: its file and its prompt are removed and "
            "its links stop working. It stays listed in the gallery as deleted.</p>"
            + '<div class="actions">'
            + f'<form method="post" action="delete">{self.form_field(viewer, handle)}'
            + '<button class="danger solid" type="submit">Delete</button></form>'
            + f'<a class="button" href="../{handle}">Cancel</a></div></div></main>'
        )
        return page_response(document(f"Delete {handle}", body))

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
            return unavailable_page()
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
            return unavailable_page()
        self._thumbs.forget(handle)
        if entry is None:
            return _not_found()
        return _see_other("../")

    async def _checked_form(self, request: Request, viewer: Viewer, handle: str) -> Response | None:
        """None when the form carries the right token for this viewer and result; else the refusal."""
        if not RESULT_HANDLE.fullmatch(handle):
            return _not_found()
        body = await form_body(request)
        value = (body or {}).get(FORM_FIELD, [""])[0]
        if not value or not self.form_ok(viewer, handle, value):
            return self.form_refused(viewer)
        return None

    # --- lookups ---------------------------------------------------------------------------------------

    async def _row(self, viewer: Viewer, handle: str) -> ResultRow | Response:
        if not RESULT_HANDLE.fullmatch(handle):
            return _not_found()
        try:
            row = await self._store.row(viewer.owner, handle)
        except DatabaseUnavailable:
            return unavailable_page()
        return _not_found() if row is None else row

    async def _entry(self, viewer: Viewer, handle: str) -> StoredMedia | Response:
        """The kept result `handle` of the viewer; else the 404 answer."""
        if not RESULT_HANDLE.fullmatch(handle):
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
        prompt = prompt_start(row.prompt)
        if row.deleted:
            fate = f"Deleted {moment(row.expired_at)}"
        elif entry is not None and entry.pinned:
            fate = "Pinned, kept until unpinned"
        elif entry is not None:
            fate = f"Expires {moment(row.expires_at)}"
        else:
            fate = f"Expired {moment(row.expired_at or row.expires_at)}"
        whose = ""
        if viewer.everyone:
            caller = f" via {esc(row.caller)}" if row.caller else ""
            whose = (
                f'<p class="small who">{esc(row.user_id)}{caller}</p>'
                f'<p class="small">{esc(row.tool or "unknown tool")}</p>'
            )
        inner = (
            f'{picture}<div class="meta">'
            + (f'<p class="badges">{"".join(badges)}</p>' if badges else "")
            + (f'<p class="prompt">{esc(prompt)}</p>' if prompt else "")
            + whose
            + f'<p class="small">{esc(row.model)}</p><p class="small">Created {moment(row.created_at)}</p>'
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
            + page_header(f"{what} {row.handle}", back="./", back_label="All results")
            + f"<main>{media}{actions}{info}</main>"
        )
        return document(f"{what} {row.handle}", body)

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
            deleted = moment(row.expired_at)
            media = f'<div class="media gone"><span>Deleted {deleted}. The file is gone.</span></div>'
        elif entry is None:
            expired = moment(row.expired_at or row.expires_at)
            media = f'<div class="media gone"><span>Expired {expired}. The file is gone.</span></div>'
        elif row.kind == "video":
            media = (
                f'<div class="media"><video src="{link}/file" controls playsinline preload="metadata">'
                "</video></div>"
            )
        else:
            alt = esc(prompt_start(row.prompt))
            media = f'<div class="media"><img src="{link}/file" alt="{alt}"></div>'
        actions = ""
        if entry is not None and not row.deleted:
            action = "unpin" if entry.pinned else "pin"
            label = "Unpin" if entry.pinned else "Pin (keep for good)"
            alert = ""
            if refused and usage is not None and not entry.pinned:
                alert = f'<p class="error alert" role="alert">{esc(pin_refusal(usage, entry.disk_bytes))}</p>'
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
            ("Prompt", esc(row.prompt) if row.prompt else "(not recorded)"),
            ("Model", esc(row.model)),
            ("Kind", what.lower()),
            ("Size", esc(_size(row))),
        ]
        if row.cost is not None:
            details.append(("Cost", esc(plain_cost(row.cost))))
        if viewer.everyone:
            details.append(("User", esc(row.user_id)))
            details.append(("Caller", esc(row.caller) if row.caller else "(not recorded)"))
            details.append(("Tool", esc(row.tool) if row.tool else "(not recorded)"))
            if row.chat_id:
                details.append(("Chat", esc(row.chat_id)))
        details.append(("Created", moment(row.created_at)))
        if row.deleted:
            deleted = moment(row.expired_at)
            if viewer.everyone and row.deleted_by:
                deleted += f" by {esc(row.deleted_by)}"
            details.append(("Deleted", deleted))
        elif entry is None:
            details.append(("Expired", moment(row.expired_at or row.expires_at)))
        elif entry.pinned:
            details.append(("Expires", f"never while pinned (without the pin: {moment(row.expires_at)})"))
        else:
            details.append(("Expires", moment(row.expires_at)))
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
            Route(GALLERY_PATH + "/{rest:path}", self.unknown, methods=EVERY_METHOD),
        ]

    async def viewer(self, request: Request) -> Viewer | Response:
        token = request.path_params["token"]
        user_id = self._links.gallery_user(token)
        if user_id is None:
            return _forbidden()
        return Viewer(user_id=user_id, token=token, owner=user_id)

    def form_field(self, viewer: Viewer, handle: str) -> str:
        value = self._links.form_token(viewer.token, handle)
        return f'<input type="hidden" name="{FORM_FIELD}" value="{esc(value)}">'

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
        kind = kind_or_none(params.get("kind"))
        before = handle_or_none(params.get("before"))
        after = None if before else handle_or_none(params.get("after"))
        try:
            rows = await self._store.find(
                viewer.owner, kind=kind, limit=pages.PAGE_SIZE + 1, before=before, after=after
            )
            usage = await self._store.pin_usage(viewer.owner)
        except DatabaseUnavailable:
            return unavailable_page()
        rows, newer, older = page_of(rows, before=before, after=after)
        return page_response(self._index_html(viewer, rows, kind, usage, newer=newer, older=older))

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
            f'<a href="./{query(kind=value)}"{" aria-current=page" if kind == value else ""}>{label}</a>'
            for value, label in ((None, "All"), ("image", "Images"), ("video", "Videos"))
        )
        header = (
            '<header><div class="bar"><h1>Your results</h1>'
            f'<nav class="filters" aria-label="Kind">{filters}</nav></div></header>'
        )
        pager = pager_html(
            newer=query(kind=kind, after=rows[0].handle) if newer else None,
            older=query(kind=kind, before=rows[-1].handle) if older else None,
        )
        pins = pins_html(usage)
        return document("Your results", header + f"<main>{pins}{self.grid(viewer, rows)}{pager}</main>")


# --- helpers ---------------------------------------------------------------------------------------------


def _thumbnail(entry: StoredMedia) -> tuple[bytes, str]:
    data = MediaStore.read(entry)
    small = images.preview(data, max_side=THUMB_SIDE, max_bytes=THUMB_BYTES)
    return (data, entry.mime_type) if small is None else (small.data, small.mime_type)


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


def _forbidden() -> Response:
    return notice_page(403, *FORBIDDEN)


def _not_found() -> Response:
    return notice_page(404, "Not found", "There is no such result in this gallery.")


def _see_other(location: str) -> Response:
    """A redirect to a relative address, so that it works behind a proxy that serves this under a path."""
    return RedirectResponse(location, status_code=303, headers=COMMON_HEADERS)
