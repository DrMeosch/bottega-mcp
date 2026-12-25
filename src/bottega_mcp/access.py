"""Client tokens for the REST routes, and the Open WebUI user a forwarded JWT names.

The MCP endpoint takes the user's own Open WebUI token (`app.SessionAuth`). The REST routes take a client
token of bottega-mcp instead, from one of three lists, each a comma list of named tokens:

- `BOTTEGA_MCP_TOKENS` (`name:token`): a service, such as Open WebUI's tool server connection. It acts for
  the user that the signed `X-OpenWebUI-User-Jwt` header names (Open WebUI sends it with
  ENABLE_FORWARD_USER_INFO_HEADERS and FORWARD_USER_INFO_HEADER_JWT_SECRET; bottega-mcp verifies it with
  BOTTEGA_MCP_OPENWEBUI_JWT_SECRET). Without that header it acts for nobody, and a tool refuses.
- `BOTTEGA_MCP_USER_TOKENS` (`name:token:user`): a personal token, bound to one Open WebUI user id. It acts
  for that user, whatever header it sends.
- `BOTTEGA_MCP_ADMIN_TOKENS` (`name:token`): an admin, who sees and manages every user's results and jobs.
  It acts for the user a valid JWT names, if any (a generation needs one).

All three are empty by default: REST is off, and only the probes, the metrics and the documentation
answer. A token is never logged; the name of its entry is.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .openwebui import ACTIVE_ROLES, USER_ID

Role = Literal["service", "user", "admin"]

# Variable name per role, without the BOTTEGA_MCP_ prefix.
TOKEN_VARIABLES: dict[Role, str] = {"service": "TOKENS", "user": "USER_TOKENS", "admin": "ADMIN_TOKENS"}
TOKEN_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
# A token is at least this long, and has no separator or white space in it.
MIN_TOKEN_CHARS = 16
TOKEN_TEXT = re.compile(r"[^\s,:]+")

JWT_HEADER = "X-OpenWebUI-User-Jwt"


class TokenConfigError(ValueError):
    """A token list is invalid. The message names variables and entry names, never a token."""


@dataclass(frozen=True)
class ClientToken:
    role: Role
    name: str
    token: str = field(repr=False)
    # The user of a personal token.
    user: str | None = None

    @property
    def label(self) -> str:
        """How rows and logs name the client: role and entry name, never the token."""
        return f"{self.role}:{self.name}"


def parse_tokens(env: Mapping[str, str], prefix: str) -> tuple[ClientToken, ...]:
    """The client tokens of the three variables. TokenConfigError for an invalid entry, a name used twice
    in one list, or a token given twice (also in two lists)."""
    tokens: list[ClientToken] = []
    for role, variable in TOKEN_VARIABLES.items():
        name_of_variable = prefix + variable
        parts = 3 if role == "user" else 2
        shape = "name:token:user" if role == "user" else "name:token"
        names: set[str] = set()
        for position, entry in enumerate((e.strip() for e in env.get(name_of_variable, "").split(",")), 1):
            if not entry:
                continue
            fields = [part.strip() for part in entry.split(":")]
            if len(fields) != parts:
                raise TokenConfigError(
                    f"{name_of_variable}: entry {position} is not {shape} (a comma list of {shape} entries)"
                )
            name, token = fields[0], fields[1]
            if not TOKEN_NAME.fullmatch(name):
                raise TokenConfigError(
                    f"{name_of_variable}: entry {position} has an invalid name: "
                    "1 to 64 letters, digits or ._-"
                )
            if len(token) < MIN_TOKEN_CHARS or not TOKEN_TEXT.fullmatch(token):
                raise TokenConfigError(
                    f"{name_of_variable}: the token of entry {position} must have at least {MIN_TOKEN_CHARS} "
                    "characters, without spaces, commas or colons"
                )
            user = fields[2] if role == "user" else None
            if user is not None and not USER_ID.fullmatch(user):
                raise TokenConfigError(
                    f"{name_of_variable}: the user of entry {position} is not an Open WebUI user id "
                    "(1 to 128 letters, digits, _ or -)"
                )
            if name in names:
                raise TokenConfigError(f"{name_of_variable}: the name {name!r} is used twice")
            names.add(name)
            tokens.append(ClientToken(role, name, token, user))
    for index, first in enumerate(tokens):
        for second in tokens[index + 1 :]:
            if hmac.compare_digest(first.token.encode(), second.token.encode()):
                raise TokenConfigError(
                    f"one token is given twice: {prefix}{TOKEN_VARIABLES[first.role]} ({first.name!r}) and "
                    f"{prefix}{TOKEN_VARIABLES[second.role]} ({second.name!r}); give every client a token of "
                    "its own, in one list only"
                )
    return tuple(tokens)


class TokenTable:
    """Finds the client token a request presents, comparing in constant time with every token."""

    def __init__(self, tokens: Iterable[ClientToken]) -> None:
        # Compared as SHA-256 digests: equal lengths, so the comparison time says nothing about a token.
        self._entries = [(_digest(token.token), token) for token in tokens]

    def __bool__(self) -> bool:
        return bool(self._entries)

    def find(self, presented: str) -> ClientToken | None:
        digest = _digest(presented)
        found = None
        for expected, token in self._entries:
            # Every token is compared, whether or not an earlier one matched.
            if hmac.compare_digest(digest, expected) and found is None:
                found = token
        return found


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def bearer(headers: Mapping[str, str]) -> str | None:
    """The token of an `Authorization: Bearer` header, or None."""
    scheme, _, token = headers.get("authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


# --- the forwarded Open WebUI user -------------------------------------------------------------------------


@dataclass(frozen=True)
class ForwardedUser:
    id: str
    role: str


class InvalidJwt(Exception):
    """The forwarded JWT does not verify, has expired, or names no usable user. The message is safe."""


def forwarded_user(token: str, secret: str, *, now: Callable[[], float] = time.time) -> ForwardedUser:
    """The user an HS256 JWT signed by Open WebUI with `secret` names (its `sub` claim). InvalidJwt when the
    signature or the algorithm is wrong, it has no `exp` or has expired, or the user is not usable."""
    claims = _verified_claims(token, secret, now=now)
    if claims is None:
        raise InvalidJwt(f"{JWT_HEADER} is invalid or expired")
    user_id = claims.get("sub") or claims.get("id")
    if not isinstance(user_id, str) or not USER_ID.fullmatch(user_id):
        raise InvalidJwt(f"{JWT_HEADER} names no valid user id (claim sub)")
    role = claims.get("role")
    role = role if isinstance(role, str) else "user"
    if role not in ACTIVE_ROLES:
        raise InvalidJwt(f"{JWT_HEADER} names an account that is not active")
    return ForwardedUser(user_id, role)


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _verified_claims(token: str, secret: str, *, now: Callable[[], float]) -> dict[str, Any] | None:
    try:
        header_part, payload_part, signature_part = token.strip().split(".")
        header = json.loads(_b64decode(header_part))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            return None
        expected = hmac.new(
            secret.encode(), f"{header_part}.{payload_part}".encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _b64decode(signature_part)):
            return None
        claims = json.loads(_b64decode(payload_part))
    except ValueError, RecursionError:  # binascii.Error is a ValueError
        return None
    if not isinstance(claims, dict):
        return None
    expires = claims.get("exp")
    if isinstance(expires, bool) or not isinstance(expires, int | float) or expires <= now():
        return None
    return claims


# --- local scrapes of /metrics -----------------------------------------------------------------------------

# The addresses that may read /metrics without a token: loopback, RFC 1918, IPv6 unique-local, link-local.
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)
# A request that went through a proxy carries one of these; a client can add them, never remove them.
FORWARDING_HEADERS = frozenset({b"forwarded", b"x-real-ip"})
FORWARDING_PREFIX = b"x-forwarded-"


def is_local_scrape(client: tuple[str, int] | None, raw_headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """Whether a request comes straight from a local address, not through a reverse proxy: its TCP peer is
    local and it carries no forwarding header (a proxy, itself local, adds one)."""
    if not client:
        return False
    try:
        address = ipaddress.ip_address(client[0].split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not any(address in network for network in LOCAL_NETWORKS):
        return False
    return not any(
        name.lower() in FORWARDING_HEADERS or name.lower().startswith(FORWARDING_PREFIX)
        for name, _ in raw_headers
    )
