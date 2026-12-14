"""Configuration from environment variables.

Every setting is read from a `MEDIA_MCP_*` environment variable. The README lists them all.
Model names have no defaults in code: the deployment chooses them.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

PREFIX = "MEDIA_MCP_"


class ConfigError(ValueError):
    """A required setting is missing or a value is invalid."""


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

    # Open WebUI (internal base URL, used to validate the user's token and fetch the user's files)
    openwebui_url: str
    openwebui_timeout: float = 30.0
    chat_id_header: str = "X-OpenWebUI-Chat-Id"
    auth_cache_seconds: float = 60.0

    # Result store
    store_ttl_seconds: float = 6 * 3600.0
    store_max_bytes: int = 512 * 1024 * 1024
    max_image_bytes: int = 20 * 1024 * 1024
    max_input_images: int = 14

    # Preview returned to the chat when the full image is large
    preview_max_side: int = 1024
    preview_max_bytes: int = 768 * 1024

    # Optional link to the full image when a preview is returned
    public_url: str | None = None
    link_secret: str | None = field(default=None, repr=False)

    # Server
    host: str = "0.0.0.0"  # noqa: S104 - a container service listens on all interfaces
    port: int = 8000
    log_level: str = "INFO"

    @property
    def high_quality_model(self) -> str:
        return self.quality_model or self.default_model

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        reader = _Reader(env)
        settings = cls(
            gateway_url=reader.url("GATEWAY_URL", required=True),
            gateway_api_key=reader.text("GATEWAY_API_KEY"),
            gateway_timeout=reader.number("GATEWAY_TIMEOUT_SECONDS", 180.0),
            default_model=reader.text("DEFAULT_MODEL", required=True),
            quality_model=reader.text("QUALITY_MODEL"),
            mask_model=reader.text("MASK_MODEL"),
            mask_fallback_model=reader.text("MASK_FALLBACK_MODEL"),
            fallback_model=reader.text("FALLBACK_MODEL"),
            openwebui_url=reader.url("OPENWEBUI_URL", required=True),
            openwebui_timeout=reader.number("OPENWEBUI_TIMEOUT_SECONDS", 30.0),
            chat_id_header=reader.text("CHAT_ID_HEADER") or "X-OpenWebUI-Chat-Id",
            auth_cache_seconds=reader.number("AUTH_CACHE_SECONDS", 60.0, minimum=0),
            store_ttl_seconds=reader.number("STORE_TTL_SECONDS", 6 * 3600.0),
            store_max_bytes=reader.megabytes("STORE_MAX_MB", 512),
            max_image_bytes=reader.megabytes("MAX_IMAGE_MB", 20),
            max_input_images=int(reader.number("MAX_INPUT_IMAGES", 14, minimum=1)),
            preview_max_side=int(reader.number("PREVIEW_MAX_SIDE", 1024, minimum=64)),
            preview_max_bytes=int(reader.number("PREVIEW_MAX_KB", 768, minimum=16) * 1024),
            public_url=reader.url("PUBLIC_URL"),
            link_secret=reader.text("LINK_SECRET"),
            host=reader.text("HOST") or "0.0.0.0",  # noqa: S104
            port=int(reader.number("PORT", 8000, minimum=1)),
            log_level=(reader.text("LOG_LEVEL") or "INFO").upper(),
        )
        if not re.fullmatch(r"[A-Za-z0-9-]+", settings.chat_id_header):
            raise ConfigError(f"{PREFIX}CHAT_ID_HEADER is not a valid header name")
        if settings.max_image_bytes > settings.store_max_bytes:
            raise ConfigError(f"{PREFIX}MAX_IMAGE_MB must not exceed {PREFIX}STORE_MAX_MB")
        return settings


class _Reader:
    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env

    def text(self, name: str, *, required: bool = False) -> str | None:
        value = self._env.get(PREFIX + name, "").strip()
        if not value:
            if required:
                raise ConfigError(f"{PREFIX}{name} is required")
            return None
        return value

    def url(self, name: str, *, required: bool = False) -> str | None:
        value = self.text(name, required=required)
        if value is None:
            return None
        if not re.match(r"https?://[^/\s]+", value):
            raise ConfigError(f"{PREFIX}{name} must be an http(s) URL")
        return value.rstrip("/")

    def number(self, name: str, default: float, *, minimum: float = 1) -> float:
        value = self.text(name)
        if value is None:
            return default
        try:
            number = float(value)
        except ValueError:
            raise ConfigError(f"{PREFIX}{name} must be a number") from None
        if number < minimum:
            raise ConfigError(f"{PREFIX}{name} must be at least {minimum:g}")
        return number

    def megabytes(self, name: str, default: float) -> int:
        return int(self.number(name, default) * 1024 * 1024)
