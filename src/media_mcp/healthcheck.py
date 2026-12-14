"""Container health check: python -m media_mcp.healthcheck"""

from __future__ import annotations

import os
import sys
import urllib.request


def main() -> int:
    port = os.environ.get("MEDIA_MCP_PORT", "8000").strip() or "8000"
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/healthz", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except OSError, ValueError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
