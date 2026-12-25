"""Configuration from environment variables.

Every setting is read from a `BOTTEGA_MCP_*` environment variable. The README lists them all.
Model names have no defaults in code: the deployment chooses them.
"""

from __future__ import annotations

import difflib
import logging
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args, overload

import psycopg
from argon2 import extract_parameters
from argon2.exceptions import InvalidHashError
from psycopg.conninfo import conninfo_to_dict

from .access import TOKEN_VARIABLES, ClientToken, TokenConfigError, parse_tokens
from .store import MIB, largest_result_bytes

logger = logging.getLogger(__name__)

PREFIX = "BOTTEGA_MCP_"
# The program's name until December 2026: its settings are refused, so are its store folders.
FORMER_PREFIX = "MEDIA_MCP_"
FORMER_STORE_DIR = "/var/cache/media-mcp"
FORMER_DEFAULT_STORE_DIR = "/var/tmp/media-mcp"  # noqa: S108 - only looked for, never used
# The largest image shown in the chat. A tool answer is one SSE event, and Open WebUI's MCP client
# rejects an event over 1 MiB. Base64 grows the image by 4/3, so 700 KiB of image is about 933 KiB,
# which leaves room for the JSON-RPC envelope and the text parts.
MAX_PREVIEW_BYTES = 700 * 1024
# Added to the longest call when BOTTEGA_MCP_JOB_WAIT_SECONDS is unset: reading the inputs, storing.
JOB_WAIT_MARGIN_SECONDS = 60.0
# A configured link signing key must be at least this long (for example 32 random bytes in hex: 64).
MIN_LINK_KEY_CHARS = 32
# The secret that verifies forwarded user JWTs must be at least this long.
MIN_JWT_SECRET_CHARS = 16
# A route is a model and at most one fallback.
MAX_ROUTE_MODELS = 2
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
# Read by the tests, not by the server.
OTHER_VARIABLES = frozenset({"TEST_DATABASE_URL"})
# The admin account's username: printable, without spaces, at most this long.
ADMIN_USERNAME = re.compile(r"[^\s\x00-\x1f\x7f]{1,64}")


class ConfigError(ValueError):
    """A required setting is missing or a value is invalid."""


def default_store_dir() -> str:
    """The store directory when none is configured: on disk (/var/tmp is not a tmpfs, which is memory)."""
    return "/var/tmp/bottega-mcp"  # noqa: S108 - the store checks that it owns the directory


