"""Jobs: every tool call that makes a result runs as a job, recorded in the table `job`.

A job runs as a task of the job runner, not of the request that started it: a client that disconnects or a
stream that closes never stops it, only `cancel_job` does. The request waits for the job (up to
BOTTEGA_MCP_JOB_WAIT_SECONDS, or not at all with `background`), and its outcome is written to the job's row
either way, so that `check_job` answers with it later.

While a job runs, its row's heartbeat is renewed every few seconds. A video job records the gateway's
video id the moment the gateway returns it. When the server stops, the video jobs that have a gateway id
stay `running`, and the next start resumes them: it polls the gateway job and downloads the video, and
never starts it again. Other calls in flight get a grace period to end; the next start marks those that
did not as failed. A running job whose heartbeat is older than STALE_SECONDS (its server is gone) is
marked failed. An outcome that could not be written (the database was away) is kept in memory and
written again by the maintenance; one that the database refuses does not hold up the others.

A job belongs to the user who started it; another user is told that there is no such job. An admin (an
admin client token on REST) reaches every user's jobs.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

import anyio
import psycopg
from anyio.abc import TaskGroup
from psycopg.types.json import Jsonb

from .db import CLEAR_ROWS, FORGOTTEN, Database, DatabaseUnavailable, epoch, utc
from .errors import Kind
from .store import StoreWriteError

logger = logging.getLogger(__name__)

State = Literal["running", "succeeded", "failed", "cancelled"]
ACTIVE: tuple[State, ...] = ("running",)
FINISHED: tuple[State, ...] = ("succeeded", "failed", "cancelled")

ID_PREFIX = "job_"
# A job's input files are named FRAME_PREFIX + its id (the start frame), plus "." and the role of any other.
FRAME_PREFIX = "frame_"
INPUT_ROLE = "image"
# 16 random bytes, URL-safe base64 without padding: 22 characters.
ID_PATTERN = re.compile(r"job_[A-Za-z0-9_-]{22}")

# How often a running job's heartbeat is renewed, and how old it may get before the job counts as lost.
HEARTBEAT_SECONDS = 5.0
STALE_SECONDS = 60.0
# How long an outcome that could not be written is kept for another try.
OUTCOME_KEEP_SECONDS = 3600.0
# How long the writes at shutdown may take together.
CLOSE_WRITE_SECONDS = 3.0
MAX_ERROR_CHARS = 4096
# How many jobs list_jobs answers by default and at most.
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100

INTERRUPTED = "interrupted by a restart of the media server; start it again"
LOST = "the media server stopped answering while this job ran; start it again"
NOT_STARTED = "the call ended before its job started; start it again"
UNEXPECTED = (
    "the job failed with an unexpected error; start it again, and tell the operator if it keeps failing"
)


@dataclass(frozen=True)
class Done:
    """What a job's work made: the result's handle, and a note for the answer (such as a fallback)."""

    handle: str
    note: str | None = None


class JobFailed(Exception):
    """The job's work failed; the message is the error the tool answers with, `kind` its kind."""

    def __init__(self, message: str, kind: Kind = "internal") -> None:
        super().__init__(message)
        self.kind: Kind = kind


class TooManyJobs(Exception):
    """The user has as many jobs running as one user may. The message is safe to show."""

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"You already have {limit} job{'' if limit == 1 else 's'} running, as many as one user may. Wait "
            "for one to end (check_job) or cancel one (cancel_job)."
        )


@dataclass(frozen=True)
class Job:
    """A job's row."""

    id: str
    user_id: str
    chat_id: str | None
    tool: str
    arguments: dict[str, Any]
    state: State
    result_handle: str | None
    result_note: str | None
    error: str | None
    created_at: float
    started_at: float | None
    finished_at: float | None
    heartbeat_at: float
    gateway_video_id: str | None = None
    gateway_model: str | None = None
    gateway_attempt: int | None = None
    gateway_started_at: float | None = None
    primary_error: str | None = None
    primary_model: str | None = None
    frame_file: str | None = None
    error_kind: str | None = None
    # The client the call came through (see migration 0003).
    caller: str | None = None
    # What the gateway said the video costs when it started it.
    gateway_cost: Decimal | None = None

    @property
    def finished(self) -> bool:
        return self.state in FINISHED


