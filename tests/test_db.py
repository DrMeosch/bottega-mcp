"""The database: migrations at startup (once, under a lock, each in its own transaction), a clear refusal
when the database cannot be reached, and the pool's per-statement limits."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import anyio
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bottega_mcp import db as database
from bottega_mcp.db import Database, StartupError, migration_files, prepare


def tables(url: str) -> set[str]:
    with psycopg.connect(url) as connection:
        cursor = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        return {row[0] for row in cursor.fetchall()}


def applied(url: str) -> list[str]:
    with psycopg.connect(url) as connection:
        return [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY 1")]


@pytest.mark.anyio
async def test_the_migrations_are_applied_once_and_recorded(database_url, caplog):
    with caplog.at_level("INFO", logger="bottega_mcp.db"):
        await prepare(database_url)
    assert {"result", "job", "schema_migrations"} <= tables(database_url)
    assert applied(database_url) == [path.stem for path in migration_files()]
    assert "applied database migration" in caplog.text

    caplog.clear()
    with caplog.at_level("INFO", logger="bottega_mcp.db"):
        await prepare(database_url)
    assert "applied database migration" not in caplog.text
    assert applied(database_url) == [path.stem for path in migration_files()]


@pytest.mark.anyio
async def test_servers_that_start_together_migrate_one_after_the_other(database_url):
    async with anyio.create_task_group() as tasks:
        for _ in range(4):
            tasks.start_soon(prepare, database_url)
    assert applied(database_url) == [path.stem for path in migration_files()]


@pytest.mark.anyio
async def test_a_failing_migration_is_rolled_back_and_not_recorded(database_url, tmp_path, monkeypatch):
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "0001_first.sql").write_text("CREATE TABLE first (id int);")
    (directory / "0002_broken.sql").write_text("CREATE TABLE second (id int);\nSELECT * FROM missing;")
    monkeypatch.setattr(database, "MIGRATIONS_DIR", directory)

    with pytest.raises(StartupError, match=r"^cannot migrate the database: .*missing"):
        await prepare(database_url)
    assert applied(database_url) == ["0001_first"]
    assert "second" not in tables(database_url)

    (directory / "0002_broken.sql").write_text("CREATE TABLE second (id int);")
    await prepare(database_url)
    assert applied(database_url) == ["0001_first", "0002_broken"]
    assert {"first", "second"} <= tables(database_url)


@pytest.mark.anyio
async def test_an_unreachable_database_is_refused_after_the_retry_window_without_the_password():
    url = f"postgresql://media:very-secret-password@127.0.0.1:{closed_port()}/media"
    begun = time.monotonic()
    with pytest.raises(StartupError) as raised:
        await prepare(url, connect_seconds=1.5)
    assert 1 <= time.monotonic() - begun < 10
    message = str(raised.value)
    assert message.startswith("cannot connect to the database: ")
    assert "very-secret-password" not in message


@pytest.mark.anyio
async def test_the_pool_limits_statements_and_keeps_the_options_of_the_url(database_url):
    db = Database(database_url)
    await db.open()
    try:
        async with db.connection() as connection:
            timeout = await (await connection.execute("SHOW statement_timeout")).fetchone()
            lock = await (await connection.execute("SHOW lock_timeout")).fetchone()
            schema = await (await connection.execute("SELECT current_schema()")).fetchone()
        assert timeout == (f"{database.STATEMENT_TIMEOUT_MS // 1000}s",)
        assert lock == (f"{database.LOCK_TIMEOUT_MS // 1000}s",)
        # The tests give every connection its own schema in the URL's options.
        assert schema is not None
        assert schema[0].startswith("test_")
        assert await db.ping()
    finally:
        await db.close()
    assert not await Database(database_url).ping()  # not migrated and opened yet


@pytest.mark.anyio
async def test_a_role_that_owns_only_its_schema_can_start_the_server(database_server):
    role = f"media_test_{secrets.token_hex(4)}"
    schema = role
    with psycopg.connect(database_server, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'pw' NOCREATEROLE NOCREATEDB")
        admin.execute(f"CREATE SCHEMA {schema} AUTHORIZATION {role}")
    try:
        url = make_conninfo(database_server, user=role, password="pw", options=f"-csearch_path={schema}")
        await prepare(url, connect_seconds=5)
        assert "result" in tables(url)
    finally:
        with psycopg.connect(database_server, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")
            admin.execute(f"DROP ROLE {role}")


@pytest.mark.anyio
async def test_a_malformed_url_stops_the_start_without_showing_the_password():
    with pytest.raises(StartupError) as refused:
        await prepare("postgresql://media:se cret@127.0.0.1/media", connect_seconds=1)
    assert "cret" not in str(refused.value)


def test_the_server_refuses_to_start_without_a_database_url():
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("BOTTEGA_MCP_") and key not in ("CI",)
    }
    env.update(
        BOTTEGA_MCP_GATEWAY_URL="http://127.0.0.1:9/v1",
        BOTTEGA_MCP_DEFAULT_MODEL="m",
        BOTTEGA_MCP_OPENWEBUI_URL="http://127.0.0.1:9",
        PYTHONPATH=os.pathsep.join([str(Path(database.__file__).parents[1]), env.get("PYTHONPATH", "")]),
    )
    run = subprocess.run(
        [sys.executable, "-m", "bottega_mcp"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 2
    assert "BOTTEGA_MCP_DATABASE_URL is required" in run.stderr
    assert "README" in run.stderr


def closed_port() -> int:
    """A local port nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.anyio
