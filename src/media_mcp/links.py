"""Signed links: the download link of a result, and each user's personal gallery link."""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
import time
from collections.abc import Callable, Iterator, Mapping

from .db import Database
from .store import StoredMedia

# Where the gallery pages are served: under the route of the download links, so that a reverse proxy that
# forwards /images/ serves them too.
GALLERY_PATH = "/images/gallery"

GALLERY_LINK_SECONDS = 30 * 86400

# An expiry is ASCII digits only, at most 12 (Unix seconds), so that parsing one stays cheap.
_EXPIRY = re.compile(r"[0-9]{1,12}")

_BASE64URL = re.compile(r"[A-Za-z0-9_-]{1,400}")


class LinkSigner:
    """Signed, expiring links (only when a public URL is configured): download links to stored results,
    and each user's gallery link. One key signs both, each with its own message, so that neither can stand
    for the other.

    A gallery token is `<user id, base64url>.<expiry, Unix seconds>.<HMAC-SHA256, base64url>`. It names one
    user and works until its expiry, also after a restart, as long as the key is kept, unless the user ended
    all earlier links: `generations` says how often each user did (kept by `GalleryGenerations`).
    """

    def __init__(
        self,
        public_url: str,
        secret: bytes,
        *,
        gallery_seconds: float = GALLERY_LINK_SECONDS,
        generations: Mapping[str, int] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._generations: Mapping[str, int] = {} if generations is None else generations
        self._public_url = public_url.rstrip("/")
        self._secret = secret
        self._gallery_seconds = max(2, int(gallery_seconds))
        self._clock = clock

    def url(self, entry: StoredMedia) -> str:
        expires = int(entry.expires_at)
        if entry.pinned:
            # A pinned result outlives its expiry: its link lasts as long as a gallery link.
            expires = max(expires, self._current_expiry())
        return (
            f"{self._public_url}/images/{entry.handle}?exp={expires}&sig={self._sign(entry.handle, expires)}"
        )

    def verify(self, handle: str, expires: str, signature: str) -> bool:
        if not _EXPIRY.fullmatch(expires) or int(expires) < self._clock():
            return False
        return _same(self._sign(handle, int(expires)), signature)

    def _sign(self, handle: str, expires: int) -> str:
        return hmac.new(self._secret, f"{handle}:{expires}".encode(), hashlib.sha256).hexdigest()

    # --- gallery links ---------------------------------------------------------------------------------

    def gallery_url(self, user_id: str, *, fresh: bool = False) -> tuple[str, float]:
        """The gallery link of `user_id` and its expiry.

        The current link is the same for every answer of a period of half the link's lifetime, so that
        answers do not change it each time, and always has more than half of its lifetime left. A `fresh`
        link has the whole lifetime from now. Links made before keep working until their own expiry.
        """
        now = self._clock()
        expires = math.ceil(now + self._gallery_seconds) if fresh else self._current_expiry()
        return f"{self._public_url}{GALLERY_PATH}/{self.gallery_token(user_id, expires)}/", expires

    def gallery_token(self, user_id: str, expires: int) -> str:
        user = base64.urlsafe_b64encode(user_id.encode()).rstrip(b"=").decode()
        return f"{user}.{expires}.{self._gallery_mac(user_id, expires)}"

    def gallery_user(self, token: str) -> str | None:
        """The user a gallery token names, when it is genuine and not expired; else None."""
        parts = token.split(".")
        if len(parts) != 3:
            return None
        user, expires, mac = parts
        if not (_BASE64URL.fullmatch(user) and _EXPIRY.fullmatch(expires)):
            return None
        try:
            user_id = base64.urlsafe_b64decode(user + "=" * (-len(user) % 4)).decode()
        except ValueError:
            return None
        if not _same(self._gallery_mac(user_id, int(expires)), mac):
            return None
        return user_id if int(expires) >= self._clock() else None

    def form_token(self, gallery_token: str, handle: str) -> str:
        """The token a form of a gallery page carries, bound to the gallery link and to one result."""
        message = f"gallery-form\0{gallery_token}\0{handle}".encode()
        return _base64url(hmac.new(self._secret, message, hashlib.sha256).digest())

    def check_form_token(self, gallery_token: str, handle: str, value: str) -> bool:
        return _same(self.form_token(gallery_token, handle), value)

    def _current_expiry(self) -> int:
        half = self._gallery_seconds // 2
        return (int(self._clock()) // half + 2) * half

    def _gallery_mac(self, user_id: str, expires: int) -> str:
        message = f"gallery\0{user_id}\0{expires}"
        if generation := self._generations.get(user_id, 0):
            message += f"\0{generation}"
        return _base64url(hmac.new(self._secret, message.encode(), hashlib.sha256).digest())


class GalleryGenerations(Mapping[str, int]):
    """How often each user has ended all their earlier gallery links: the table `gallery_generation`, held in
    memory too (one server works on a database at a time)."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._generations: dict[str, int] = {}

    def __getitem__(self, user_id: str) -> int:
        return self._generations[user_id]

    def __iter__(self) -> Iterator[str]:
        return iter(self._generations)

    def __len__(self) -> int:
        return len(self._generations)

    async def load(self) -> None:
        async with self._db.connection() as connection:
            cursor = await connection.execute("SELECT user_id, generation FROM gallery_generation")
            self._generations = dict(await cursor.fetchall())

    async def end_links(self, user_id: str) -> None:
        """End every gallery link of the user made until now. DatabaseUnavailable when that cannot be written,
        and then nothing changed."""
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                "INSERT INTO gallery_generation (user_id, generation, changed_at) VALUES (%s, 1, now()) "
                "ON CONFLICT (user_id) DO UPDATE SET generation = gallery_generation.generation + 1, "
                "changed_at = now() RETURNING generation",
                (user_id,),
            )
            row = await cursor.fetchone()
        if row is not None:
            self._generations[user_id] = row[0]


def _same(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