@dataclass(frozen=True, kw_only=True)
class Settings:
    # Model gateway (any OpenAI-compatible API, base URL including the version path, e.g. .../v1)
    gateway_url: str
    gateway_api_key: str | None = field(default=None, repr=False)
    gateway_timeout: float = 180.0

    # Routing
    default_model: str
    quality_model: str | None = None
    mask_model: str | None = None
    mask_fallback_model: str | None = None
    fallback_model: str | None = None

    # Video generation: the generate_video tool is only offered when video_model is set
    video_model: str | None = None
    video_fallback_model: str | None = None
    video_timeout: float = 600.0  # one model's whole job: create, wait, download
    video_poll_interval: float = 10.0
    video_max_seconds: int = 8
    # Video capabilities beyond a prompt and a starting frame; empty: the argument or tool is not offered.
    # A last frame and reference images: the model for such a video, and optionally its fallback.
    video_last_frame_models: tuple[str, ...] = ()
    video_reference_models: tuple[str, ...] = ()
    video_max_reference_images: int = 3
    # Extending and remixing: the models whose videos the gateway can extend or remix (the model that made
    # a video does it).
    video_extend_models: tuple[str, ...] = ()
    video_remix_models: tuple[str, ...] = ()

    # Open WebUI (internal base URL, used to validate the user's token and fetch the user's files)
    openwebui_url: str
    openwebui_timeout: float = 30.0

    # PostgreSQL: the index of the results and the record of every tool call (job). The operator creates
    # the database and its role; the server creates and migrates only its own tables.
    database_url: str = field(repr=False)

    # Jobs: a call waits this long for its result before it answers with the job id (None: long enough
    # for a video and its fallback, so that an ordinary call answers with its result as before)
    job_wait_seconds: float | None = None
    # At shutdown, calls in flight that cannot be resumed get this long to end (keep it below the
    # container's stop grace period); videos the gateway already runs are resumed at the next start.
    shutdown_grace_seconds: float = 8.0
    # How many jobs one user may have running at once (0: no limit)
    max_running_jobs_per_user: int = 10

    # Result store: one file per result in store_dir, with an optional size cap and free-space reserve
    store_dir: str = field(default_factory=default_store_dir)
    store_ttl_seconds: float = 604800.0
    # How long the prompts of gone results and the arguments of ended jobs are kept, in days (0: for good)
    history_days: float = 0.0
    store_max_bytes: int = 0
    store_min_free_bytes: int = 5120 * 1024 * 1024
    max_image_bytes: int = 20 * 1024 * 1024
    max_input_images: int = 14
    max_video_bytes: int = 1024 * 1024 * 1024
    # How much the pinned results of every user may take together (0: half of the store's budget); never
    # the room the largest new result needs (see MediaStore.pin_limit)
    pin_max_bytes: int = 0

    # Preview returned to the chat when the full image is large
    preview_max_side: int = 1024
    preview_max_bytes: int = MAX_PREVIEW_BYTES

    # Optional download links to full images and to videos, signed with this key (made and kept in
    # store_dir when unset)
    public_url: str | None = None
    link_signing_key: str | None = field(default=None, repr=False)
    # How long a user's gallery link (signed with the same key) works
    gallery_link_days: float = 30.0

    # REST: the client tokens (none: REST is off), and the secret that verifies the user JWT Open WebUI
    # forwards (X-OpenWebUI-User-Jwt)
    client_tokens: tuple[ClientToken, ...] = field(default=(), repr=False)
    openwebui_jwt_secret: str | None = field(default=None, repr=False)

    # The admin account of the admin pages (/images/admin/): a username and the Argon2 hash of its password
    # (PHC string), both or neither (neither: there are no admin pages), and how long a sign-in lasts
    admin_username: str | None = None
    admin_password_hash: str | None = field(default=None, repr=False)
    admin_session_hours: float = 12.0

    # Server
    port: int = 8000
    log_level: LogLevel = "INFO"

    def __post_init__(self) -> None:
        if self.preview_max_bytes > MAX_PREVIEW_BYTES:
            logger.warning(
                "%sPREVIEW_MAX_KB is too large for a tool answer to fit in one SSE event; using %d",
                PREFIX,
                MAX_PREVIEW_BYTES // 1024,
            )
            object.__setattr__(self, "preview_max_bytes", MAX_PREVIEW_BYTES)

    @property
    def high_quality_model(self) -> str:
        return self.quality_model or self.default_model

    @property
    def job_wait(self) -> float:
        """How long a call waits for its job before it answers with the job id."""
        if self.job_wait_seconds is not None:
            return self.job_wait_seconds
        # A video and its fallback each take up to the video timeout; the margin covers the inputs.
        return 2 * max(self.video_timeout, self.gateway_timeout) + JOB_WAIT_MARGIN_SECONDS

    @property
    def makes_videos(self) -> bool:
        """Whether a video tool is configured (whether it is offered also needs a public URL)."""
        return bool(self.video_model or self.video_extend_models or self.video_remix_models)

    @property
    def largest_result_bytes(self) -> int:
        """The room the largest new result needs, which pins always leave free."""
        return largest_result_bytes(self.max_image_bytes, self.max_video_bytes if self.makes_videos else None)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        _check_former_settings(env)
        reader = _Reader(env)
        try:
            client_tokens = parse_tokens(env, PREFIX)
        except TokenConfigError as exc:
            raise ConfigError(str(exc)) from None
        settings = cls(
            gateway_url=reader.url("GATEWAY_URL", required=True),
            gateway_api_key=reader.text("GATEWAY_API_KEY"),
            gateway_timeout=reader.number("GATEWAY_TIMEOUT_SECONDS", 180.0),
            default_model=reader.text("DEFAULT_MODEL", required=True),
            quality_model=reader.text("QUALITY_MODEL"),
            mask_model=reader.text("MASK_MODEL"),
            mask_fallback_model=reader.text("MASK_FALLBACK_MODEL"),
            fallback_model=reader.text("FALLBACK_MODEL"),
            video_model=reader.text("VIDEO_MODEL"),
            video_fallback_model=reader.text("VIDEO_FALLBACK_MODEL"),
            video_timeout=reader.number("VIDEO_TIMEOUT_SECONDS", 600.0),
            video_poll_interval=reader.number("VIDEO_POLL_SECONDS", 10.0),
            video_max_seconds=int(reader.number("VIDEO_MAX_SECONDS", 8, minimum=1)),
            video_last_frame_models=reader.models("VIDEO_LAST_FRAME_MODELS", limit=MAX_ROUTE_MODELS),
            video_reference_models=reader.models("VIDEO_REFERENCE_MODELS", limit=MAX_ROUTE_MODELS),
            video_max_reference_images=int(reader.number("VIDEO_MAX_REFERENCE_IMAGES", 3, minimum=1)),
            video_extend_models=reader.models("VIDEO_EXTEND_MODELS"),
            video_remix_models=reader.models("VIDEO_REMIX_MODELS"),
            openwebui_url=reader.url("OPENWEBUI_URL", required=True),
            openwebui_timeout=reader.number("OPENWEBUI_TIMEOUT_SECONDS", 30.0),
            database_url=reader.database_url("DATABASE_URL"),
            job_wait_seconds=reader.optional_number("JOB_WAIT_SECONDS", minimum=0),
            shutdown_grace_seconds=reader.number("SHUTDOWN_GRACE_SECONDS", 8.0, minimum=0),
            max_running_jobs_per_user=int(reader.number("MAX_RUNNING_JOBS_PER_USER", 10, minimum=0)),
            store_dir=reader.text("STORE_DIR") or default_store_dir(),
            store_ttl_seconds=reader.number("STORE_TTL_SECONDS", 604800.0),
            history_days=reader.number("HISTORY_DAYS", 0, minimum=0),
            store_max_bytes=reader.megabytes("STORE_MAX_MB", 0, minimum=0),
            store_min_free_bytes=reader.megabytes("STORE_MIN_FREE_MB", 5120, minimum=0),
            max_image_bytes=reader.megabytes("MAX_IMAGE_MB", 20),
            max_input_images=int(reader.number("MAX_INPUT_IMAGES", 14, minimum=1)),
            max_video_bytes=reader.megabytes("MAX_VIDEO_MB", 1024),
            pin_max_bytes=reader.megabytes("PIN_MAX_MB", 0, minimum=0),
            preview_max_side=int(reader.number("PREVIEW_MAX_SIDE", 1024, minimum=64)),
            preview_max_bytes=int(
                reader.number("PREVIEW_MAX_KB", MAX_PREVIEW_BYTES / 1024, minimum=16) * 1024
            ),
            public_url=reader.url("PUBLIC_URL"),
            link_signing_key=reader.text("LINK_SIGNING_KEY"),
            client_tokens=client_tokens,
            openwebui_jwt_secret=reader.text("OPENWEBUI_JWT_SECRET"),
            gallery_link_days=reader.number("GALLERY_LINK_DAYS", 30.0),
            admin_username=reader.text("ADMIN_USERNAME"),
            admin_password_hash=reader.text("ADMIN_PASSWORD_HASH"),
            admin_session_hours=reader.number("ADMIN_SESSION_HOURS", 12.0, minimum=0.1, maximum=8760),
            port=int(reader.number("PORT", 8000, minimum=1, maximum=65535)),
            log_level=reader.log_level("LOG_LEVEL"),
        )
        reader.warn_unknown()
        if settings.link_signing_key is not None and len(settings.link_signing_key) < MIN_LINK_KEY_CHARS:
            raise ConfigError(f"{PREFIX}LINK_SIGNING_KEY must have at least {MIN_LINK_KEY_CHARS} characters")
        if (
            settings.openwebui_jwt_secret is not None
            and len(settings.openwebui_jwt_secret) < MIN_JWT_SECRET_CHARS
        ):
            raise ConfigError(
                f"{PREFIX}OPENWEBUI_JWT_SECRET must have at least {MIN_JWT_SECRET_CHARS} characters "
                "(the same value as Open WebUI's FORWARD_USER_INFO_HEADER_JWT_SECRET)"
            )
        _check_admin(settings)
        if not os.path.isabs(settings.store_dir):
            raise ConfigError(f"{PREFIX}STORE_DIR must be an absolute path")
        _check_former_store(settings.store_dir, configured=reader.text("STORE_DIR") is not None)
        if settings.store_max_bytes and settings.max_image_bytes > settings.store_max_bytes:
            raise ConfigError(f"{PREFIX}MAX_IMAGE_MB must not exceed {PREFIX}STORE_MAX_MB")
        if settings.store_max_bytes and settings.max_video_bytes > settings.store_max_bytes:
            raise ConfigError(f"{PREFIX}MAX_VIDEO_MB must not exceed {PREFIX}STORE_MAX_MB")
        _check_pins(settings)
        return settings


