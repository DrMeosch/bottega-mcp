"""Run the server: python -m media_mcp"""

from __future__ import annotations

import logging
import sys

import uvicorn

from .app import create_app
from .config import ConfigError, Settings
from .store import StoreDirectoryError


def main() -> None:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"media-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )
    if settings.log_level != "DEBUG":
        # Per-request lines from the HTTP client and the MCP transport carry nothing an operator needs.
        for name in ("httpx2", "httpcore2", "mcp.server.streamable_http"):
            logging.getLogger(name).setLevel(logging.WARNING)
    try:
        app = create_app(settings)
    except StoreDirectoryError as exc:
        print(f"media-mcp: MEDIA_MCP_STORE_DIR: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104 - a container service listens on all interfaces
        port=settings.port,
        workers=1,
        # Access logs would record signed download links; the tools log one line per call instead.
        access_log=False,
        server_header=False,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
