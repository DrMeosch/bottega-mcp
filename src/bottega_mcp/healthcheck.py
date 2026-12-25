"""Container health check: python -m bottega_mcp.healthcheck

Asks /readyz: healthy once the database is migrated and the results are loaded, while the database
answers. (/healthz only says that the process serves HTTP.) The gateway check of /readyz is left out:
a gateway that is down makes the tool calls fail with a clear error, and restarting bottega-mcp would not
bring it back.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    port = os.environ.get("BOTTEGA_MCP_PORT", "8000").strip() or "8000"
    try:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/readyz", timeout=4) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:  # 503: some check failed, maybe only the gateway's
            with exc:
                body = exc.read()
        report = json.loads(body)
        return 0 if report["server"]["ok"] is True and report["database"]["ok"] is True else 1
    except OSError, ValueError, KeyError, TypeError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
