"""The PostgreSQL database: connections, and the SQL migrations of the server's own tables.

The operator creates the database and its role once (README, Database); the server never creates or
alters a role, a database, a user or a grant. At startup it connects (trying again for a while, so that a
database that starts after the server is fine), takes an advisory lock, applies the numbered migrations in
`migrations/` that are not applied yet, each in its own transaction, records them in `schema_migrations`,
and releases the lock. Then it opens a pool of connections that replaces a connection a database restart
broke, so that the server works again as soon as the database is back.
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
# A connection that the network has silently lost fails after about a minute instead of hanging.
CONNECTION_OPTIONS: dict[str, Any] = {
    "autocommit": True,
    "application_name": "media-mcp",
    "connect_timeout": 5,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}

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
            kwargs={**CONNECTION_OPTIONS, "options": _with_timeouts(url)},
            check=AsyncConnectionPool.check_connection,
            name="media-mcp",
        )
        self.migrated = False

    async def open(self, *, connect_seconds: float = CONNECT_SECONDS) -> None:
        """Connect (trying again until `connect_seconds` passed), migrate, and open the pool.

        Raises StartupError when the database cannot be reached in that time or a migration fails.
        """
        await prepare(self._url, connect_seconds=connect_seconds)
        self.migrated = True
        await self._pool.open(wait=False)

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def connection(
        self, wait_seconds: float = POOL_TIMEOUT_SECONDS
    ) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        """A connection of the pool. DatabaseUnavailable when there is none in time or the database fails."""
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


def _with_timeouts(url: str) -> str:
    """The URL's `options` (if it has any), plus the statement and lock timeouts of the pool."""
    try:
        options = conninfo_to_dict(url).get("options") or ""
    except psycopg.ProgrammingError:
        options = ""
    timeouts = f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c lock_timeout={LOCK_TIMEOUT_MS}"
    return f"{options} {timeouts}".strip()


def _reason(exc: BaseException) -> str:
    """A one-line reason without the connection string (which may hold the password)."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:300]
