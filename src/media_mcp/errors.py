"""Tool errors with a kind, so that every surface answers a refusal the same way.

A tool refuses or fails by raising ToolFailure (a ToolError of the MCP SDK). MCP answers it as a tool
error with its message; REST answers the same message with the HTTP status of its kind. A plain
ToolError counts as `invalid`.
"""

from __future__ import annotations

from typing import Literal

from mcp.server.mcpserver.exceptions import ToolError

Kind = Literal[
    "invalid",
    "forbidden",
    "not_found",
    "conflict",
    "too_large",
    "refused",
    "rate_limited",
    "internal",
    "gateway",
    "unavailable",
    "gateway_timeout",
    "storage",
]

# The HTTP status that REST answers for each kind.
STATUS: dict[Kind, int] = {
    "invalid": 400,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "too_large": 413,
    # A model refused the request for its content policy.
    "refused": 422,
    "rate_limited": 429,
    "internal": 500,
    "gateway": 502,
    "unavailable": 503,
    "gateway_timeout": 504,
    "storage": 507,
}


class ToolFailure(ToolError):
    """A tool call that was refused or failed. The message is safe to show to the caller."""

    def __init__(self, message: str, kind: Kind = "invalid") -> None:
        super().__init__(message)
        self.kind: Kind = kind


def kind_of(exc: BaseException) -> Kind:
    """The kind of a tool error: its own, or `invalid` for a plain ToolError."""
    return exc.kind if isinstance(exc, ToolFailure) else "invalid"


def kind_named(name: str | None, default: Kind = "internal") -> Kind:
    """A kind as stored in a row, or `default` when it is unknown (an older row has none)."""
    return name if name in STATUS else default  # type: ignore[return-value]