_COLUMNS = (
    "id, user_id, chat_id, tool, arguments, state, result_handle, result_note, error, created_at, "
    "started_at, finished_at, heartbeat_at, gateway_video_id, gateway_model, gateway_attempt, "
    "gateway_started_at, primary_error, primary_model, frame_file, error_kind, caller, "
    "gateway_cost"
)


def _job_of(row: Sequence[Any]) -> Job:
    (
        job_id,
        user_id,
        chat_id,
        tool,
        arguments,
        state,
        result_handle,
        result_note,
        error,
        created_at,
        started_at,
        finished_at,
        heartbeat_at,
        gateway_video_id,
        gateway_model,
        gateway_attempt,
        gateway_started_at,
        primary_error,
        primary_model,
        frame_file,
        error_kind,
        caller,
        gateway_cost,
    ) = row
    return Job(
        id=job_id,
        user_id=user_id,
        chat_id=chat_id,
        tool=tool,
        arguments=arguments or {},
        state=state,
        result_handle=result_handle,
        result_note=result_note,
        error=error,
        created_at=created_at.timestamp(),
        started_at=epoch(started_at),
        finished_at=epoch(finished_at),
        heartbeat_at=heartbeat_at.timestamp(),
        gateway_video_id=gateway_video_id,
        gateway_model=gateway_model,
        gateway_attempt=gateway_attempt,
        gateway_started_at=epoch(gateway_started_at),
        primary_error=primary_error,
        primary_model=primary_model,
        frame_file=frame_file,
        error_kind=error_kind,
        caller=caller,
        gateway_cost=gateway_cost,
    )


@dataclass(frozen=True)
class GatewayStart:
    """A video job the gateway accepted for a job: its id, the model, the try (1 primary, 2 fallback), and
    what the gateway said it costs."""

    video_id: str
    model: str
    attempt: int
    started_at: float
    primary_error: str | None = None
    primary_model: str | None = None
    cost: Decimal | None = None


@dataclass
class Outcome:
    """How a job ended."""

    state: State
    finished_at: float
    handle: str | None = None
    note: str | None = None
    error: str | None = None
    error_kind: Kind | None = None


@dataclass(frozen=True)
class Cancellation:
    """What cancel_job did: the job as it stands after, whether this call cancelled it, and whether the
    gateway had already started a video for it (which it may bill)."""

    job: Job
    billed: bool
    cancelled: bool


@dataclass
class _Active:
    job_id: str
    user_id: str
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    ended: anyio.Event = field(default_factory=anyio.Event)
    cancelled: bool = False
    gateway: GatewayStart | None = None
    outcome: Outcome | None = None
    # What the running gateway video costs (its model and cost), until its result is kept.
    owed: tuple[str, Decimal] | None = None


@dataclass(frozen=True)
class _Unkept:
    """What a model call cost that gave no result to keep."""

    job_id: str
    model: str
    cost: Decimal
    at: float


class Progress:
    """What a job's work reports while it runs."""

    def __init__(self, runner: JobRunner, job_id: str) -> None:
        self._runner = runner
        self.job_id = job_id

    async def gateway_started(self, start: GatewayStart) -> None:
        """Record the gateway's video id at once, so that a restart resumes the video instead of losing it."""
        await self._runner._gateway_started(self.job_id, start)

    def video_cost(self, model: str, cost: Decimal) -> None:
        """What the running gateway video costs, as the gateway reports it after its start."""
        active = self._runner._active.get(self.job_id)
        if active is not None and cost:
            active.owed = (model, cost)

    async def spent(self, model: str, cost: Decimal | None) -> None:
        """Count what a model call cost that gave no result to keep (None: the gateway did not say). A video's
        cost is counted without this, from its start, when it fails or is cancelled."""
        if cost:
            await self._runner._spent(_Unkept(self.job_id, model, cost, self._runner._clock()))

    @contextlib.contextmanager
    def keeping(self) -> Iterator[None]:
        """While the result is stored: from here on its own row counts what it cost, unless storing it fails
        or is cancelled."""
        active = self._runner._active.get(self.job_id)
        owed = None if active is None else active.owed
        if active is not None:
            active.owed = None
        try:
            yield
        except BaseException:
            if active is not None:
                active.owed = owed
            raise