def _check_former_settings(env: Mapping[str, str]) -> None:
    """ConfigError that names every old setting (never a value): ignored, a forgotten limit would silently
    fall back to its default."""
    old = sorted(name for name, value in env.items() if name.startswith(FORMER_PREFIX) and value.strip())
    if old:
        raise ConfigError(
            f"old settings found: {', '.join(old)}. This program was called media-mcp; its settings now "
            f"start with {PREFIX} instead of {FORMER_PREFIX}. Rename or remove them"
        )


def _check_former_store(store_dir: str, *, configured: bool) -> None:
    """ConfigError when an old store folder is left behind (a volume still mounted at the image's, or the old
    default with no folder configured) and the store is elsewhere: the server would mark every result as
    expired, for good, and sign links with a new key."""
    if os.path.ismount(FORMER_STORE_DIR) and os.path.normpath(store_dir) != FORMER_STORE_DIR:
        raise ConfigError(
            f"a volume is mounted at {FORMER_STORE_DIR}, the old store folder, but the store is {store_dir}: "
            f"mount that volume at {store_dir} instead"
        )
    if not configured and os.path.isdir(FORMER_DEFAULT_STORE_DIR):
        raise ConfigError(
            f"the old default store folder {FORMER_DEFAULT_STORE_DIR} still exists, but the default is now "
            f"{store_dir}: move the old folder to {store_dir}, or set {PREFIX}STORE_DIR"
        )


