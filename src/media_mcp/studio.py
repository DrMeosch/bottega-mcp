"""The admin's studio: the server's media tools as forms in the browser, under /images/admin/studio/.

The studio is part of the admin pages: it exists only with the admin account, every page needs the admin's
session (`AdminPages.viewer`), and every post its form token and the same site, as the other admin forms.
A form is sent as multipart/form-data, read while it streams within the upload limits (`uploads.py`), and
becomes the same tool call as on REST and MCP: the tool of the registry, its arguments validated by the
tool's own model, run as an ordinary job (`Registry.call`). The call acts for the admin account
(`admin-account:<username>`, as its pins and deletes record it) through the client `studio`, so its result
is the admin's, listed with every other result, in the admin's gallery and in the statistics.

An input image is a kept result the admin picks (any user's) or a file sent with the form, which the call
carries in memory (`Caller.uploads`, named `upload:<field>`): nothing is written but what the tool keeps.
The forms work without a script. With scripts on, the studio's one script (served from this server, its
name carries its hash) adds the mask editor, which paints the region to change over the image and sends it
as the mask file, and checks the size of files before they are sent. Only the studio's pages allow a
script, and only that one (`script-src 'self'`); every other admin page keeps its policy without scripts.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

from . import images
from .admin import (
    ADMIN_HEADERS,
    ADMIN_PATH,
    AdminPages,
    AdminViewer,
    _duration,
    _job_line,
    _job_not_found,
    _redirect,
    _state_badge,
    secured,
)
from .config import Settings
from .db import DatabaseUnavailable
from .errors import STATUS, kind_of
from .gallery import (
    CONTENT_SECURITY_POLICY,
    FORM_FIELD,
    PAGE_SIZE,
    STYLE,
    STYLE_HASH,
    _e,
    _notice,
    _prompt_start,
    _unavailable,
)
from .jobs import ID_PATTERN
from .openwebui import User
from .service import (
    EXTEND_VIDEO,
    MAX_PROMPT_CHARS,
    REMIX_VIDEO,
    UPLOAD_PREFIX,
    Caller,
    LinkSigner,
    capability_models,
)
from .store import ResultRow
from .tools import Registry, Tool
from .uploads import Form, FormLimits, UploadRefused, read_form

logger = logging.getLogger(__name__)

STUDIO_PATH = ADMIN_PATH + "/studio"
# How the rows name the client of a studio call.
STUDIO_CLIENT = "studio"
# How many kept results a form offers to pick from, newest first (a result page opens a form with its own).
PICKS = 12
# How often a job's page reloads itself while the job runs, in seconds.
REFRESH_SECONDS = 3
VIDEO_REFRESH_SECONDS = 5
# How many of the admin's own jobs the studio's first page lists.
RECENT_JOBS = 10

SCRIPT_FILE = Path(__file__).with_name("static") / "studio" / "studio.js"
SCRIPT = SCRIPT_FILE.read_bytes()
# The script's address names its content, so that a browser may keep it for good.
SCRIPT_NAME = f"studio-{hashlib.sha256(SCRIPT).hexdigest()[:16]}.js"

STUDIO_STYLE = """
[hidden]{display:none!important}
.tools{list-style:none;margin:0 0 8px;padding:0;display:grid;gap:12px;
grid-template-columns:repeat(auto-fill,minmax(220px,1fr))}
.tools a{display:flex;flex-direction:column;gap:4px;height:100%;padding:14px 16px;background:var(--card);
border:1px solid var(--line);border-radius:10px;color:inherit;text-decoration:none}
.tools a:hover{border-color:var(--accent)}
.tools strong{color:var(--accent);font-size:16px}
form.studio{display:flex;flex-direction:column;gap:16px;max-width:820px}
fieldset{margin:0;padding:12px 14px 14px;background:var(--card);border:1px solid var(--line);
border-radius:10px;min-width:0;display:flex;flex-direction:column;gap:10px}
legend{padding:0 6px;font-weight:600}
textarea{font:inherit;font-size:16px;color:var(--text);background:var(--bg);border:1px solid var(--line);
border-radius:8px;padding:8px 10px;width:100%;min-height:110px;resize:vertical}
.row{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px 12px}
.picks{list-style:none;margin:0;padding:0;display:grid;gap:8px;
grid-template-columns:repeat(auto-fill,minmax(96px,1fr))}
@media (min-width:600px){.picks{grid-template-columns:repeat(auto-fill,minmax(120px,1fr))}}
.pick{position:relative;display:block;border:2px solid var(--line);border-radius:10px;overflow:hidden;
background:var(--bg);cursor:pointer;color:var(--muted)}
.pick:has(input:checked){border-color:var(--accent);box-shadow:0 0 0 2px var(--accent)}
.pick:has(input:focus-visible){outline:2px solid var(--accent);outline-offset:2px}
.pick input{position:absolute;top:6px;left:6px;width:20px;height:20px;min-height:0;margin:0;
accent-color:var(--accent)}
.pick img{display:block;width:100%;aspect-ratio:1/1;object-fit:cover}
.pick .none{display:flex;align-items:center;justify-content:center;aspect-ratio:1/1;font-size:13px}
.pick .cap{display:block;padding:3px 6px;font-size:11.5px;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis}
details>summary{cursor:pointer;font-weight:600;padding:2px 0}
details[open]>summary{margin-bottom:10px}
input[type=file]{padding:6px;font-size:14px}
.hint{margin:0;font-size:13px;color:var(--muted)}
.problem{color:var(--danger);font-weight:600;margin:0}
.editor{display:flex;flex-direction:column;gap:10px}
.canvas{position:relative;align-self:center;line-height:0;max-width:100%;border-radius:8px;overflow:hidden;
background:#000}
.canvas img{display:block;max-width:100%;max-height:70vh;width:auto;height:auto;image-orientation:none;
user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.canvas canvas{position:absolute;inset:0;width:100%;height:100%;touch-action:none;opacity:.55;
cursor:crosshair}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.toolbar button{flex:1 1 0;min-width:0;padding-left:8px;padding-right:8px}
.toolbar label{flex-direction:row;align-items:center;gap:10px;flex:1 1 100%}
.lead{margin:0 0 14px}
.toolbar input[type=range]{flex:1;padding:0;min-height:38px;border:0;background:none}
button[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
button:disabled{opacity:.5;cursor:default}
.submit{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.state{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;margin:0 0 12px}
.alert{background:var(--card);border:1px solid var(--danger);border-radius:10px;padding:12px 14px;
margin:0 0 16px;color:var(--danger);font-weight:600;overflow-wrap:anywhere}
"""
STUDIO_STYLE_HASH = base64.b64encode(hashlib.sha256(STUDIO_STYLE.encode()).digest()).decode()
# The admin pages' policy, with the studio's style, the images the editor shows from a chosen file (blob:)
# and the studio's script from this server. Nothing else: no inline script, no other origin, no fetch.
STUDIO_CSP = (
    "default-src 'none'; img-src 'self' blob:; media-src 'self'; "
    f"style-src 'sha256-{STYLE_HASH}' 'sha256-{STUDIO_STYLE_HASH}'; script-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
STUDIO_HEADERS = {**ADMIN_HEADERS, "Content-Security-Policy": STUDIO_CSP}
SCRIPT_HEADERS = {
    **ADMIN_HEADERS,
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Cache-Control": "private, max-age=31536000, immutable",
}
# The image files a form takes (the server reads what a file holds, whatever this says).
ACCEPT = ",".join(sorted(set(images.MIME_TYPES.values())))

# Each tool's form: its title, what it does, and its text and file fields.
TITLES = {
    "generate_image": (
        "Generate an image",
        "A new image from a description, optionally after reference images.",
    ),
    "edit_image": ("Edit an image", "Change an image, or only a region of it painted with the mask editor."),
    "generate_video": ("Generate a video", "A short clip from a description, optionally from an image."),
    EXTEND_VIDEO: ("Extend a video", "Continue a video this server made."),
    REMIX_VIDEO: ("Remix a video", "Change a video this server made."),
}
TEXT_FIELDS = {
    "generate_image": ("prompt", "aspect", "quality", "reference_images"),
    "edit_image": ("prompt", "image", "reference_images"),
    "generate_video": ("prompt", "image", "last_frame", "reference_images", "aspect", "seconds"),
    EXTEND_VIDEO: ("prompt", "video"),
    REMIX_VIDEO: ("prompt", "video"),
}
FILE_FIELDS = {
    "generate_image": ("reference_files",),
    "edit_image": ("image_file", "reference_files", "mask_file"),
    "generate_video": ("image_file", "last_frame_file", "reference_files"),
    EXTEND_VIDEO: (),
    REMIX_VIDEO: (),
}
# The file fields that take one file each, and the argument (and upload name) of each.
MASK_FILE = "mask_file"
SINGLE_FILES = {"image_file": "image", "last_frame_file": "last_frame", MASK_FILE: "mask"}
REFERENCE_UPLOAD = "reference-"

Values = dict[str, list[str]]


@dataclass(frozen=True)
class Problem:
    """Why a form was not sent: the HTTP status and the message the page shows."""

    status: int
    message: str


class Studio:
    """The studio of one server: its pages, mounted among the admin pages."""

    def __init__(
        self,
        admin: AdminPages,
        registry: Registry,
        settings: Settings,
        *,
        links: LinkSigner | None = None,
    ) -> None:
        self._admin = admin
        self._registry = registry
        self._settings = settings
        self._links = links
        self._store = admin.store
        self._runner = admin.runner
        admin.attach(self)

    def routes(self) -> list[Route]:
        routes = [
            Route(STUDIO_PATH, self.to_home, methods=["GET"]),
            Route(STUDIO_PATH + "/", self.home, methods=["GET"]),
            Route(STUDIO_PATH + "/jobs/{job_id}", self.job, methods=["GET"]),
            # The admin's own cancel: it leads back to the job's page, here the studio's.
            Route(STUDIO_PATH + "/jobs/{job_id}/cancel", self._admin.cancel_job, methods=["POST"]),
            Route(STUDIO_PATH + "/{tool}", self.form, methods=["GET"]),
            Route(STUDIO_PATH + "/{tool}", self.submit, methods=["POST"]),
        ]
        return [
            # The script sends its own headers: a browser may keep it, but not a refusal.
            Route(STUDIO_PATH + "/static/{name}", self.script, methods=["GET"]),
            *(
                Route(route.path, secured(route.endpoint, STUDIO_HEADERS), methods=route.methods)
                for route in routes
            ),
        ]

    # --- what is offered ---------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        """The media tools this server offers, in the registry's order: the video tools only with their
        models (the registry has them only then)."""
        return [tool for tool in self._registry if tool.name in TITLES]

    def _tool(self, name: str) -> Tool | None:
        return self._registry.get(name) if name in TITLES else None

    def actions_for(self, root: str, row: ResultRow) -> str:
        """The links of a kept result's page into the studio: edit or animate an image, extend or remix a
        video (each when it is offered for it)."""
        offered = {tool.name for tool in self.tools()}
        links: list[tuple[str, str]] = []
        if row.kind == "image":
            if "edit_image" in offered:
                links.append((f"edit_image?image={row.handle}", "Edit in studio"))
            if "generate_video" in offered:
                links.append((f"generate_video?image={row.handle}", "Animate"))
        else:
            for tool, label in ((EXTEND_VIDEO, "Extend"), (REMIX_VIDEO, "Remix")):
                if tool in offered and row.model in capability_models(self._settings, tool):
                    links.append((f"{tool}?video={row.handle}", label))
        return "".join(
            f'<a class="button" href="{root}studio/{target}">{label}</a>' for target, label in links
        )

    # --- pages -------------------------------------------------------------------------------------------

    async def to_home(self, request: Request) -> Response:
        viewer = await self._viewer(request)
        return viewer if isinstance(viewer, Response) else _redirect("studio/")

    async def home(self, request: Request) -> Response:
        viewer = await self._viewer(request)
        if isinstance(viewer, Response):
            return viewer
        try:
            jobs = await self._runner.find(viewer.user_id, limit=RECENT_JOBS)
        except DatabaseUnavailable:
            return _unavailable()
        tiles = "".join(
            f'<li><a href="{tool.name}"><strong>{_e(TITLES[tool.name][0])}</strong>'
            f'<span class="small">{_e(TITLES[tool.name][1])}</span></a></li>'
            for tool in self.tools()
        )
        now = time.time()
        if jobs:
            listing = (
                '<ul class="rows">' + "".join(_job_line(job, now, prefix="jobs/") for job in jobs) + "</ul>"
            )
        else:
            listing = '<p class="empty">Nothing made in the studio yet.</p>'
        mine = [
            f'<a href="{viewer.root}results/?user={_e(quote(viewer.user_id, safe=""))}">'
            "in the results list</a>"
        ]
        if self._links is not None:
            token = self._links.gallery_url(viewer.user_id)[0].rstrip("/").rsplit("/", 1)[1]
            mine.append(f'<a href="{viewer.root}../gallery/{_e(token)}/">in your gallery</a>')
        body = (
            self._admin.chrome(viewer)
            + '<header><div class="bar"><h1>Studio</h1></div></header><main>'
            + f'<ul class="tools">{tiles}</ul>'
            + '<p class="small">Each request runs as a job of the admin account '
            + f"({_e(viewer.user_id)}); its result is kept like any other: find it "
            + " and ".join(mine)
            + ".</p>"
            + f"<h2>Your latest requests</h2>{listing}</main>"
        )
        return _studio_page("Studio - media-mcp admin", body)

    async def form(self, request: Request) -> Response:
        viewer = await self._viewer(request)
        if isinstance(viewer, Response):
            return viewer
        tool = self._tool(request.path_params["tool"])
        if tool is None:
            return _notice(404, "Not found", "There is no such page.")
        values: Values = {
            name: [value] for name, value in request.query_params.items() if name in ("image", "video")
        }
        return await self._form_page(viewer, tool, values)

    async def submit(self, request: Request) -> Response:
        refused = await self._admin.refused_post(request)
        if refused is not None:
            return refused
        viewer = await self._viewer(request)
        if isinstance(viewer, Response):
            return viewer
        tool = self._tool(request.path_params["tool"])
        if tool is None:
            return _notice(404, "Not found", "There is no such page.")
        limits = FormLimits(
            text=TEXT_FIELDS[tool.name],
            file_fields=FILE_FIELDS[tool.name],
            file_bytes=self._settings.max_image_bytes,
            files=self._settings.max_input_images,
            single=tuple(name for name in FILE_FIELDS[tool.name] if name in SINGLE_FILES),
            uncounted=tuple(name for name in FILE_FIELDS[tool.name] if name == MASK_FILE),
        )
        try:
            form = await read_form(
                request,
                limits,
                token_field=FORM_FIELD,
                token_ok=lambda value: bool(value) and self._admin.form_ok(viewer, "", value),
            )
        except UploadRefused as exc:
            if exc.status == 403:
                logger.warning("studio: refused a %s form without the session's token", tool.name)
                return self._admin.form_refused(viewer)
            logger.info("studio: refused a %s form: %s", tool.name, exc.message)
            return await self._form_page(viewer, tool, {}, Problem(exc.status, exc.message))
        values = form.fields
        arguments, uploads = _arguments(tool, form)
        caller = Caller(
            user=User(viewer.user_id, "admin"),
            client=STUDIO_CLIENT,
            uploads=uploads,
            any_result=True,
        )
        try:
            validated = tool.validate({**arguments, "background": True})
        except ValidationError as exc:
            return await self._form_page(viewer, tool, values, Problem(400, _validation_text(exc)))
        try:
            answer = await self._registry.call(tool, caller, validated, STUDIO_CLIENT)
        except ToolError as exc:
            status = STATUS[kind_of(exc)]
            logger.info("studio tool=%s status=%d", tool.name, status)
            return await self._form_page(viewer, tool, values, Problem(status, str(exc)))
        except Exception:
            logger.exception("studio tool=%s failed with an unexpected error", tool.name)
            return await self._form_page(
                viewer, tool, values, Problem(500, "The request failed unexpectedly.")
            )
        job_id = (answer.job or {}).get("job_id")
        if not isinstance(job_id, str) or not ID_PATTERN.fullmatch(job_id):
            logger.error("studio tool=%s answered without a job", tool.name)
            return await self._form_page(
                viewer, tool, values, Problem(500, "The request failed unexpectedly.")
            )
        logger.info("studio tool=%s job=%s started", tool.name, job_id[:12])
        return _redirect(f"jobs/{job_id}")

    async def job(self, request: Request) -> Response:
        viewer = await self._viewer(request)
        if isinstance(viewer, Response):
            return viewer
        job_id = request.path_params["job_id"]
        if not ID_PATTERN.fullmatch(job_id):
            return _job_not_found()
        try:
            job = await self._runner.get(None, job_id)
            row = await self._store.row(None, job.result_handle) if job and job.result_handle else None
        except DatabaseUnavailable:
            return _unavailable()
        if job is None:
            return _job_not_found()
        title = TITLES.get(job.tool, (job.tool, ""))[0]
        prompt = job.arguments.get("prompt") if isinstance(job.arguments.get("prompt"), str) else None
        state = (
            f'<div class="state">{_state_badge(job.state)}<span class="small">{_e(job.tool)}</span>'
            f'<span class="small">{_duration(job, time.time())}</span>'
            f'<a class="small" href="../../jobs/{job.id}">Job details</a></div>'
        )
        parts = [state]
        if prompt:
            parts.append(f'<p class="prompt">{_e(_prompt_start(prompt))}</p>')
        refresh = None
        if job.state == "running":
            refresh = (
                VIDEO_REFRESH_SECONDS if job.tool not in ("generate_image", "edit_image") else REFRESH_SECONDS
            )
            parts.append(
                '<p class="hint" role="status">Working on it. This page reloads every '
                f"{refresh} seconds until "
                "the result is ready; you can leave it and come back later.</p>"
                f'<div class="actions"><form method="post" action="{job.id}/cancel">'
                f'{self._admin.form_field(viewer, "")}<button class="danger" type="submit">Cancel</button>'
                "</form></div>"
            )
        elif job.state == "failed":
            parts.append(f'<p class="alert" role="alert">{_e(job.error or "The request failed.")}</p>')
            parts.append(
                f'<div class="actions"><a class="button primary" href="../{_e(job.tool)}">Try again</a></div>'
            )
        elif job.state == "cancelled":
            parts.append('<p class="hint">The request was cancelled.</p>')
        elif row is not None:
            entry = self._store.owned(None, row.handle)
            media, actions, info = self._admin.result_view(viewer, row, entry, prefix="../../results/")
            parts.append(media + actions + info)
        else:
            parts.append('<p class="hint">The result is no longer kept.</p>')
        body = (
            self._admin.chrome(viewer)
            + f'<header><div class="bar"><a class="back" href="../">&larr; Studio</a><h1>{_e(title)}</h1>'
            + "</div></header>"
            + "<main>"
            + "".join(parts)
            + "</main>"
        )
        return _studio_page(f"{title} - media-mcp studio", body, refresh=refresh)

    async def script(self, request: Request) -> Response:
        viewer = await self._viewer(request)
        if isinstance(viewer, Response):
            viewer.headers.update(STUDIO_HEADERS)
            return viewer
        if request.path_params["name"] != SCRIPT_NAME:
            response = _notice(404, "Not found", "There is no such file.")
            response.headers.update(STUDIO_HEADERS)
            return response
        return Response(SCRIPT, media_type="text/javascript; charset=utf-8", headers=SCRIPT_HEADERS)

    # --- the forms ---------------------------------------------------------------------------------------

    async def _viewer(self, request: Request) -> AdminViewer | Response:
        viewer = await self._admin.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        if not isinstance(viewer, AdminViewer):  # pragma: no cover - the admin pages make only these
            return self._admin.form_refused(viewer)
        return viewer

    async def _picks(
        self, kind: str, chosen: Iterable[str], models: tuple[str, ...] | None = None
    ) -> list[ResultRow]:
        """The kept results of `kind` a form offers: the chosen ones, then the newest of every user's."""
        rows = await self._store.find(None, kind=kind, limit=PAGE_SIZE)  # type: ignore[arg-type]
        wanted = [handle for handle in dict.fromkeys(chosen) if handle not in {row.handle for row in rows}]
        extra = [
            row for handle in wanted if (row := await self._store.row(None, handle)) and row.kind == kind
        ]
        now = time.time()
        kept = [
            row
            for row in [*extra, *rows]
            if not row.deleted
            and not row.lapsed(now)
            and self._store.owned(None, row.handle) is not None
            and (models is None or row.model in models)
        ]
        return kept[: max(PICKS, len(extra))]

    async def _form_page(
        self, viewer: AdminViewer, tool: Tool, values: Values, problem: Problem | None = None
    ) -> Response:
        properties = tool.input_schema.get("properties", {})
        chosen = [
            *values.get("image", []),
            *values.get("last_frame", []),
            *values.get("reference_images", []),
        ]
        try:
            if tool.name in (EXTEND_VIDEO, REMIX_VIDEO):
                videos = await self._picks(
                    "video", values.get("video", []), capability_models(self._settings, tool.name)
                )
                image_rows: list[ResultRow] = []
            else:
                videos = []
                image_rows = await self._picks("image", chosen)
        except DatabaseUnavailable:
            return _unavailable()
        root = viewer.root
        fields: list[str] = []
        if tool.name == "generate_image":
            fields.append(_prompt_field(values, "What the new image shows, in detail"))
            fields.append(
                '<div class="row">'
                + _choice("Aspect", "aspect", values, _enum(properties, "aspect"), "Default (1:1)")
                + _choice("Quality", "quality", values, _enum(properties, "quality"), "Standard")
                + "</div>"
            )
            fields.append(
                self._references(root, image_rows, values, "Optional images to take style or content from")
            )
        elif tool.name == "edit_image":
            fields.append(
                _image_input(
                    root, image_rows, values, name="image", legend="Image to edit", required=True, source=True
                )
            )
            if self._settings.mask_model:
                fields.append(_mask_field())
            fields.append(_prompt_field(values, "The change to make"))
            fields.append(
                self._references(root, image_rows, values, "Optional other images to combine with it")
            )
        elif tool.name == "generate_video":
            fields.append(_prompt_field(values, "What happens in the clip, in detail"))
            fields.append(
                _image_input(root, image_rows, values, name="image", legend="Starting frame (optional)")
            )
            if "last_frame" in properties:
                fields.append(
                    _image_input(
                        root,
                        image_rows,
                        values,
                        name="last_frame",
                        legend="Last frame (optional, with a starting frame)",
                    )
                )
            if "reference_images" in properties:
                limit = self._settings.video_max_reference_images
                fields.append(
                    self._references(
                        root,
                        image_rows,
                        values,
                        "Images of a character, object or product the clip shows "
                        f"(at most {limit}, not with frames)",
                    )
                )
            seconds = _bounds(properties, "seconds")
            fields.append(
                '<div class="row">'
                + _choice("Aspect", "aspect", values, _enum(properties, "aspect"), "Model default")
                + _number("Seconds", "seconds", values, seconds, "Model default")
                + "</div>"
            )
        else:
            fields.append(_video_input(root, videos, values, tool.name))
            fields.append(
                _prompt_field(
                    values,
                    "What happens next, in detail"
                    if tool.name == EXTEND_VIDEO
                    else "The change to make, in detail",
                )
            )
        title, blurb = TITLES[tool.name]
        alert = f'<p class="alert" role="alert">{_e(problem.message)}</p>' if problem else ""
        form = (
            f'<form class="studio" method="post" action="{tool.name}" enctype="multipart/form-data" '
            f'data-studio data-max-bytes="{self._settings.max_image_bytes}" '
            f'data-max-files="{self._settings.max_input_images}">'
            # The token is the first field, so that a post without it is refused before any file is read.
            + self._admin.form_field(viewer, "")
            + "".join(fields)
            + '<p class="problem" role="alert" data-problem hidden></p>'
            + '<div class="submit"><button class="primary" type="submit" data-submit>Start</button>'
            + f'<span class="hint">At most {self._settings.max_input_images} images of at most '
            + f"{self._settings.max_image_bytes / 1024 / 1024:g} MB each.</span></div></form>"
        )
        body = (
            self._admin.chrome(viewer)
            + '<header><div class="bar"><a class="back" href="./">&larr; Studio</a>'
            + f"<h1>{_e(title)}</h1></div></header>"
            + f'<main>{alert}<p class="small lead">{_e(blurb)}</p>{form}</main>'
        )
        return _studio_page(
            f"{title} - media-mcp studio",
            body,
            status=problem.status if problem else 200,
            script=f"{root}studio/static/{SCRIPT_NAME}",
        )

    def _references(self, root: str, rows: list[ResultRow], values: Values, hint: str) -> str:
        chosen = set(values.get("reference_images", []))
        picks = "".join(
            _pick(root, row, "reference_images", "checkbox", row.handle in chosen) for row in rows
        )
        listing = (
            f'<ul class="picks">{picks}</ul>' if picks else '<p class="hint">No kept images to pick.</p>'
        )
        return (
            f"<details{' open' if chosen else ''}><summary>Reference images</summary>"
            f'<fieldset><legend>Reference images</legend><p class="hint">{_e(hint)}</p>{listing}'
            '<label>Or upload images<input type="file" name="reference_files" '
            f'accept="{ACCEPT}" multiple></label>'
            "</fieldset></details>"
        )


# --- the arguments of a form -------------------------------------------------------------------------------


def _arguments(tool: Tool, form: Form) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The tool's arguments from a form, and the files they name (`upload:<name>`). An uploaded file stands
    before a picked result for the same input."""
    uploads: dict[str, bytes] = {}
    arguments: dict[str, Any] = {}
    for name in TEXT_FIELDS[tool.name]:
        if name == "reference_images":
            continue
        value = form.text(name)
        if value:
            arguments[name] = value
    for field_name, argument in SINGLE_FILES.items():
        files = form.files.get(field_name)
        if files and field_name in FILE_FIELDS[tool.name]:
            uploads[UPLOAD_PREFIX + argument] = files[0]
            arguments[argument] = UPLOAD_PREFIX + argument
    references = form.texts("reference_images")
    for index, data in enumerate(form.files.get("reference_files", []), 1):
        name = f"{UPLOAD_PREFIX}{REFERENCE_UPLOAD}{index}"
        uploads[name] = data
        references.append(name)
    if references:
        arguments["reference_images"] = references
    return arguments, uploads


def _validation_text(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "The form is not valid."
    first = errors[0]
    where = ".".join(str(part) for part in first.get("loc", ()) if not isinstance(part, int))
    return f"{where}: {first.get('msg', 'invalid')}" if where else str(first.get("msg", "invalid"))


def _enum(properties: dict[str, Any], name: str) -> list[str]:
    """The values the tool's schema allows for an argument (a Literal)."""
    schema = properties.get(name, {})
    for option in [schema, *schema.get("anyOf", [])]:
        if isinstance(option.get("enum"), list):
            return [str(value) for value in option["enum"]]
    return []


def _bounds(properties: dict[str, Any], name: str) -> tuple[int | None, int | None]:
    schema = properties.get(name, {})
    for option in [schema, *schema.get("anyOf", [])]:
        if option.get("type") == "integer":
            return option.get("minimum"), option.get("maximum")
    return None, None


# --- HTML ------------------------------------------------------------------------------------------------


def _first(values: Values, name: str) -> str:
    found = values.get(name)
    return found[0] if found else ""


def _prompt_field(values: Values, hint: str) -> str:
    return (
        f'<label>Prompt<textarea name="prompt" required maxlength="{MAX_PROMPT_CHARS}" rows="4" '
        f'placeholder="{_e(hint)}">{_e(_first(values, "prompt"))}</textarea></label>'
    )


def _choice(label: str, name: str, values: Values, options: list[str], default: str) -> str:
    current = _first(values, name)
    choices = f'<option value="">{_e(default)}</option>' + "".join(
        f'<option value="{_e(option)}"{" selected" if option == current else ""}>{_e(option)}</option>'
        for option in options
    )
    return f'<label>{label}<select name="{name}">{choices}</select></label>'


def _number(
    label: str, name: str, values: Values, bounds: tuple[int | None, int | None], placeholder: str
) -> str:
    low, high = bounds
    limits = (f' min="{low}"' if low is not None else "") + (f' max="{high}"' if high is not None else "")
    current = _first(values, name)
    shown = f' value="{_e(current)}"' if current else ""
    return (
        f'<label>{label}<input type="number" name="{name}" inputmode="numeric"{limits}{shown} '
        f'placeholder="{_e(placeholder)}"></label>'
    )


def _thumb(root: str, row: ResultRow) -> str:
    return f'<img src="{root}results/{row.handle}/thumb" alt="" loading="lazy">'


def _pick(root: str, row: ResultRow, name: str, kind: str, checked: bool, *, source: bool = False) -> str:
    caption = _prompt_start(row.prompt) or row.handle
    full = f' data-source="{root}results/{row.handle}/file"' if source else ""
    return (
        f'<li><label class="pick" title="{_e(caption)}"><input type="{kind}" name="{name}" '
        f'value="{row.handle}"{full}{" checked" if checked else ""}>{_thumb(root, row)}'
        f'<span class="cap">{_e(caption)}</span></label></li>'
    )


def _image_input(
    root: str,
    rows: list[ResultRow],
    values: Values,
    *,
    name: str,
    legend: str,
    required: bool = False,
    source: bool = False,
) -> str:
    """An image input: a kept result to pick, or a file to upload (which stands before the pick)."""
    current = _first(values, name)
    none = ""
    if not required:
        none = (
            f'<li><label class="pick"><input type="radio" name="{name}" value=""'
            f"{'' if current else ' checked'}>"
            '<span class="none">None</span><span class="cap">No image</span></label></li>'
        )
    picks = none + "".join(
        _pick(root, row, name, "radio", row.handle == current, source=source) for row in rows
    )
    listing = f'<ul class="picks">{picks}</ul>' if rows or none else ""
    empty = "" if rows else '<p class="hint">No kept images to pick: upload one.</p>'
    fieldset = (
        f'<fieldset data-image-input="{name}"><legend>{_e(legend)}</legend>{listing}{empty}'
        f'<label>Or upload an image<input type="file" name="{name}_file" accept="{ACCEPT}"></label>'
        '<p class="hint">An uploaded image is used instead of a picked one.</p></fieldset>'
    )
    if required or current:
        return fieldset
    return f"<details><summary>{_e(legend)}</summary>{fieldset}</details>"


def _video_input(root: str, rows: list[ResultRow], values: Values, tool: str) -> str:
    current = _first(values, "video")
    if not rows:
        what = "extended" if tool == EXTEND_VIDEO else "remixed"
        return (
            '<fieldset><legend>Video</legend><p class="hint">No kept video that can be '
            f"{what}: make one with Generate a video first.</p></fieldset>"
        )
    checked = current or rows[0].handle
    picks = "".join(_pick(root, row, "video", "radio", row.handle == checked) for row in rows)
    return f'<fieldset><legend>Video</legend><ul class="picks">{picks}</ul></fieldset>'


def _mask_field() -> str:
    """The region to change: painted with the editor (with scripts on) or uploaded as a mask image."""
    return (
        "<fieldset data-mask><legend>Region to change (optional)</legend>"
        '<div class="editor" data-editor hidden role="group" aria-label="Mask editor">'
        '<p class="hint">Paint over the part of the image to change; the rest stays as it is. '
        "Leave it empty to edit the whole image.</p>"
        '<div class="canvas"><img alt="The image to edit" data-editor-image>'
        '<canvas data-editor-canvas aria-label="Paint the region to change" role="img"></canvas></div>'
        '<div class="toolbar">'
        '<button type="button" data-tool="brush" aria-pressed="true">Brush</button>'
        '<button type="button" data-tool="eraser" aria-pressed="false">Eraser</button>'
        '<button type="button" data-editor-undo disabled>Undo</button>'
        '<button type="button" data-editor-clear disabled>Clear</button>'
        '<label>Size<input type="range" min="4" max="160" value="40" data-editor-size></label></div></div>'
        '<p class="hint" data-editor-wait hidden>Pick or upload the image to paint on it.</p>'
        '<label data-mask-file>Or upload a mask image<input type="file" name="mask_file" accept="'
        f'{ACCEPT}"></label>'
        '<p class="hint" data-mask-file-hint>White (or transparent) pixels of the mask mark the region to '
        "change.</p></fieldset>"
    )


def _studio_document(title: str, body: str, *, refresh: int | None = None, script: str | None = None) -> str:
    head = ""
    if refresh is not None:
        head += f'<meta http-equiv="refresh" content="{refresh}">'
    if script is not None:
        head += f'<script src="{_e(script)}" defer></script>'
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex, nofollow">'
        f"<title>{_e(title)}</title><style>{STYLE}</style><style>{STUDIO_STYLE}</style>{head}</head>"
        f"<body>{body}</body></html>\n"
    )


def _studio_page(
    title: str, body: str, *, status: int = 200, refresh: int | None = None, script: str | None = None
) -> Response:
    return HTMLResponse(
        _studio_document(title, body, refresh=refresh, script=script),
        status_code=status,
        headers=STUDIO_HEADERS,
    )


__all__ = ["STUDIO_CLIENT", "STUDIO_CSP", "STUDIO_PATH", "Studio"]
