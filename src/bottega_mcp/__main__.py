"""Run the server: python -m bottega_mcp

`python -m bottega_mcp hash-password` prints the Argon2 hash of the admin password instead (see admin_auth).
"""

from __future__ import annotations

import contextlib
import logging
import sys

import anyio
import uvicorn

from .admin_auth import hash_password
from .app import create_app
from .config import ConfigError, Settings
from .db import StartupError, prepare
from .store import StoreDirectoryError

# How long a server that another one took over from waits for its open connections.
TAKEN_OVER_CLOSE_SECONDS = 5


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hash-password"]:
        hash_password(argv[1:])
        return
    if argv:
        print("usage: python -m bottega_mcp [hash-password]", file=sys.stderr)
        raise SystemExit(2)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"bottega-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )
    if settings.log_level != "DEBUG":
        # Per-request lines from the HTTP client and the MCP transport carry nothing an operator needs.
        for name in ("httpx2", "httpcore2", "mcp.server.streamable_http"):
            logging.getLogger(name).setLevel(logging.WARNING)
    taken_over = False

    def stop() -> None:
        nonlocal taken_over
        taken_over = True
        # Nothing else ends this process, and a client that stopped reading would keep it open.
        server.config.timeout_graceful_shutdown = TAKEN_OVER_CLOSE_SECONDS
        server.should_exit = True

    try:
        app = create_app(settings, stop=stop)
    except StoreDirectoryError as exc:
        print(f"bottega-mcp: BOTTEGA_MCP_STORE_DIR: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        # Reach and migrate the database before serving, so that a wrong URL or password is one clear line.
        anyio.run(lambda: prepare(settings.database_url))
    except StartupError as exc:
        print(f"bottega-mcp: BOTTEGA_MCP_DATABASE_URL: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",  # noqa: S104 - a container service listens on all interfaces
            port=settings.port,
            # Access logs would record signed download links; the tools log one line per call instead.
            access_log=False,
            server_header=False,
            log_level=settings.log_level.lower(),
        )
    )
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        raise SystemExit(3)
    if taken_over:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