def _check_pins(settings: Settings) -> None:
    """With a size cap, ConfigError when BOTTEGA_MCP_PIN_MAX_MB would take room the largest new result needs,
    and a warning when the cap leaves no room for pins at all. Without a cap the room follows the free space,
    so a larger value is lowered when a pin is checked."""
    if not settings.store_max_bytes:
        return
    room = settings.store_max_bytes - settings.largest_result_bytes
    video = settings.makes_videos and settings.max_video_bytes >= settings.max_image_bytes
    largest = f"{PREFIX}MAX_VIDEO_MB" if video else f"{PREFIX}MAX_IMAGE_MB"
    if room <= 0:
        if settings.pin_max_bytes:
            raise ConfigError(
                f"{PREFIX}STORE_MAX_MB leaves no room for pins beyond the largest new result ({largest} and "
                f"its margin): raise {PREFIX}STORE_MAX_MB, or unset {PREFIX}PIN_MAX_MB"
            )
        logger.warning(
            "pins are refused: %sSTORE_MAX_MB leaves no room beyond the largest new result (%s and its "
            "margin); raise it to allow pins",
            PREFIX,
            largest,
        )
    elif settings.pin_max_bytes > room:
        raise ConfigError(
            f"{PREFIX}PIN_MAX_MB must leave room under {PREFIX}STORE_MAX_MB for the largest new result "
            f"({largest} and its margin): at most {room // MIB}"
        )


def _check_admin(settings: Settings) -> None:
    """ConfigError when the admin account is half configured or its hash is not an Argon2 hash. The message
    never shows the hash."""
    username, password_hash = settings.admin_username, settings.admin_password_hash
    if (username is None) != (password_hash is None):
        raise ConfigError(
            f"{PREFIX}ADMIN_USERNAME and {PREFIX}ADMIN_PASSWORD_HASH configure the admin account together: "
            f"set both, or neither (then there are no admin pages); only {PREFIX}"
            + ("ADMIN_USERNAME" if username is not None else "ADMIN_PASSWORD_HASH")
            + " is set"
        )
    if username is not None and not ADMIN_USERNAME.fullmatch(username):
        raise ConfigError(f"{PREFIX}ADMIN_USERNAME must be 1 to 64 printable characters without spaces")
    if password_hash is not None:
        try:
            extract_parameters(password_hash)
        except InvalidHashError:
            raise ConfigError(
                f"{PREFIX}ADMIN_PASSWORD_HASH is not an Argon2 hash (its value is not shown): "
                "`python -m bottega_mcp hash-password` prints one ($argon2id$...)"
            ) from None


