"""The admin pages: every user's results, jobs and spend, for the admin account, under /images/admin/.

They live under the same private prefix as the download links and the gallery, so that a reverse proxy that
forwards /images/ serves them and nothing new becomes reachable. Without the admin account configured, every
address under /images/admin/ answers 404, as an unknown download link does.

The pages are rendered on the server like the gallery's, and share its result pages (`gallery.ResultPages`,
with every user's results in scope): no script, nothing from another origin, a strict
Content-Security-Policy, never cached, every stored text escaped. Every page but the sign-in form needs the
session of a sign-in (`admin_auth`); every post needs the form token of the session (or of the sign-in form)
and is refused when it comes from another site. An admin session grants nothing on REST or MCP, and the admin
routes take no gallery link.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import gallery
from .admin_auth import (
    SESSION_COOKIE,
    SIGN_IN_COOKIE,
    SIGN_IN_DELAY_SECONDS,
    SIGN_IN_FORM_SECONDS,
    AdminAccount,
    AdminSession,
    SignInBusy,
    SignInLimited,
    client_of,
    cross_site,
)
from .db import DatabaseUnavailable
from .gallery import (
    _EVERY_METHOD,
    _HANDLE,
    FORM_FIELD,
    PAGE_HEADERS,
    ResultPages,
    Thumbnails,
    Viewer,
    _cost,
    _document,
    _e,
    _handle_or_none,
    _header,
    _kind_or_none,
    _notice,
    _page,
    _prompt_start,
    _query,
    _unavailable,
    _when,
    form_body,
    page_of,
    pager_html,
    pins_html,
)
from .jobs import FINISHED, ID_PATTERN, Job, JobRunner
from .metrics import Metrics
from .stats import DIMENSIONS, PERIODS, UNITS, Breakdown, Dimension, Figures, Statistics, Unit
from .store import MediaStore, ResultRow, StoredMedia

if TYPE_CHECKING:
    from .studio import Studio

logger = logging.getLogger(__name__)

ADMIN_PATH = "/images/admin"
# The headers of every admin response: never cached, never framed, no referrer, and for a page the policy
# of the gallery's pages (no script, nothing from another origin).
ADMIN_HEADERS = {**PAGE_HEADERS, "Cache-Control": "no-store"}
TOOLS = ("generate_image", "edit_image", "generate_video", "extend_video", "remix_video")
STATES = ("running", "succeeded", "failed", "cancelled")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FILTER_TEXT = 200
# The longest arguments a job page shows, in characters of JSON.
MAX_ARGUMENT_CHARS = 20_000


@dataclass(frozen=True)
class AdminViewer(Viewer):
    """The admin, signed in: every user's results in scope. `root` is the address of /images/admin/ relative
    to the page, for the links every page carries."""

    root: str = "./"
    session: AdminSession | None = None


# --- the arguments of a job, without secrets or data ------------------------------------------------------

# An argument whose name says it holds a secret is not shown.
_SECRET_NAME = re.compile(
    r"token|secret|password|passwd|authorization|cookie|jwt|credential|api[_-]?key|^key$", re.I
)
# Free text that holds a token-shaped secret is shown without it: a bearer token, a JWT, an API key. The value
# must look like a token (at least 16 characters with a digit), so ordinary words stay as they are.
_SECRET_TEXT = re.compile(
    r"\b(?i:bearer)\s+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{16,}"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"
    r"|\bsk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{16,}"
)
_DATA_URL = re.compile(r"data:[^,\s]{0,100},", re.I)
_ENCODED = re.compile(r"[A-Za-z0-9+/=_-]{64,}")
REMOVED = "[removed]"


def shown_arguments(value: Any) -> Any:
    """A job's arguments as the admin pages show them: any token, key, secret or authorization value removed,
    and any image bytes (a data URL, base64 text) replaced by a marker of their size."""
    if isinstance(value, dict):
        return {
            str(name): REMOVED
            if _SECRET_NAME.search(str(name))
            else (_shown_prompt(item) if name == "prompt" else shown_arguments(item))
            for name, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [shown_arguments(item) for item in value]
    if isinstance(value, str):
        return _shown_text(value)
    return value


def _shown_prompt(value: Any) -> Any:
    return value if isinstance(value, str) and not _DATA_URL.match(value) else shown_arguments(value)


def _shown_text(text: str) -> str:
    if _DATA_URL.match(text):
        return f"[data URL of {len(text)} characters removed]"
    if _ENCODED.fullmatch(text):
        return f"[{len(text)} characters of encoded data removed]"
    text = _SECRET_TEXT.sub(REMOVED, text)
    return _ENCODED.sub(lambda match: f"[{len(match.group(0))} characters of encoded data removed]", text)


# --- the pages -------------------------------------------------------------------------------------------


def secured(
    endpoint: Callable[[Request], Awaitable[Response]], headers: dict[str, str] = ADMIN_HEADERS
) -> Callable[[Request], Awaitable[Response]]:
    """The endpoint with the admin headers (or `headers`) on every answer it gives, a file or a redirect
    too."""

    @functools.wraps(endpoint)
    async def wrapped(request: Request) -> Response:
        response = await endpoint(request)
        response.headers.update(headers)
        return response

    return wrapped


def not_configured_routes() -> list[Route]:
    """Without the admin account, every address under /images/admin/ answers 404 like an unknown link."""

    async def not_found(_: Request) -> Response:
        return JSONResponse({"error": "not found"}, status_code=404)

    return [
        Route(ADMIN_PATH, not_found, methods=_EVERY_METHOD),
        Route(ADMIN_PATH + "/{rest:path}", not_found, methods=_EVERY_METHOD),
    ]


class AdminPages(ResultPages):
    """The admin pages of one server."""

    thumb_headers: ClassVar[dict[str, str]] = {"Cache-Control": "no-store"}

    def __init__(
        self,
        store: MediaStore,
        runner: JobRunner,
        account: AdminAccount,
        statistics: Statistics,
        *,
        metrics: Metrics | None = None,
        thumbs: Thumbnails | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(store, thumbs=thumbs, clock=clock)
        self._runner = runner
        self._account = account
        self._statistics = statistics
        self._metrics = metrics
        self._studio: Studio | None = None

    @property
    def account(self) -> AdminAccount:
        return self._account

    @property
    def store(self) -> MediaStore:
        return self._store

    @property
    def runner(self) -> JobRunner:
        return self._runner

    def attach(self, studio: Studio) -> None:
        """Serve the studio's pages among these (under /images/admin/studio/), linked from every page."""
        self._studio = studio

    def routes(self) -> list[Route]:
        results = ADMIN_PATH + "/results"
        jobs = ADMIN_PATH + "/jobs"
        routes = [
            Route(ADMIN_PATH, self.without_slash, methods=["GET"]),
            Route(ADMIN_PATH + "/", self.home, methods=["GET"]),
            Route(ADMIN_PATH + "/sign-in", self.sign_in_form, methods=["GET"]),
            Route(ADMIN_PATH + "/sign-in", self.sign_in, methods=["POST"]),
            Route(ADMIN_PATH + "/sign-out", self.sign_out, methods=["POST"]),
            Route(results, self.to_list, methods=["GET"]),
            Route(results + "/", self.results, methods=["GET"]),
            *self.result_routes(results),
            Route(jobs, self.to_list, methods=["GET"]),
            Route(jobs + "/", self.jobs, methods=["GET"]),
            Route(jobs + "/{job_id}", self.job, methods=["GET"]),
            Route(jobs + "/{job_id}/cancel", self.cancel_job, methods=["POST"]),
            Route(jobs + "/{job_id}/delete", self.confirm_delete_job, methods=["GET"]),
            Route(jobs + "/{job_id}/delete", self.delete_job, methods=["POST"]),
            Route(ADMIN_PATH + "/stats", self.stats, methods=["GET"]),
        ]
        return [
            *(Route(route.path, secured(route.endpoint), methods=route.methods) for route in routes),
            # The studio's pages send headers of their own (they load the studio's script).
            *([] if self._studio is None else self._studio.routes()),
            # Anything else under /images/admin/, also another method, is answered here.
            Route(ADMIN_PATH + "/{rest:path}", secured(self.unknown), methods=_EVERY_METHOD),
        ]

    # --- who looks -------------------------------------------------------------------------------------

    async def viewer(self, request: Request) -> Viewer | Response:
        """The signed-in admin; else a redirect to the sign-in form (a 403 for a post)."""
        try:
            session = await self._account.session_of(request)
        except DatabaseUnavailable:
            return _unavailable()
        root = _root(request)
        if session is None:
            if request.method == "POST":
                return _refused("Sign in first", "This needs the admin to be signed in.", root)
            return _redirect(root + "sign-in")
        return AdminViewer(user_id=session.actor, token=session.key, owner=None, root=root, session=session)

    def form_field(self, viewer: Viewer, handle: str) -> str:
        return self._form_field(viewer)

    def form_ok(self, viewer: Viewer, handle: str, value: str) -> bool:
        session = _session(viewer)
        return session is not None and self._account.form_ok(session, value)

    async def refused_post(self, request: Request) -> Response | None:
        if cross_site(request):
            logger.warning("admin: refused a cross-site post to %s", _path_name(request))
            return _refused(
                "Not sent from these pages", "This form was sent from another site.", _root(request)
            )
        return None

    def chrome(self, viewer: Viewer) -> str:
        root = viewer.root if isinstance(viewer, AdminViewer) else "./"
        pages = [("results/", "Results"), ("jobs/", "Jobs"), ("stats", "Statistics")]
        if self._studio is not None:
            pages.append(("studio/", "Studio"))
        links = "".join(f'<a href="{root}{target}">{label}</a>' for target, label in pages)
        return (
            '<nav class="top" aria-label="Admin"><div class="bar">'
            f'<span class="brand">media-mcp admin</span><span class="links">{links}</span>'
            f'<form method="post" action="{root}sign-out">{self._form_field(viewer)}'
            '<button type="submit">Sign out</button></form></div></nav>'
        )

    def _form_field(self, viewer: Viewer) -> str:
        session = _session(viewer)
        value = "" if session is None else self._account.form_token(session)
        return f'<input type="hidden" name="{FORM_FIELD}" value="{_e(value)}">'

    def studio_actions(self, viewer: Viewer, row: ResultRow, entry: StoredMedia) -> str:
        if self._studio is None or not isinstance(viewer, AdminViewer):
            return ""
        return self._studio.actions_for(viewer.root, row)

    async def _checked_post(self, request: Request) -> AdminViewer | Response:
        """The admin of a post that is not cross-site and carries the session's form token; else the
        refusal."""
        refused = await self.refused_post(request)
        if refused is not None:
            return refused
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        if not isinstance(viewer, AdminViewer):
            return self.form_refused(viewer)
        body = await form_body(request)
        value = (body or {}).get(FORM_FIELD, [""])[0]
        if not value or not self.form_ok(viewer, "", value):
            return self.form_refused(viewer)
        return viewer

    def form_refused(self, viewer: Viewer) -> Response:
        root = viewer.root if isinstance(viewer, AdminViewer) else "./"
        return _refused("This form has expired", "Open the page again and send it from there.", root)

    # --- sign-in ---------------------------------------------------------------------------------------

    async def sign_in_form(self, request: Request) -> Response:
        try:
            session = await self._account.session_of(request)
        except DatabaseUnavailable:
            return _unavailable()
        if session is not None:
            return _redirect("./")
        return self._sign_in_page()

    def _sign_in_page(
        self, *, status: int = 200, error: str | None = None, retry: int | None = None
    ) -> Response:
        nonce = _random()
        message = f'<p class="error" role="alert">{_e(error)}</p>' if error else ""
        body = (
            '<header><div class="bar"><h1>media-mcp admin</h1></div></header>'
            '<main><div class="notice signin"><h2>Sign in</h2>'
            f"{message}"
            '<form method="post" action="sign-in">'
            f'<input type="hidden" name="{FORM_FIELD}" value="{_e(self._account.sign_in_token(nonce))}">'
            '<label>Username<input name="username" autocomplete="username" required maxlength="1024" '
            'autocapitalize="none" spellcheck="false"></label>'
            '<label>Password<input name="password" type="password" autocomplete="current-password" required '
            'maxlength="1024"></label>'
            '<button class="primary" type="submit">Sign in</button></form></div></main>'
        )
        response = _page(_document("Sign in - media-mcp admin", body), status=status)
        _set_cookie(response, SIGN_IN_COOKIE, nonce, SIGN_IN_FORM_SECONDS)
        if retry is not None:
            response.headers["Retry-After"] = str(retry)
        return response

    async def sign_in(self, request: Request) -> Response:
        """Check the username and password. Every answer is sent SIGN_IN_DELAY_SECONDS after the request
        came, at the earliest."""
        started = time.monotonic()
        try:
            return await self._sign_in(request)
        finally:
            await anyio.sleep(max(0.0, started + SIGN_IN_DELAY_SECONDS - time.monotonic()))

    async def _sign_in(self, request: Request) -> Response:
        client = client_of(request)
        if cross_site(request):
            self._count("refused")
            logger.warning("admin: refused a cross-site sign-in from %s", client)
            return _refused("Not sent from these pages", "This form was sent from another site.", "./")
        body = await form_body(request) or {}
        value = body.get(FORM_FIELD, [""])[0]
        if not value or not self._account.sign_in_ok(request.cookies.get(SIGN_IN_COOKIE), value):
            self._count("refused")
            logger.warning("admin: refused a sign-in without a valid form token from %s", client)
            return self._sign_in_page(status=403, error="The form had expired. Sign in again.")
        username = body.get("username", [""])[0]
        password = body.get("password", [""])[0]
        try:
            signed = await self._account.sign_in(username, password, client=client)
        except SignInLimited as exc:
            self._count("limited")
            logger.warning(
                "admin: too many failed sign-ins from %s; refused for %d s", client, exc.retry_after
            )
            return self._sign_in_page(
                status=429,
                error="Too many failed sign-ins from this address. Try again later.",
                retry=exc.retry_after,
            )
        except SignInBusy:
            self._count("busy")
            return self._sign_in_page(
                status=503, error="The server is busy. Try again in a few seconds.", retry=5
            )
        except DatabaseUnavailable:
            return _unavailable()
        if signed is None:
            self._count("failed")
            logger.warning("admin: failed sign-in from %s", client)
            return self._sign_in_page(status=401, error="Wrong username or password.")
        token, session = signed
        self._count("ok")
        logger.info("admin: signed in from %s", client)
        response = _redirect("./")
        _set_cookie(response, SESSION_COOKIE, token, self._account.remaining(session))
        _set_cookie(response, SIGN_IN_COOKIE, "", 0)
        return response

    async def sign_out(self, request: Request) -> Response:
        viewer = await self._checked_post(request)
        if isinstance(viewer, Response):
            return viewer
        if viewer.session is None:
            return self.form_refused(viewer)
        try:
            await self._account.sign_out(viewer.session)
        except DatabaseUnavailable:
            return _unavailable()
        logger.info("admin: signed out")
        response = _redirect(viewer.root + "sign-in")
        _set_cookie(response, SESSION_COOKIE, "", 0)
        return response

    def _count(self, outcome: str) -> None:
        if self._metrics is not None:
            self._metrics.sign_in(outcome)

    # --- navigation ------------------------------------------------------------------------------------

    async def unknown(self, request: Request) -> Response:
        return _notice(404, "Not found", "There is no such page.")

    async def without_slash(self, request: Request) -> Response:
        return _redirect("admin/")

    async def to_list(self, request: Request) -> Response:
        return _redirect(request.url.path.rsplit("/", 1)[1] + "/")

    async def home(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        return _redirect("results/")

    # --- results ---------------------------------------------------------------------------------------

    async def results(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        params = request.query_params
        filters = {
            "user": _text(params.get("user")),
            "kind": _kind_or_none(params.get("kind")),
            "model": _text(params.get("model")),
            "tool": params.get("tool") if params.get("tool") in TOOLS else None,
            "from": _date(params.get("from")),
            "to": _date(params.get("to")),
        }
        before = _handle_or_none(params.get("before"))
        after = None if before else _handle_or_none(params.get("after"))
        since = _day_start(filters["from"])
        until = _day_start(filters["to"], next_day=True)
        try:
            rows = await self._store.find(
                filters["user"],
                kind=filters["kind"],  # type: ignore[arg-type]
                model=filters["model"],
                tool=filters["tool"],
                since=since,
                until=until,
                limit=gallery.PAGE_SIZE + 1,
                before=before,
                after=after,
            )
            usage = await self._store.pin_usage()
        except DatabaseUnavailable:
            return _unavailable()
        rows, newer, older = page_of(rows, before=before, after=after)
        form = _filter_form(
            [
                _input("User", "user", filters["user"]),
                _select("Kind", "kind", filters["kind"], (("image", "Images"), ("video", "Videos"))),
                _input("Model", "model", filters["model"]),
                _select("Tool", "tool", filters["tool"], tuple((tool, tool) for tool in TOOLS)),
                _input("From (UTC)", "from", filters["from"], kind="date"),
                _input("To (UTC)", "to", filters["to"], kind="date"),
            ]
        )
        pager = pager_html(
            newer=_query(**filters, after=rows[0].handle) if newer else None,
            older=_query(**filters, before=rows[-1].handle) if older else None,
        )
        body = (
            self.chrome(viewer)
            + '<header><div class="bar"><h1>Every user&#x27;s results</h1></div></header>'
            + f"<main>{form}{pins_html(usage)}{self.grid(viewer, rows)}{pager}</main>"
        )
        return _page(_document("Results - media-mcp admin", body))

    # --- jobs ------------------------------------------------------------------------------------------

    async def jobs(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        params = request.query_params
        filters = {
            "user": _text(params.get("user")),
            "tool": params.get("tool") if params.get("tool") in TOOLS else None,
            "state": params.get("state") if params.get("state") in STATES else None,
        }
        before = _job_or_none(params.get("before"))
        after = None if before else _job_or_none(params.get("after"))
        try:
            jobs = await self._runner.find(
                filters["user"],
                state=filters["state"],  # type: ignore[arg-type]
                tool=filters["tool"],
                limit=gallery.PAGE_SIZE + 1,
                before=before,
                after=after,
            )
        except DatabaseUnavailable:
            return _unavailable()
        jobs, newer, older = page_of(jobs, before=before, after=after)
        form = _filter_form(
            [
                _input("User", "user", filters["user"]),
                _select("Tool", "tool", filters["tool"], tuple((tool, tool) for tool in TOOLS)),
                _select("State", "state", filters["state"], tuple((state, state) for state in STATES)),
            ]
        )
        if jobs:
            now = self._clock()
            listing = '<ul class="rows">' + "".join(_job_line(job, now) for job in jobs) + "</ul>"
        else:
            listing = '<p class="empty">No jobs here.</p>'
        pager = pager_html(
            newer=_query(**filters, after=jobs[0].id) if newer else None,
            older=_query(**filters, before=jobs[-1].id) if older else None,
        )
        body = (
            self.chrome(viewer)
            + '<header><div class="bar"><h1>Every user&#x27;s jobs</h1></div></header>'
            + f"<main>{form}{listing}{pager}</main>"
        )
        return _page(_document("Jobs - media-mcp admin", body))

    async def job(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        found = await self._job(request.path_params["job_id"])
        if isinstance(found, Response):
            return found
        job = found
        now = self._clock()
        actions = []
        if job.state == "running":
            actions.append(
                f'<form method="post" action="{job.id}/cancel">{self._form_field(viewer)}'
                '<button class="danger" type="submit">Cancel</button></form>'
            )
        if job.state in FINISHED:
            actions.append(f'<a class="button danger" href="{job.id}/delete">Delete</a>')
        if job.result_handle and _HANDLE.fullmatch(job.result_handle):
            actions.insert(0, f'<a class="button primary" href="../results/{job.result_handle}">Result</a>')
        details: list[tuple[str, str]] = [
            ("State", _state_badge(job.state)),
            ("Tool", _e(job.tool)),
            ("User", _e(job.user_id)),
            ("Caller", _e(job.caller) if job.caller else "(not recorded)"),
        ]
        if job.chat_id:
            details.append(("Chat", _e(job.chat_id)))
        details.append(("Created", _when(job.created_at)))
        details.append(("Started", _when(job.started_at) if job.started_at else "(not started)"))
        if job.finished_at is not None:
            details.append(("Finished", _when(job.finished_at)))
        details.append(("Duration", _duration(job, now)))
        if job.gateway_model:
            details.append(("Gateway model", _e(job.gateway_model)))
        if job.gateway_attempt is not None:
            attempt = "fallback model" if job.gateway_attempt > 1 else "primary model"
            details.append(("Attempt", f"{job.gateway_attempt} ({attempt})"))
        if job.gateway_video_id:
            details.append(("Gateway video", _e(job.gateway_video_id)))
        if job.primary_model:
            details.append(("Primary model", _e(job.primary_model)))
        if job.primary_error:
            details.append(("Primary error", _e(job.primary_error)))
        if job.result_handle:
            details.append(("Result", _e(job.result_handle)))
        if job.result_note:
            details.append(("Note", _e(job.result_note)))
        if job.error:
            kind = f" ({_e(job.error_kind)})" if job.error_kind else ""
            details.append(("Error", _e(job.error) + kind))
        info = "<dl>" + "".join(f"<dt>{name}</dt><dd>{value}</dd>" for name, value in details) + "</dl>"
        arguments = json.dumps(shown_arguments(job.arguments), indent=2, ensure_ascii=False, sort_keys=True)
        if len(arguments) > MAX_ARGUMENT_CHARS:
            arguments = arguments[:MAX_ARGUMENT_CHARS] + "\n[... cut]"
        body = (
            self.chrome(viewer)
            + _header(f"Job {job.id}", back="./", back_label="All jobs")
            + "<main>"
            + (f'<div class="actions">{"".join(actions)}</div>' if actions else "")
            + info
            + f"<h2>Arguments</h2><pre>{_e(arguments)}</pre></main>"
        )
        return _page(_document(f"Job {job.id}", body))

    async def cancel_job(self, request: Request) -> Response:
        viewer = await self._checked_post(request)
        if isinstance(viewer, Response):
            return viewer
        job_id = request.path_params["job_id"]
        if not ID_PATTERN.fullmatch(job_id):
            return _job_not_found()
        try:
            cancellation = await self._runner.cancel(None, job_id)
        except DatabaseUnavailable:
            return _unavailable()
        if cancellation is None:
            return _job_not_found()
        if cancellation.cancelled:
            logger.info("admin: cancelled job %s", job_id[:12])
        return _redirect(f"../{job_id}")

    async def confirm_delete_job(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        found = await self._job(request.path_params["job_id"])
        if isinstance(found, Response):
            return found
        job = found
        if not job.finished:
            text = "This job still runs: cancel it first."
            return _notice(409, "Cannot delete a running job", text)
        body = (
            self.chrome(viewer)
            + _header("Delete this job?", back=f"../{job.id}", back_label="Back")
            + '<main><div class="notice confirm">'
            + f"<p>The record of job {_e(job.id)} ({_e(job.tool)}, {_e(job.user_id)}) is deleted for good. "
            "The result it made is not deleted.</p>"
            + '<div class="actions">'
            + f'<form method="post" action="delete">{self._form_field(viewer)}'
            + '<button class="danger solid" type="submit">Delete</button></form>'
            + f'<a class="button" href="../{job.id}">Cancel</a></div></div></main>'
        )
        return _page(_document(f"Delete {job.id}", body))

    async def delete_job(self, request: Request) -> Response:
        viewer = await self._checked_post(request)
        if isinstance(viewer, Response):
            return viewer
        job_id = request.path_params["job_id"]
        if not ID_PATTERN.fullmatch(job_id):
            return _job_not_found()
        try:
            deleted, kept = await self._runner.delete(None, job_ids=[job_id])
        except DatabaseUnavailable:
            return _unavailable()
        if kept:
            return _notice(409, "Cannot delete a running job", "This job still runs: cancel it first.")
        if not deleted:
            return _job_not_found()
        logger.info("admin: deleted job %s", job_id[:12])
        return _redirect("../")

    async def _job(self, job_id: str) -> Job | Response:
        if not ID_PATTERN.fullmatch(job_id):
            return _job_not_found()
        try:
            job = await self._runner.get(None, job_id)
        except DatabaseUnavailable:
            return _unavailable()
        return _job_not_found() if job is None else job

    # --- statistics ------------------------------------------------------------------------------------

    async def stats(self, request: Request) -> Response:
        viewer = await self.viewer(request)
        if isinstance(viewer, Response):
            return viewer
        params = request.query_params
        by_value = params.get("by")
        by: Dimension | None = by_value if by_value in DIMENSIONS else None  # type: ignore[assignment]
        every_value = params.get("every")
        every: Unit = every_value if every_value in UNITS else "day"  # type: ignore[assignment]
        now = datetime.fromtimestamp(self._clock(), UTC)
        try:
            totals = await self._statistics.totals(now, by)
            series = await self._statistics.series(now, every, by)
        except DatabaseUnavailable:
            return _unavailable()
        by_links = "".join(
            f'<a href="stats{_query(by=value, every=every)}"{" aria-current=page" if by == value else ""}>'
            f"{label}</a>"
            for value, label in ((None, "All"), ("user", "Users"), ("tool", "Tools"), ("model", "Models"))
        )
        every_links = "".join(
            f'<a href="stats{_query(by=by, every=value)}"{" aria-current=page" if every == value else ""}>'
            f"{label}</a>"
            for value, label in (("day", "Days"), ("week", "Weeks"), ("month", "Months"))
        )
        period_names = {"today": "Today", "week": "This week", "month": "This month", "all": "All time"}
        totals_table = _stats_table("Period", [(period_names[name], totals[name]) for name in PERIODS], by)
        series_table = _stats_table(
            {"day": "Day", "week": "Week of", "month": "Month"}[every],
            [(_bucket(bucket, every), breakdown) for bucket, breakdown in series],
            by,
        )
        lengths = {"day": "31 days", "week": "12 weeks", "month": "12 months"}
        body = (
            self.chrome(viewer)
            + '<header><div class="bar"><h1>Statistics</h1></div></header><main>'
            + '<div class="choices">'
            + f'<nav class="filters" aria-label="Break down by"><span>By</span>{by_links}</nav>'
            + f'<nav class="filters" aria-label="Over time"><span>Every</span>{every_links}</nav></div>'
            + '<p class="small">From the stored rows, in UTC (weeks from Monday). Calls and failed: the '
            "tool calls that make a result (jobs; deleted jobs are not counted). Results: what the "
            "calls made. Spend: what the gateway reported the calls cost, in its currency, also those that "
            "failed or were cancelled.</p>"
            + f"<h2>Totals</h2>{totals_table}"
            + f"<h2>The last {lengths[every]}</h2>{series_table}</main>"
        )
        return _page(_document("Statistics - media-mcp admin", body))


# --- helpers ---------------------------------------------------------------------------------------------


def _session(viewer: Viewer) -> AdminSession | None:
    return viewer.session if isinstance(viewer, AdminViewer) else None


def _root(request: Request) -> str:
    """The address of /images/admin/ relative to the request's page."""
    path = request.url.path
    marker = ADMIN_PATH + "/"
    index = path.find(marker)
    rest = "" if index < 0 else path[index + len(marker) :]
    depth = rest.count("/")
    return "../" * depth if depth else "./"


def _path_name(request: Request) -> str:
    path = request.url.path
    index = path.find(ADMIN_PATH)
    return path[index:][:200] if index >= 0 else "?"


def _random() -> str:
    return secrets.token_urlsafe(24)


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    """A `__Host-` cookie: Secure, HttpOnly, SameSite=Strict, Path=/, no Domain."""
    response.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="strict")


def _redirect(location: str) -> Response:
    """A redirect to a relative address, so that it works behind a proxy that serves this under a path."""
    return Response(status_code=303, headers={"Location": location})


def _refused(title: str, text: str, root: str) -> Response:
    body = (
        f'<main><div class="notice"><h2>{_e(title)}</h2><p>{_e(text)}</p>'
        f'<p><a href="{root}">Back to the admin pages</a></p></div></main>'
    )
    return _page(_document(title, body), status=403)


def _job_not_found() -> Response:
    return _notice(404, "Not found", "There is no such job.")


def _text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value[:_FILTER_TEXT] if value else None


def _date(value: str | None) -> str | None:
    """A date (YYYY-MM-DD) that exists, else None."""
    if not value or not _DATE.fullmatch(value):
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _day_start(value: str | None, *, next_day: bool = False) -> float | None:
    """The start of the UTC day `value` (of the day after it with `next_day`), as a Unix time."""
    if value is None:
        return None
    day = datetime.fromisoformat(value).replace(tzinfo=UTC)
    if next_day:
        if day.date() == date.max:
            return None
        day += timedelta(days=1)
    return day.timestamp()


def _job_or_none(value: str | None) -> str | None:
    return value if value and ID_PATTERN.fullmatch(value) else None


def _filter_form(fields: list[str]) -> str:
    return (
        '<form class="filter" method="get" action="./">'
        + "".join(fields)
        + '<div class="go"><button class="primary" type="submit">Filter</button>'
        + '<a class="button" href="./">Clear</a></div></form>'
    )


def _input(label: str, name: str, value: str | None, *, kind: str = "text") -> str:
    shown = f' value="{_e(value)}"' if value else ""
    extra = ' autocapitalize="none" spellcheck="false"' if kind == "text" else ""
    return f'<label>{label}<input type="{kind}" name="{name}"{shown}{extra}></label>'


def _select(label: str, name: str, value: str | None, options: tuple[tuple[str, str], ...]) -> str:
    choices = '<option value="">All</option>' + "".join(
        f'<option value="{_e(option)}"{" selected" if option == value else ""}>{_e(text)}</option>'
        for option, text in options
    )
    return f'<label>{label}<select name="{name}">{choices}</select></label>'


def _state_badge(state: str) -> str:
    return f'<span class="badge {_e(state)}">{_e(state)}</span>'


def _duration(job: Job, now: float) -> str:
    if job.started_at is None:
        return "-"
    end = job.finished_at if job.finished_at is not None else now
    seconds = max(0.0, end - job.started_at)
    text = f"{seconds:.1f} s" if seconds < 60 else f"{int(seconds // 60)} min {int(seconds % 60)} s"
    return text if job.finished_at is not None else f"{text} so far"


def _job_line(job: Job, now: float, *, prefix: str = "") -> str:
    prompt = job.arguments.get("prompt") if isinstance(job.arguments.get("prompt"), str) else None
    start = _prompt_start(prompt)
    return (
        f'<li><a href="{prefix}{job.id}"><span class="line">{_state_badge(job.state)}'
        f'<span class="mono">{_e(job.id)}</span></span>'
        + (f'<span class="line prompt">{_e(start)}</span>' if start else "")
        + f'<span class="line small"><span class="who">{_e(job.user_id)}</span><span>{_e(job.tool)}</span>'
        f"<span>{_when(job.created_at)}</span><span>{_duration(job, now)}</span></span></a></li>"
    )


def _bucket(bucket: date, every: Unit) -> str:
    if every == "month":
        return bucket.strftime("%Y-%m")
    return bucket.isoformat()


def _stats_table(first: str, periods: list[tuple[str, Breakdown]], by: Dimension | None) -> str:
    head = (
        f'<thead><tr><th scope="col">{first}</th><th scope="col" class="num">Calls</th>'
        '<th scope="col" class="num">Failed</th><th scope="col" class="num">Results</th>'
        '<th scope="col" class="num">Spend</th></tr></thead>'
    )
    rows = []
    for name, breakdown in periods:
        rows.append(_stats_row(f'<th scope="row">{_e(name)}</th>', breakdown.total, "total"))
        if by is not None:
            for key, figures in breakdown.ordered():
                rows.append(_stats_row(f"<td>{_e(key)}</td>", figures, "sub"))
    return f'<div class="table"><table>{head}<tbody>{"".join(rows)}</tbody></table></div>'


def _stats_row(first: str, figures: Figures, kind: str) -> str:
    return (
        f'<tr class="{kind}">{first}<td class="num">{figures.calls}</td><td class="num">{figures.failed}</td>'
        f'<td class="num">{figures.results}</td><td class="num">{_spend(figures.spend)}</td></tr>'
    )


def _spend(value: Decimal) -> str:
    return _cost(value) if value else "0"