async def test_the_caller_migration_keeps_earlier_rows_and_names_their_tool(database_url, monkeypatch):
    first, *later = migration_files()
    monkeypatch.setattr(database, "migration_files", lambda: [first])
    await prepare(database_url)
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO job (id, user_id, tool, arguments, state, created_at, heartbeat_at) "
            "VALUES ('job_1', 'u', 'edit_image', '{}', 'succeeded', now(), now())"
        )
        connection.execute(
            "INSERT INTO result (handle, kind, user_id, model, size_bytes, file_name, mime_type, created_at, "
            "expires_at, cost, job_id) VALUES "
            "('img_0000000001', 'image', 'u', 'm', 1, 'f', 'image/png', now(), now(), 0.5, 'job_1'), "
            "('img_0000000002', 'image', 'u', 'm', 1, 'f', 'image/png', now(), now(), NULL, NULL)"
        )
    monkeypatch.setattr(database, "migration_files", lambda: [first, *later])
    await prepare(database_url)
    with psycopg.connect(database_url) as connection:
        rows = connection.execute("SELECT handle, tool, caller, cost FROM result ORDER BY handle").fetchall()
        [job] = connection.execute("SELECT caller, error_kind FROM job").fetchall()
    assert [(handle, tool, caller) for handle, tool, caller, _ in rows] == [
        ("img_0000000001", "edit_image", None),
        ("img_0000000002", None, None),
    ]
    assert float(rows[0][3]) == 0.5
    assert job == (None, None)


# --- one server per database ------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_second_server_on_the_database_refuses_to_start(database_url, monkeypatch):
    monkeypatch.setattr(database, "INSTANCE_WAIT_SECONDS", 0.2)
    first, second = Database(database_url), Database(database_url)
    await first.open()
    try:
        with pytest.raises(StartupError, match="another bottega-mcp server is running"):
            await second.open()
        assert first.held
        assert not second.held
    finally:
        await second.close()
        await first.close()


@pytest.mark.anyio
async def test_a_second_server_starts_once_the_first_stopped(database_url):
    first, second = Database(database_url), Database(database_url)
    await first.open()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(second.open)
        await anyio.sleep(0.3)
        assert not second.held
        await first.close()
    assert second.held
    await second.close()


@pytest.mark.anyio
async def test_the_database_probes_the_connection_that_holds_the_lock(database_url):
    db = Database(database_url)
    await db.open()
    try:
        assert db._instance is not None
        cursor = await db._instance.execute(
            "SELECT current_setting('tcp_keepalives_idle')::int "
            "+ current_setting('tcp_keepalives_count')::int * current_setting('tcp_keepalives_interval')::int"
        )
        [(seconds,)] = await cursor.fetchall()
        assert 0 < seconds <= 300
    finally:
        await db.close()


@pytest.mark.anyio
async def test_only_another_server_takes_the_lock_over_not_this_servers_lost_session(database_url):
    db, other = Database(database_url), Database(database_url)
    await db.open()
    lost = db._instance
    assert lost is not None
    try:
        # As after a partition: the server gave the connection up, the database still keeps its session.
        db._instance, db._held = None, False
        await db.hold()
        assert not db.taken
        await db._release()
        await lost.close()
        await other.open()
        await db.hold()
        assert db.taken
    finally:
        await other.close()
        await db.close()


@pytest.mark.anyio
async def test_the_lock_is_taken_again_after_the_connection_is_lost(database_url):
    db = Database(database_url)
    await db.open()
    try:
        async with db.connection() as connection:
            await connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' "
                "AND classid = %s AND objid = (hashtext(current_schema())::bigint & 4294967295)::oid",
                (database.INSTANCE_LOCK_ID,),
            )
        await db.hold()
        assert not db.held
        await db.hold()
        assert db.held
    finally:
        await db.close()
