"""The PostgreSQL database: connections, and the SQL migrations of the server's own tables.

The operator creates the database and its role once (README, Database); the server never creates or
alters a role, a database, a user or a grant. At startup it connects (trying again for a while, so that a
database that starts after the server is fine), takes an advisory lock, applies the numbered migrations in
`migrations/` that are not applied yet, each in its own transaction, records them in `schema_migrations`,
and releases the lock. It then takes a second lock, which it holds while it runs, so that only one server
works on a database (and its store directory) at a time. Then it opens a pool of connections that replaces a
connection a database restart broke, so that the server works again as soon as the database is back.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool, PoolTimeout

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# The advisory lock that serializes the migrations of servers that start together on one database.
MIGRATION_LOCK_ID = 7_301_552_014
# How long the server tries to reach the database at startup, and the longest pause between two tries.
CONNECT_SECONDS = 60.0
CONNECT_PAUSE_MAX_SECONDS = 5.0
# The longest a tool call or a background write waits for a connection of the pool.
POOL_TIMEOUT_SECONDS = 10.0
# The longest one statement may run, and a wait for a lock: a database that stalls ends a statement with
# an error instead of holding the call.
STATEMENT_TIMEOUT_MS = 30_000
LOCK_TIMEOUT_MS = 15_000
TIMEOUT_OPTIONS = f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c lock_timeout={LOCK_TIMEOUT_MS}"
# A connection that the network has silently lost fails after about a minute instead of hanging.
CONNECTION_OPTIONS: dict[str, Any] = {
    "autocommit": True,
    "application_name": "bottega-mcp",
    "connect_timeout": 5,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}

# Has the database drop the lock's connection, and with it the lock, about two minutes after its server's host
# is gone. The host's kernel answers these probes, so a busy server keeps the lock.
INSTANCE_OPTIONS = "-c tcp_keepalives_idle=60 -c tcp_keepalives_interval=10 -c tcp_keepalives_count=6"

# The advisory lock a server holds while it runs, on a connection of its own: two 32-bit keys, the second made
# from the schema, so that servers on different schemas of one database do not exclude each other.
INSTANCE_LOCK_ID = 730_155_216
# How long a start waits for the server before it to stop, and how long one check of the lock may take.
INSTANCE_WAIT_SECONDS = 30.0
INSTANCE_CHECK_SECONDS = 5.0

UNAVAILABLE = "The database of the media server is not available right now; try again in a minute."


class DatabaseUnavailable(Exception):
    """The database could not be reached or did not answer in time. The message is safe to show."""

    def __init__(self, message: str = UNAVAILABLE) -> None:
        super().__init__(message)


class StartupError(Exception):
    """The database could not be reached or migrated at startup."""


def utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, UTC)


def epoch(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


# How many rows one statement that clears old text changes at most, so that none holds its locks for long.
CLEAR_ROWS = 1000
# What a job's error says once it was cleared.
FORGOTTEN = "the details of this job are no longer kept"


def migration_files() -> list[Path]:
    """The migrations, in the order of their numbers."""
    return sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))


async def migrate(connection: psycopg.AsyncConnection[Any]) -> list[str]:
    """Apply the pending migrations under the advisory lock; returns the ones applied now."""
    applied_now: list[str] = []
    await connection.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
    try:
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cursor = await connection.execute("SELECT version FROM schema_migrations")
        applied = {row[0] for row in await cursor.fetchall()}
        for path in migration_files():
            if path.stem in applied:
                continue
            logger.info("applying database migration %s", path.stem)
            started = time.monotonic()
            async with connection.transaction():
                await connection.execute(path.read_bytes())
                await connection.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
            logger.info("applied database migration %s in %.1f s", path.stem, time.monotonic() - started)
            applied_now.append(path.stem)
    finally:
        await connection.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
    return applied_now


async def prepare(
    url: str, *, connect_seconds: float = CONNECT_SECONDS, clock: Callable[[], float] = time.monotonic
) -> None:
    """Connect (trying again until `connect_seconds` passed) and apply the pending migrations.

    Raises StartupError when the database cannot be reached in that time or a migration fails.
    """
    deadline = clock() + connect_seconds
    pause = 0.5
    while True:
        try:
            connection = await psycopg.AsyncConnection.connect(url, **CONNECTION_OPTIONS)
            break
        except psycopg.ProgrammingError:
            raise StartupError("the database URL is not valid (its value is not shown)") from None
        except psycopg.OperationalError as exc:
            left = deadline - clock()
            if left <= 0:
                raise StartupError(f"cannot connect to the database: {_reason(exc)}") from None
            logger.info("waiting for the database: %s", _reason(exc))
            # The last try comes at the end of the window.
            await anyio.sleep(min(pause, left))
            pause = min(pause * 2, CONNECT_PAUSE_MAX_SECONDS)
    try:
        async with connection:
            await migrate(connection)
    except psycopg.Error as exc:
        raise StartupError(f"cannot migrate the database: {_reason(exc)}") from None


class Database:
    """The pool of connections, opened by `open` once the migrations ran."""

    def __init__(self, url: str, *, max_size: int = 8) -> None:
        self._url = url
        self._pool = AsyncConnectionPool(
            url,
            min_size=1,
            max_size=max_size,
            open=False,
            kwargs={**CONNECTION_OPTIONS, "options": _with_options(url, TIMEOUT_OPTIONS)},
            check=AsyncConnectionPool.check_connection,
            name="bottega-mcp",
        )
        self.migrated = False
        # The connection that holds the instance lock, and whether it holds it.
        self._instance: psycopg.AsyncConnection[Any] | None = None
        self._held = False
        # The database session that last took the lock, and whether another server has the lock now.
        self._pid: int | None = None
        self._taken = False

    @property
    def taken(self) -> bool:
        """Whether a check found the lock with another server."""
        return self._taken

    @property
    def held(self) -> bool:
        """Whether this server holds the instance lock, as of the last check."""
        return self._held

    async def open(self, *, connect_seconds: float = CONNECT_SECONDS) -> None:
        """Connect (trying again until `connect_seconds` passed), migrate, and open the pool.

        Raises StartupError when the database cannot be reached in that time, a migration fails, or another
        server still runs on the database after INSTANCE_WAIT_SECONDS.
        """
        await prepare(self._url, connect_seconds=connect_seconds)
        await self._claim()
        self.migrated = True
        await self._pool.open(wait=False)

    async def close(self) -> None:
        await self._pool.close()
        await self._release()

    # --- one server per database -----------------------------------------------------------------------

    async def _claim(self) -> None:
        """Take the instance lock, waiting for the server that holds it to stop."""
        deadline = time.monotonic() + INSTANCE_WAIT_SECONDS
        waiting = False
        while True:
            try:
                if await self._try_lock():
                    return
            except psycopg.Error as exc:
                await self._release()
                raise StartupError(f"cannot lock the database: {_reason(exc)}") from None
            if time.monotonic() >= deadline:
                await self._release()
                raise StartupError("another bottega-mcp server is running on this database; stop it first")
            if not waiting:
                waiting = True
                logger.warning("waiting for another bottega-mcp server on this database to stop")
            await anyio.sleep(0.5)

    async def _try_lock(self) -> bool:
        if self._instance is None:
            self._instance = await psycopg.AsyncConnection.connect(
                self._url, **CONNECTION_OPTIONS, options=_with_options(self._url, INSTANCE_OPTIONS)
            )
        cursor = await self._instance.execute(
            "SELECT pg_try_advisory_lock(%s, hashtext(current_schema())), pg_backend_pid()",
            (INSTANCE_LOCK_ID,),
        )
        row = await cursor.fetchone()
        self._held = bool(row and row[0])
        if row and self._held:
            self._pid = row[1]
        return self._held

    async def _held_by_another(self) -> bool:
        """Whether the lock is with a session that is not this server's last one, which the database may
        keep for a while after its connection was lost."""
        if self._instance is None:
            return False
        cursor = await self._instance.execute(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 2 "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND classid = %s AND objid = (hashtext(current_schema())::bigint & 4294967295)::oid",
            (INSTANCE_LOCK_ID,),
        )
        row = await cursor.fetchone()
        return row is not None and row[0] != self._pid

    async def _release(self) -> None:
        self._held = False
        connection, self._instance = self._instance, None
        if connection is not None:
            await connection.close()

    async def hold(self) -> None:
        """Check that the instance lock is still held, and take it again when the database dropped the
        connection that held it. When another server has it, `taken` is True: this one must stop."""
        try:
            with anyio.fail_after(INSTANCE_CHECK_SECONDS):
                if self._held and self._instance is not None:
                    await self._instance.execute("SELECT 1")
                    return
                if await self._try_lock():
                    logger.info("holding the lock of the database again")
                    return
                if not await self._held_by_another():
                    return
        except TimeoutError, psycopg.Error:
            await self._release()  # the database is away: tried again at the next round
            return
        self._taken = True
        logger.error("another bottega-mcp server has taken over this database; this one stops")

    @asynccontextmanager
    async def connection(
        self, wait_seconds: float | None = None
    ) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        """A connection of the pool. DatabaseUnavailable when there is none within `wait_seconds`
        (POOL_TIMEOUT_SECONDS by default) or the database fails."""
        if wait_seconds is None:
            wait_seconds = POOL_TIMEOUT_SECONDS
        try:
            async with self._pool.connection(timeout=wait_seconds) as connection:
                yield connection
        except (PoolTimeout, psycopg.OperationalError) as exc:
            logger.warning("database unavailable: %s", _reason(exc))
            raise DatabaseUnavailable() from None

    async def ping(self, wait_seconds: float = 3.0) -> bool:
        """Whether the migrations ran and the database answers now."""
        if not self.migrated:
            return False
        try:
            with anyio.fail_after(wait_seconds):
                async with self.connection(wait_seconds) as connection:
                    await connection.execute("SELECT 1")
        except DatabaseUnavailable, TimeoutError, psycopg.Error:
            return False
        return True


def _with_options(url: str, extra: str) -> str:
    """The URL's `options` (if it has any), plus `extra`."""
    try:
        options = conninfo_to_dict(url).get("options") or ""
    except psycopg.ProgrammingError:
        options = ""
    return f"{options} {extra}".strip()


def _reason(exc: BaseException) -> str:
    """A one-line reason without the connection string (which may hold the password)."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:300]