class _Reader:
    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        # Every setting asked for, which are all there are once the settings were read.
        self._known = {*TOKEN_VARIABLES.values(), *OTHER_VARIABLES}

    def warn_unknown(self) -> None:
        """Name the variables that look like settings but are none (never their values: a misspelt secret is
        still a secret). They do not stop the server: an old variable must not break an upgrade."""
        for variable in sorted(self._env):
            name = variable.removeprefix(PREFIX)
            if name == variable or name in self._known:
                continue
            close = difflib.get_close_matches(name, self._known, n=1)
            hint = f" (did you mean {PREFIX}{close[0]}?)" if close else ""
            logger.warning("%s is not a setting of this server%s", variable, hint)

    @overload
    def text(self, name: str, *, required: Literal[True]) -> str: ...

    @overload
    def text(self, name: str, *, required: bool = False) -> str | None: ...

    def text(self, name: str, *, required: bool = False) -> str | None:
        self._known.add(name)
        value = self._env.get(PREFIX + name, "").strip()
        if not value:
            if required:
                raise ConfigError(f"{PREFIX}{name} is required")
            return None
        return value

    def models(self, name: str, *, limit: int | None = None) -> tuple[str, ...]:
        """Model names separated by commas (at most `limit`: a model and its fallback)."""
        value = self.text(name)
        if value is None:
            return ()
        models = tuple(dict.fromkeys(model.strip() for model in value.split(",") if model.strip()))
        if limit is not None and len(models) > limit:
            raise ConfigError(f"{PREFIX}{name} names a model and at most one fallback, separated by a comma")
        return models

    def log_level(self, name: str) -> LogLevel:
        value = (self.text(name) or "INFO").upper()
        levels: tuple[LogLevel, ...] = get_args(LogLevel)
        for level in levels:
            if value == level:
                return level
        raise ConfigError(f"{PREFIX}{name} must be one of {', '.join(levels)}")

    @overload
    def url(self, name: str, *, required: Literal[True]) -> str: ...

    @overload
    def url(self, name: str, *, required: bool = False) -> str | None: ...

    def url(self, name: str, *, required: bool = False) -> str | None:
        value = self.text(name, required=required)
        if value is None:
            return None
        if not re.match(r"https?://[^/\s]+", value):
            raise ConfigError(f"{PREFIX}{name} must be an http(s) URL")
        return value.rstrip("/")

    def database_url(self, name: str) -> str:
        value = self.text(name)
        if value is None:
            raise ConfigError(
                f"{PREFIX}{name} is required: the PostgreSQL database that keeps the results and jobs, "
                "for example postgresql://<role>:<password>@<host>:5432/<database> (see the README, Database)"
            )
        if not re.match(r"postgres(?:ql)?://", value):
            raise ConfigError(f"{PREFIX}{name} must be a postgresql:// URL")
        try:
            conninfo_to_dict(value)
        except psycopg.ProgrammingError:
            raise ConfigError(
                f"{PREFIX}{name} is not a valid PostgreSQL URL (its value is not shown)"
            ) from None
        return value

    def optional_number(self, name: str, *, minimum: float = 1) -> float | None:
        if self.text(name) is None:
            return None
        return self.number(name, 0.0, minimum=minimum)

    def number(self, name: str, default: float, *, minimum: float = 1, maximum: float | None = None) -> float:
        value = self.text(name)
        if value is None:
            return default
        try:
            number = float(value)
        except ValueError:
            raise ConfigError(f"{PREFIX}{name} must be a number") from None
        if not math.isfinite(number):
            raise ConfigError(f"{PREFIX}{name} must be a finite number")
        if number < minimum:
            raise ConfigError(f"{PREFIX}{name} must be at least {minimum:g}")
        if maximum is not None and number > maximum:
            raise ConfigError(f"{PREFIX}{name} must be at most {maximum:g}")
        return number

    def megabytes(self, name: str, default: float, *, minimum: float = 1) -> int:
        return int(self.number(name, default, minimum=minimum) * 1024 * 1024)
