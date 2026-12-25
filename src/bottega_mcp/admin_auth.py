"""The admin account of the admin pages (/images/admin/): its password check, its sign-ins and its sessions.

There is one account, configured by BOTTEGA_MCP_ADMIN_USERNAME and BOTTEGA_MCP_ADMIN_PASSWORD_HASH (the Argon2
hash of its password, in the PHC string format, which `python -m bottega_mcp hash-password` prints). The
password itself is never configured anywhere.

A sign-in checks the password against the hash in a worker thread, at most MAX_PASSWORD_CHECKS at once (each
check holds the hash's memory), and checks it also for a wrong username, so that the answer takes as long
either way. Sign-ins are counted per client in this process (the peer address of the connection, which
uvicorn takes from X-Forwarded-For only for the proxies it trusts; an IPv6 client by its /64): after
MAX_FAILURES failed sign-ins of one client within FAILURE_WINDOW_SECONDS (a check that has not finished counts
as one), every sign-in of that client is refused until the window has room again. While MAX_WAITING_CHECKS
checks wait, a new sign-in is answered busy at once.

A sign-in that succeeds opens a session: a random token for the cookie, of which the table `admin_session`
keeps only the sha256, so that the database never holds a token that opens a session. A session ends
`lifetime` after the sign-in (never renewed) or at sign-out, which deletes its row, and is kept in the
database, so that it survives a restart. It is opened for the account's fingerprint (a sha256 over the
username and the password hash): a session of another fingerprint is not valid, so a changed username or
hash ends every earlier session.

The forms of the admin pages carry a token derived with the link signing key from the session (the sign-in
form: from a random nonce in a cookie of its own), compared in constant time, and a post is refused when the
browser says it comes from another site (`cross_site`).
"""

from __future__ import annotations

import argparse
import collections
import getpass
import hashlib
import hmac
import ipaddress
import logging
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from starlette.requests import Request

from .db import Database, utc

logger = logging.getLogger(__name__)

# The cookie that holds the session's token, and the one that holds the sign-in form's nonce. Both are
# `__Host-` cookies: Secure, Path=/, no Domain, so no other host and no plain-HTTP page can set them.
SESSION_COOKIE = "__Host-bottega_mcp_admin"
SIGN_IN_COOKIE = "__Host-bottega_mcp_admin_sign_in"
# How long a sign-in form may be sent after it was shown.
SIGN_IN_FORM_SECONDS = 3600
# Failed sign-ins of one client: at most this many within the window, then every sign-in of that client is
# refused until the window has room again.
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 15 * 60.0
# Every answer to a sign-in is sent no earlier than this after the request came.
SIGN_IN_DELAY_SECONDS = 1.0
# How many passwords are checked at once, and how many sign-ins may wait for a check.
MAX_PASSWORD_CHECKS = 2
MAX_WAITING_CHECKS = 8
# The longest username and password a sign-in takes (a longer password could never sign in).
MAX_CREDENTIAL_CHARS = 1024
MIN_PASSWORD_CHARS = 12
# How often a session's last use is written.
LAST_SEEN_SECONDS = 60.0
# An IPv6 client counts by its network of this size, since one host may hold all of it.
IPV6_CLIENT_PREFIX = 64

# The site of a form post, as the browser says it in Sec-Fetch-Site: a post from these is not cross-site.
SAME_SITE = frozenset({"same-origin", "none"})
DEFAULT_PORTS = {"http": "80", "https": "443"}