Work = Callable[[Progress], Awaitable[Done]]


class InputFiles(Protocol):
    """Where a job keeps its input files: the result store, which makes room for them like for a result."""

    @property
    def directory(self) -> Path: ...

    async def write_input(self, name: str, data: bytes) -> None: ...


class JobRunner:
    def __init__(
        self,
        db: Database,
        *,
        clock: Callable[[], float] = time.time,
        files: InputFiles | None = None,
        max_per_user: int = 0,
    ) -> None:
        """`max_per_user` is how many jobs one user may have running at once (0: no limit)."""
        self._db = db
        self._files = files
        self._clock = clock
        self._active: dict[str, _Active] = {}
        self._max_per_user = max_per_user
        # The places users hold: a job's from before its inputs are read until it ends.
        self._places: collections.Counter[str] = collections.Counter()
        # Outcomes, gateway ids and unkept costs not written yet (the database was away).
        self._outcomes: dict[str, Outcome] = {}
        self._gateway: dict[str, GatewayStart] = {}
        self._unkept: list[_Unkept] = []
        # The jobs whose record the database refused: logged in full once.
        self._refused: set[str] = set()
        self._tasks: TaskGroup | None = None
        self._stopping = False

    # --- lifecycle -------------------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def running(self, *, grace_seconds: float) -> AsyncIterator[None]:
        """Run jobs until the block ends. Then the jobs that cannot be resumed get `grace_seconds` to end."""
        async with anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                yield
            finally:
                self._stopping = True
                with anyio.CancelScope(shield=True):
                    await self._stop(grace_seconds)
                    tasks.cancel_scope.cancel()
                self._tasks = None

    def abandon(self) -> None:
        """Stop every job at once and write nothing more about it: another server has the jobs now."""
        self._stopping = True
        self._outcomes.clear()
        self._gateway.clear()
        for active in self._active.values():
            active.scope.cancel()

    async def _stop(self, grace_seconds: float) -> None:
        # A video the gateway already runs is resumed by the next start: stop waiting for it now.
        for active in list(self._active.values()):
            if active.gateway is not None:
                active.scope.cancel()
        with anyio.move_on_after(grace_seconds):
            for active in list(self._active.values()):
                await active.ended.wait()
        for active in list(self._active.values()):
            active.scope.cancel()
        with anyio.move_on_after(CLOSE_WRITE_SECONDS), contextlib.suppress(DatabaseUnavailable):
            await self.flush()
        left = [job_id for job_id, active in self._active.items() if active.gateway is None]
        resumable = len(self._active) - len(left)
        if resumable:
            logger.info("%d video jobs are resumed at the next start", resumable)
        if left:
            logger.warning("%d jobs were stopped by the shutdown before they ended", len(left))

    # --- starting and waiting --------------------------------------------------------------------------

    def reserve(self, user_id: str) -> None:
        """Take a place for a new job of the user, before anything is loaded or paid for. TooManyJobs when the
        user has none left. The caller passes it on with `launch(..., reserved=True)` or gives it back with
        `release`."""
        if self._max_per_user and self._places[user_id] >= self._max_per_user:
            raise TooManyJobs(self._max_per_user)
        self._places[user_id] += 1

    def release(self, user_id: str) -> None:
        self._places[user_id] -= 1
        if self._places[user_id] <= 0:
            del self._places[user_id]

    async def create(
        self,
        *,
        user_id: str,
        chat_id: str | None,
        tool: str,
        arguments: dict[str, Any],
        inputs: Mapping[str, bytes] | None = None,
        caller: str | None = None,
    ) -> str:
        """Record a new running job and return its id. DatabaseUnavailable when it cannot be recorded,
        StoreWriteError when its inputs cannot be written.

        `inputs` (the images a video starts from, ends on or takes after, by role) are kept on the store
        volume until the job ends, so that a restarted server can start the fallback model from them. When
        they cannot be written, or the call ends meanwhile, the job ends failed at once.
        """
        job_id = ID_PREFIX + secrets.token_urlsafe(16)
        files = self._files if inputs else None
        frame_file = None if files is None else FRAME_PREFIX + job_id
        async with self._db.connection() as connection:
            await connection.execute(
                "INSERT INTO job (id, user_id, chat_id, tool, arguments, state, created_at, started_at, "
                "heartbeat_at, frame_file, caller) "
                "VALUES (%s, %s, %s, %s, %s, 'running', now(), now(), now(), %s, %s)",
                (job_id, user_id, chat_id, tool, Jsonb(arguments), frame_file, caller),
            )
        if files is not None and frame_file is not None and inputs:
            try:
                for role, data in inputs.items():
                    await files.write_input(input_file(frame_file, role), data)
            except BaseException as exc:
                unwritten = isinstance(exc, StoreWriteError)
                error = str(exc) if unwritten else NOT_STARTED
                kind: Kind = "storage" if unwritten else "unavailable"
                # Also when the call was cancelled: the job must not stay running until it goes stale.
                with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_WRITE_SECONDS * 3):
                    await self._finish(job_id, Outcome("failed", self._clock(), error=error, error_kind=kind))
                self._remove_frames([job_id])
                raise
        return job_id

    def _read_inputs(self, name: str | None) -> dict[str, bytes]:
        """The input files of a job, by role (see `input_file`); a missing file is left out."""
        if name is None or self._files is None:
            return {}
        inputs: dict[str, bytes] = {}
        for path in self._files.directory.glob(name + "*"):
            if path.name == name:
                role = INPUT_ROLE
            elif path.name.startswith(name + "."):
                role = path.name.removeprefix(name + ".")
            else:
                continue
            try:
                inputs[role] = path.read_bytes()
            except FileNotFoundError:
                continue
        return inputs

    def _remove_frames(self, job_ids: Sequence[str]) -> None:
        if self._files is None:
            return
        directory = self._files.directory
        for job_id in job_ids:
            name = FRAME_PREFIX + job_id
            (directory / name).unlink(missing_ok=True)
            for path in directory.glob(name + ".*"):
                path.unlink(missing_ok=True)

    async def _sweep_frames(self) -> None:
        """Remove the input files that no running job names."""
        if self._files is None:
            return
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT frame_file FROM job WHERE state = ANY(%s) AND frame_file IS NOT NULL", (list(ACTIVE),)
            )
            kept = {row[0] for row in await cursor.fetchall()}
        for path in self._files.directory.glob(FRAME_PREFIX + "*"):
            if path.name.split(".", 1)[0] not in kept:
                path.unlink(missing_ok=True)

    def launch(
        self,
        job_id: str,
        user_id: str,
        work: Work,
        *,
        gateway: GatewayStart | None = None,
        reserved: bool = False,
    ) -> None:
        """Run `work` as the job `job_id`, in the runner's task group (not the caller's). It gives the user's
        place back when it ends; without a `reserved` one (a resumed job) it takes one, over the limit too."""
        if self._tasks is None or self._stopping:
            raise RuntimeError("the job runner is not running")
        if not reserved:
            self._places[user_id] += 1
        active = _Active(job_id, user_id, gateway=gateway)
        if gateway is not None and gateway.cost:
            active.owed = (gateway.model, gateway.cost)
        self._active[job_id] = active
        self._tasks.start_soon(self._run, active, work, name=f"job {job_id[:12]}")

    async def _run(self, active: _Active, work: Work) -> None:
        outcome: Outcome | None = None
        try:
            with active.scope:
                try:
                    done = await work(Progress(self, active.job_id))
                    outcome = Outcome(
                        "succeeded", self._clock(), handle=done.handle, note=done.note and _clip(done.note)
                    )
                except JobFailed as exc:
                    outcome = Outcome("failed", self._clock(), error=_clip(str(exc)), error_kind=exc.kind)
                except Exception:
                    logger.exception("job %s failed with an unexpected error", active.job_id[:12])
                    outcome = Outcome("failed", self._clock(), error=UNEXPECTED, error_kind="internal")
            if outcome is None and active.cancelled:
                outcome = Outcome("cancelled", self._clock())
            # Else the shutdown stopped it: its row stays running, for the next start.
            active.outcome = outcome
            if outcome is not None:
                with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_WRITE_SECONDS * 3):
                    if outcome.state != "succeeded":
                        await self._settle(active)
                    await self._finish(active.job_id, outcome)
        finally:
            self._active.pop(active.job_id, None)
            self.release(active.user_id)
            active.ended.set()

    async def wait(self, job_id: str, seconds: float) -> Outcome | None:
        """Wait up to `seconds` for a job of this process to end: how it ended, or None if it still runs
        (or does not run here)."""
        active = self._active.get(job_id)
        if active is None:
            return None
        with anyio.move_on_after(seconds):
            await active.ended.wait()
        return active.outcome

    def gateway_of(self, job_id: str) -> GatewayStart | None:
        """The gateway job of a job that runs here, also when it is not written yet."""
        active = self._active.get(job_id)
        return None if active is None else active.gateway

    # --- reading ---------------------------------------------------------------------------------------

    async def get(self, user_id: str | None, job_id: str) -> Job | None:
        """The job `job_id` of `user_id` (None: of any user), or None. DatabaseUnavailable when the database
        is away."""
        if not ID_PATTERN.fullmatch(job_id):
            return None
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_COLUMNS} FROM job "  # noqa: S608 - constant columns
                "WHERE id = %(id)s AND (%(user)s::text IS NULL OR user_id = %(user)s)",
                {"id": job_id, "user": user_id},
            )
            row = await cursor.fetchone()
        return None if row is None else self._with_pending(_job_of(row))

    async def find(
        self,
        user_id: str | None,
        *,
        state: State | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        before: str | None = None,
        after: str | None = None,
        tool: str | None = None,
    ) -> list[Job]:
        """The jobs of `user_id` (None: of every user), newest first: older than the job `before` when given,
        or newer than the job `after` (the page before), of `state` and of `tool` when given."""
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        owner = "(%(user)s::text IS NULL OR user_id = %(user)s)"
        position = f"(SELECT created_at, id FROM job WHERE id = %({{name}})s AND {owner})"  # noqa: S608
        where = (
            f"{owner} AND (%(state)s::text IS NULL OR state = %(state)s) "
            "AND (%(tool)s::text IS NULL OR tool = %(tool)s)"
        )
        if before is not None:
            where += " AND (created_at, id) < " + position.format(name="before")
        if after is not None:
            where += " AND (created_at, id) > " + position.format(name="after")
        order = "ASC" if after is not None and before is None else "DESC"
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_COLUMNS} FROM job WHERE {where} "  # noqa: S608 - constant fragments
                f"ORDER BY created_at {order}, id {order} LIMIT %(limit)s",
                {
                    "user": user_id,
                    "state": state,
                    "tool": tool,
                    "before": before,
                    "after": after,
                    "limit": limit,
                },
            )
            rows = await cursor.fetchall()
        jobs = [self._with_pending(_job_of(row)) for row in rows]
        return jobs[::-1] if order == "ASC" else jobs

    def _with_pending(self, job: Job) -> Job:
        outcome = self._outcomes.get(job.id)
        if outcome is None or job.finished:
            return job
        return _ended(job, outcome)

    async def count_by_state(self) -> dict[str, int]:
        """How many jobs there are in each state. DatabaseUnavailable when the database is away."""
        async with self._db.connection() as connection:
            cursor = await connection.execute("SELECT state, count(*) FROM job GROUP BY state")
            return {state: count for state, count in await cursor.fetchall()}

    # --- cancelling and deleting -----------------------------------------------------------------------

    async def cancel(self, user_id: str | None, job_id: str) -> Cancellation | None:
        """Cancel the job `job_id` of `user_id` (None: of any user) if it still runs. None when there is no
        such job."""
        job = await self.get(user_id, job_id)
        if job is None:
            return None
        active = self._active.get(job_id)
        billed = bool(job.gateway_video_id) or (active is not None and active.gateway is not None)
        if job.finished:
            return Cancellation(job, billed=billed, cancelled=False)
        if active is not None and user_id in (None, active.user_id):
            active.cancelled = True
            active.scope.cancel()
            with anyio.move_on_after(CLOSE_WRITE_SECONDS * 3):
                await active.ended.wait()
        else:
            await self._finish(job_id, Outcome("cancelled", self._clock()))
        after = await self.get(user_id, job_id) or job
        return Cancellation(after, billed=billed, cancelled=after.state == "cancelled")

    async def delete(
        self, user_id: str | None, *, job_ids: Sequence[str] = (), finished_before: float | None = None
    ) -> tuple[list[str], list[str]]:
        """Delete finished jobs of `user_id` (None: of every user): those named, or those that ended before
        `finished_before`.

        Returns (deleted ids, ids that still run and were kept).
        """
        ids = [job_id for job_id in dict.fromkeys(job_ids) if ID_PATTERN.fullmatch(job_id)]
        owner = "(%(user)s::text IS NULL OR user_id = %(user)s)"
        async with self._db.connection() as connection:
            if ids:
                cursor = await connection.execute(
                    f"DELETE FROM job WHERE {owner} AND id = ANY(%(ids)s) "  # noqa: S608 - constant text
                    "AND state = ANY(%(states)s) RETURNING id",
                    {"user": user_id, "ids": ids, "states": list(FINISHED)},
                )
                deleted = [row[0] for row in await cursor.fetchall()]
                cursor = await connection.execute(
                    f"SELECT id FROM job WHERE {owner} AND id = ANY(%(ids)s) "  # noqa: S608 - constant text
                    "AND state = ANY(%(states)s)",
                    {"user": user_id, "ids": ids, "states": list(ACTIVE)},
                )
                kept = [row[0] for row in await cursor.fetchall()]
            elif finished_before is not None:
                cursor = await connection.execute(
                    f"DELETE FROM job WHERE {owner} AND state = ANY(%(states)s) "  # noqa: S608 - constant text
                    "AND finished_at < %(before)s RETURNING id",
                    {"user": user_id, "states": list(FINISHED), "before": utc(finished_before)},
                )
                deleted = [row[0] for row in await cursor.fetchall()]
                kept = []
            else:
                return [], []
        for job_id in deleted:
            self._outcomes.pop(job_id, None)
        return deleted, kept

    async def forget_arguments(self, before: float) -> int:
        """Clear what the jobs that ended before `before` (Unix time) were asked, and their notes and errors,
        which may quote it; the rows stay. Returns how many. DatabaseUnavailable when the database is away."""
        cleared = 0
        while True:
            async with self._db.connection() as connection:
                cursor = await connection.execute(
                    "UPDATE job SET arguments = '{}', result_note = NULL, primary_error = NULL, "
                    "error = CASE WHEN error IS NOT NULL THEN %s END WHERE id IN (SELECT id FROM job "
                    "WHERE state = ANY(%s) AND finished_at < %s AND arguments <> '{}'::jsonb LIMIT %s)",
                    (FORGOTTEN, list(FINISHED), utc(before), CLEAR_ROWS),
                )
            cleared += cursor.rowcount
            if cursor.rowcount < CLEAR_ROWS:
                return cleared

    # --- writing ---------------------------------------------------------------------------------------

    async def _finish(self, job_id: str, outcome: Outcome) -> None:
        """Write the end of a job, or keep it for the maintenance when the database is away."""
        self._outcomes[job_id] = outcome
        try:
            await self._write_outcome(job_id, outcome)
        except DatabaseUnavailable:
            logger.warning("the end of job %s waits for the database", job_id[:12])
        except Exception:
            logger.exception("the end of job %s could not be written; it is tried again", job_id[:12])

    async def _write_outcome(self, job_id: str, outcome: Outcome) -> None:
        async with self._db.connection() as connection:
            # The first end stands: a job that a cancel ended is not marked succeeded after, and back.
            await connection.execute(
                "UPDATE job SET state = %s, result_handle = %s, result_note = %s, error = %s, "
                "error_kind = %s, finished_at = %s, heartbeat_at = now() WHERE id = %s AND state = ANY(%s)",
                (
                    outcome.state,
                    outcome.handle,
                    outcome.note,
                    outcome.error,
                    outcome.error_kind,
                    utc(outcome.finished_at),
                    job_id,
                    list(ACTIVE),
                ),
            )
        self._remove_frames([job_id])
        self._outcomes.pop(job_id, None)
        self._refused.discard(job_id)

    async def _gateway_started(self, job_id: str, start: GatewayStart) -> None:
        active = self._active.get(job_id)
        if active is not None:
            # The video before this one failed, or this one would not have been started.
            await self._settle(active)
            active.gateway = start
            active.owed = (start.model, start.cost) if start.cost else None
        self._gateway[job_id] = start
        try:
            await self._write_gateway(job_id, start)
        except DatabaseUnavailable:
            logger.warning("the video id of job %s waits for the database", job_id[:12])
        except Exception:
            logger.exception("the video id of job %s could not be written; it is tried again", job_id[:12])

    async def _settle(self, active: _Active) -> None:
        """Count what the job's gateway video cost: it gives no result."""
        owed, active.owed = active.owed, None
        if owed is not None:
            await self._spent(_Unkept(active.job_id, *owed, self._clock()))

    async def _spent(self, unkept: _Unkept) -> None:
        self._unkept.append(unkept)
        try:
            await self._write_unkept()
        except DatabaseUnavailable:
            logger.warning("what job %s spent waits for the database", unkept.job_id[:12])

    async def _write_unkept(self) -> None:
        """Write the costs that wait. Each is taken off the list first, so that no two tasks write it."""
        while self._unkept:
            unkept = self._unkept.pop(0)
            try:
                # Finished also when the job is cancelled meanwhile: written once, neither lost nor twice.
                with anyio.CancelScope(shield=True), anyio.fail_after(CLOSE_WRITE_SECONDS):
                    await self._insert_unkept(unkept)
            except DatabaseUnavailable, TimeoutError:
                self._unkept.insert(0, unkept)
                raise DatabaseUnavailable() from None
            except psycopg.Error as exc:
                self._refuse(unkept.job_id, "spend", exc)

    async def _insert_unkept(self, unkept: _Unkept) -> None:
        async with self._db.connection() as connection:
            # The job's row names the user and the tool. It is there: a running job is never deleted.
            await connection.execute(
                "INSERT INTO unkept_spend (created_at, user_id, tool, model, job_id, cost) "
                "SELECT %s, user_id, tool, %s, id, %s FROM job WHERE id = %s",
                (utc(unkept.at), unkept.model, unkept.cost, unkept.job_id),
            )

    async def _write_gateway(self, job_id: str, start: GatewayStart) -> None:
        async with self._db.connection() as connection:
            await connection.execute(
                "UPDATE job SET gateway_video_id = %s, gateway_model = %s, gateway_attempt = %s, "
                "gateway_started_at = %s, primary_error = %s, primary_model = %s, gateway_cost = %s, "
                "heartbeat_at = now() "
                "WHERE id = %s",
                (
                    start.video_id,
                    start.model,
                    start.attempt,
                    utc(start.started_at),
                    None if start.primary_error is None else _clip(start.primary_error),
                    start.primary_model,
                    start.cost,
                    job_id,
                ),
            )
        self._gateway.pop(job_id, None)

    # --- maintenance -----------------------------------------------------------------------------------

    async def flush(self) -> None:
        """Write the gateway ids and outcomes that wait for the database; DatabaseUnavailable if away. A
        record the database refuses keeps waiting, and the others are written."""
        await self._write_unkept()
        for job_id, start in list(self._gateway.items()):
            try:
                await self._write_gateway(job_id, start)
            except psycopg.Error as exc:
                self._refuse(job_id, "video id", exc)
        now = self._clock()
        for job_id, outcome in list(self._outcomes.items()):
            if now - outcome.finished_at > OUTCOME_KEEP_SECONDS:
                logger.error("dropping the end of job %s: the database was away for too long", job_id[:12])
                self._outcomes.pop(job_id, None)
                self._refused.discard(job_id)
                continue
            try:
                await self._write_outcome(job_id, outcome)
            except psycopg.Error as exc:
                self._refuse(job_id, "end", exc)

    def _refuse(self, job_id: str, what: str, exc: psycopg.Error) -> None:
        first = job_id not in self._refused
        self._refused.add(job_id)
        logger.error(
            "the database refuses the %s of job %s", what, job_id[:12], exc_info=exc if first else None
        )

    async def maintain(self) -> None:
        """Renew this process's heartbeats, write what waits, and fail the jobs whose server is gone."""
        try:
            own = list(self._active)
            if own:
                # First, so that nothing that waits can hold it up.
                async with self._db.connection() as connection:
                    await connection.execute(
                        "UPDATE job SET heartbeat_at = now() WHERE id = ANY(%s) AND state = ANY(%s)",
                        (own, list(ACTIVE)),
                    )
            await self.flush()
            async with self._db.connection() as connection:
                # Not the jobs of this process, also when their end still waits to be written.
                own = [*self._active, *self._outcomes]
                cursor = await connection.execute(
                    "UPDATE job SET state = 'failed', error = %s, error_kind = 'unavailable', "
                    "finished_at = now() WHERE state = ANY(%s) "
                    "AND heartbeat_at < now() - make_interval(secs => %s) AND NOT id = ANY(%s) RETURNING id",
                    (LOST, list(ACTIVE), STALE_SECONDS, own),
                )
                lost = [row[0] for row in await cursor.fetchall()]
            for job_id in lost:
                logger.warning("job %s lost its server; marked failed", job_id[:12])
            self._remove_frames(lost)
        except DatabaseUnavailable:
            pass

    async def recover(self, resume: Callable[[Job, dict[str, bytes]], Work | None]) -> None:
        """At startup: resume the jobs that `resume` can (a video the gateway already runs), fail the rest.

        DatabaseUnavailable when the database is away.
        """
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_COLUMNS} FROM job WHERE state = ANY(%s) ORDER BY created_at",  # noqa: S608
                (list(ACTIVE),),
            )
            jobs = [_job_of(row) for row in await cursor.fetchall()]
            resumed = 0
            for job in jobs:
                work = resume(job, self._read_inputs(job.frame_file))
                if work is None:
                    await connection.execute(
                        "UPDATE job SET state = 'failed', error = %s, error_kind = 'unavailable', "
                        "finished_at = now() WHERE id = %s AND state = ANY(%s)",
                        (INTERRUPTED, job.id, list(ACTIVE)),
                    )
                    continue
                await connection.execute("UPDATE job SET heartbeat_at = now() WHERE id = %s", (job.id,))
                gateway = None
                if job.gateway_video_id and job.gateway_model:
                    gateway = GatewayStart(
                        job.gateway_video_id,
                        job.gateway_model,
                        job.gateway_attempt or 1,
                        job.gateway_started_at or job.created_at,
                        job.primary_error,
                        job.primary_model,
                        job.gateway_cost,
                    )
                self.launch(job.id, job.user_id, work, gateway=gateway)
                resumed += 1
        await self._sweep_frames()
        if jobs:
            logger.info("resumed %d jobs; %d were interrupted by the restart", resumed, len(jobs) - resumed)


def _ended(job: Job, outcome: Outcome) -> Job:
    return Job(
        **{
            **job.__dict__,
            "state": outcome.state,
            "result_handle": outcome.handle,
            "result_note": outcome.note,
            "error": outcome.error,
            "error_kind": outcome.error_kind,
            "finished_at": outcome.finished_at,
        }
    )


def input_file(frame_file: str, role: str) -> str:
    """The name of a job's input file: the start frame is the job's `frame_file` itself (as before there were
    other inputs), any other input is that name plus a dot and its role."""
    return frame_file if role == INPUT_ROLE else f"{frame_file}.{role}"


def _clip(text: str) -> str:
    return text.replace("\x00", "")[:MAX_ERROR_CHARS]


def iso(value: float | None) -> str | None:
    """A Unix time as ISO 8601 in UTC, to the second."""
    return None if value is None else utc(round(value)).isoformat().replace("+00:00", "Z")