class SignInLimited(Exception):
    """Too many sign-ins of the client failed lately; `retry_after` is when one is checked again (seconds)."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("too many failed sign-ins")
        self.retry_after = max(1, int(retry_after + 0.999))


class SignInBusy(Exception):
    """Too many sign-ins wait for a password check, or one of the client is being checked; a sign-in a few
    seconds later is checked."""


@dataclass(frozen=True)
class AdminSession:
    """A session of the admin account. `key` is the sha256 of its token (the row's key), which the forms are
    bound to."""

    key: str
    username: str
    created_at: float
    expires_at: float

    @property
    def actor(self) -> str:
        """Who acts, as a pin or a delete records it."""
        return f"admin-account:{self.username}"


def token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def fingerprint(username: str, password_hash: str) -> str:
    """What a session is opened for: a new username or password hash makes another."""
    return hashlib.sha256(f"admin-account\0{username}\0{password_hash}".encode()).hexdigest()


def _same(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def client_of(request: Request) -> str:
    """The client a sign-in counts against: the peer address (uvicorn's, which is the X-Forwarded-For address
    only for the proxies it trusts), an IPv6 one by its /64 (an IPv4 address written as IPv6 is that IPv4)."""
    address = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return address or "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, IPV6_CLIENT_PREFIX), strict=False))
    return str(ip)


def cross_site(request: Request) -> bool:
    """Whether a form post comes from another site: a Sec-Fetch-Site other than same-origin or none, or, from
    a browser that sends no Sec-Fetch-Site, an Origin that is missing or names another host than Host."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site.strip().lower() not in SAME_SITE
    origin = request.headers.get("origin", "").strip()
    host = request.headers.get("host", "").strip().lower()
    if not origin or origin == "null" or not host:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return True
    if parts.scheme not in DEFAULT_PORTS or not parts.netloc:
        return True
    netloc = parts.netloc.lower()
    default = ":" + DEFAULT_PORTS[parts.scheme]
    return netloc.removesuffix(default) != host.removesuffix(default)


class AdminAccount:
    """The one admin account: its sign-ins, its sessions (in the database) and the tokens of its forms."""

    def __init__(
        self,
        username: str,
        password_hash: str,
        *,
        db: Database,
        key: bytes,
        lifetime_seconds: float,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.username = username
        self._hash = password_hash
        self._db = db
        self._key = key
        self.lifetime_seconds = lifetime_seconds
        self._clock = clock
        self._monotonic = monotonic
        self._hasher = PasswordHasher()
        self._checks = anyio.Semaphore(MAX_PASSWORD_CHECKS)
        self.account = fingerprint(username, password_hash)
        # The failed sign-ins in the window, oldest first, with their client; how many each client has there.
        self._failures: collections.deque[tuple[float, str]] = collections.deque()
        self._failed: collections.Counter[str] = collections.Counter()
        # The sign-ins whose password check has not finished (running or waiting), by client.
        self._checking: collections.Counter[str] = collections.Counter()

    # --- sign-in ---------------------------------------------------------------------------------------

    def limited(self, client: str) -> float | None:
        """How long until a sign-in of `client` is checked again; None when it is checked now."""
        now = self._monotonic()
        while self._failures and self._failures[0][0] <= now - FAILURE_WINDOW_SECONDS:
            _, gone = self._failures.popleft()
            self._failed[gone] -= 1
            if not self._failed[gone]:
                del self._failed[gone]
        if self._failed[client] + self._checking[client] < MAX_FAILURES:
            return None
        # The window has room again when the oldest failure of the client leaves it.
        oldest = next((when for when, who in self._failures if who == client), now)
        return max(1.0, oldest + FAILURE_WINDOW_SECONDS - now)

    async def sign_in(self, username: str, password: str, *, client: str) -> tuple[str, AdminSession] | None:
        """A new session and the token of its cookie, for the right username and password; else None.

        Raises SignInLimited while too many sign-ins of `client` failed lately, SignInBusy while a check of
        that client has not finished or too many wait. DatabaseUnavailable when the session cannot be kept.
        """
        retry = self.limited(client)
        if retry is not None:
            raise SignInLimited(retry)
        if self._checking[client] or self._checking.total() >= MAX_PASSWORD_CHECKS + MAX_WAITING_CHECKS:
            raise SignInBusy
        self._checking[client] += 1
        try:
            async with self._checks:
                right_password = await anyio.to_thread.run_sync(self._verify, password[:MAX_CREDENTIAL_CHARS])
        finally:
            self._checking[client] -= 1
            if not self._checking[client]:
                del self._checking[client]
        right_username = _same(self.username, username[:MAX_CREDENTIAL_CHARS])
        if not (right_username and right_password):
            self._failures.append((self._monotonic(), client))
            self._failed[client] += 1
            return None
        token = secrets.token_urlsafe(32)
        now = self._clock()
        session = AdminSession(token_key(token), self.username, now, now + self.lifetime_seconds)
        async with self._db.connection() as connection:
            await connection.execute("DELETE FROM admin_session WHERE expires_at <= %s", (utc(now),))
            await connection.execute(
                "INSERT INTO admin_session (token_sha256, account, created_at, expires_at, last_seen_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (session.key, self.account, utc(now), utc(session.expires_at), utc(now)),
            )
        return token, session

    def _verify(self, password: str) -> bool:
        try:
            return self._hasher.verify(self._hash, password)
        except VerificationError, InvalidHashError:
            return False

    # --- sessions --------------------------------------------------------------------------------------

    async def session(self, token: str | None) -> AdminSession | None:
        """The session the cookie's `token` opens: one that has not ended and was opened for this account.
        DatabaseUnavailable when the database is away."""
        if not token or len(token) > 256:
            return None
        key = token_key(token)
        now = self._clock()
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "SELECT account, created_at, expires_at, last_seen_at FROM admin_session "
                "WHERE token_sha256 = %s AND expires_at > %s",
                (key, utc(now)),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            account, created_at, expires_at, last_seen_at = row
            if not _same(self.account, account):
                # Opened before the username or the password hash changed: it ends now, for good.
                await connection.execute("DELETE FROM admin_session WHERE token_sha256 = %s", (key,))
                return None
            if now - last_seen_at.timestamp() >= LAST_SEEN_SECONDS:
                await connection.execute(
                    "UPDATE admin_session SET last_seen_at = %s WHERE token_sha256 = %s", (utc(now), key)
                )
        return AdminSession(key, self.username, created_at.timestamp(), expires_at.timestamp())

    async def session_of(self, request: Request) -> AdminSession | None:
        """The admin session of a request (its cookie), or None. This is the one check every admin route
        makes; a route of another surface that the admin account may use calls it too. DatabaseUnavailable
        when the database is away."""
        return await self.session(request.cookies.get(SESSION_COOKIE))

    async def sign_out(self, session: AdminSession) -> None:
        async with self._db.connection() as connection:
            await connection.execute("DELETE FROM admin_session WHERE token_sha256 = %s", (session.key,))

    async def purge(self) -> None:
        """Delete the sessions that have ended: expired, or opened before the username or the password hash
        changed. DatabaseUnavailable when the database is away."""
        async with self._db.connection() as connection:
            await connection.execute(
                "DELETE FROM admin_session WHERE expires_at <= %s OR account <> %s",
                (utc(self._clock()), self.account),
            )

    def remaining(self, session: AdminSession) -> int:
        """The seconds left of a session, for its cookie's Max-Age."""
        return max(0, int(session.expires_at - self._clock()))

    # --- form tokens -----------------------------------------------------------------------------------

    def form_token(self, session: AdminSession) -> str:
        """The token every form of a session's pages carries."""
        return self._mac(f"admin-form\0{session.key}")

    def form_ok(self, session: AdminSession, value: str) -> bool:
        return _same(self.form_token(session), value)

    def sign_in_token(self, nonce: str) -> str:
        """The token the sign-in form carries, bound to the nonce of its cookie."""
        return self._mac(f"admin-sign-in\0{nonce}")

    def sign_in_ok(self, nonce: str | None, value: str) -> bool:
        if not nonce or len(nonce) > 256:
            return False
        return _same(self.sign_in_token(nonce), value)

    def _mac(self, message: str) -> str:
        return hmac.new(self._key, message.encode(), hashlib.sha256).hexdigest()


# --- python -m bottega_mcp hash-password --------------------------------------------------------------------


def read_password() -> str:
    """The password: asked for twice at a terminal (not shown), else the first line of the standard input."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != password:
        raise SystemExit("bottega-mcp: the two passwords differ")
    return password


def hash_password(argv: list[str]) -> None:
    """Print the Argon2 hash of a password for BOTTEGA_MCP_ADMIN_PASSWORD_HASH. The password never comes from
    the arguments, which other users of the machine can see."""
    parser = argparse.ArgumentParser(
        prog="python -m bottega_mcp hash-password",
        description="Print the Argon2 hash (PHC string) of the admin password for "
        "BOTTEGA_MCP_ADMIN_PASSWORD_HASH. The password is asked for twice at a terminal, without echo, or "
        "read from the first line of the standard input.",
    )
    if any(argument not in ("-h", "--help") for argument in argv):
        # Not argparse's error, which would repeat the arguments: one of them may be the password.
        print(
            "bottega-mcp: hash-password takes no arguments: it asks for the password, or reads it from the "
            "standard input",
            file=sys.stderr,
        )
        raise SystemExit(2)
    parser.parse_args(argv)
    password = read_password()
    if len(password) < MIN_PASSWORD_CHARS:
        raise SystemExit(f"bottega-mcp: the password must have at least {MIN_PASSWORD_CHARS} characters")
    if len(password) > MAX_CREDENTIAL_CHARS:
        raise SystemExit(f"bottega-mcp: the password must have at most {MAX_CREDENTIAL_CHARS} characters")
    print(PasswordHasher().hash(password))
