from __future__ import annotations

import pathlib

import pytest

from media_mcp.config import ConfigError, Settings

ROOT = pathlib.Path(__file__).resolve().parent.parent
MINIMAL = {
    "MEDIA_MCP_GATEWAY_URL": "http://gateway:4000/v1/",
    "MEDIA_MCP_DEFAULT_MODEL": "some-model",
    "MEDIA_MCP_OPENWEBUI_URL": "http://open-webui:8080",
    "MEDIA_MCP_DATABASE_URL": "postgresql://media:secret@db:5432/media",
}


def test_minimal_configuration():
    settings = Settings.from_env(MINIMAL)
    assert settings.gateway_url == "http://gateway:4000/v1"
    assert settings.openwebui_url == "http://open-webui:8080"
    assert settings.default_model == "some-model"
    assert settings.high_quality_model == "some-model"
    assert settings.mask_model is None
    assert settings.fallback_model is None
    # no video model in code: without one the video tool is not offered
    assert settings.video_model is None
    assert settings.video_fallback_model is None
    # no video capability beyond a prompt and a starting frame unless models are named for it
    assert settings.video_last_frame_models == ()
    assert settings.video_reference_models == ()
    assert settings.video_extend_models == ()
    assert settings.video_remix_models == ()
    assert settings.gateway_api_key is None
    assert settings.store_ttl_seconds == 7 * 24 * 3600
    without_ttl = {k: v for k, v in vars(settings).items() if k != "store_ttl_seconds"}
    assert Settings(**without_ttl).store_ttl_seconds == 7 * 24 * 3600
    assert settings.public_url is None


@pytest.mark.parametrize("name", sorted(MINIMAL))
def test_required_settings(name):
    env = {key: value for key, value in MINIMAL.items() if key != name}
    with pytest.raises(ConfigError, match=name):
        Settings.from_env(env)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MEDIA_MCP_GATEWAY_URL", "gateway:4000"),
        ("MEDIA_MCP_PUBLIC_URL", "ftp://x"),
        ("MEDIA_MCP_STORE_TTL_SECONDS", "soon"),
        ("MEDIA_MCP_STORE_TTL_SECONDS", "0"),
        ("MEDIA_MCP_PORT", "-1"),
        ("MEDIA_MCP_STORE_DIR", "relative/store"),
        ("MEDIA_MCP_VIDEO_TIMEOUT_SECONDS", "0"),
        ("MEDIA_MCP_VIDEO_POLL_SECONDS", "soon"),
        ("MEDIA_MCP_VIDEO_MAX_SECONDS", "0"),
        ("MEDIA_MCP_LINK_SIGNING_KEY", "too-short-to-sign-links"),
        ("MEDIA_MCP_OPENWEBUI_JWT_SECRET", "too-short"),
        ("MEDIA_MCP_GALLERY_LINK_DAYS", "0.5"),
        ("MEDIA_MCP_GALLERY_LINK_DAYS", "never"),
        ("MEDIA_MCP_VIDEO_MAX_REFERENCE_IMAGES", "0"),
        ("MEDIA_MCP_VIDEO_LAST_FRAME_MODELS", "a, b, c"),
        ("MEDIA_MCP_VIDEO_REFERENCE_MODELS", "a,b,c"),
    ],
)
def test_invalid_values(name, value):
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({**MINIMAL, name: value})


@pytest.mark.parametrize("name", ["MEDIA_MCP_MAX_IMAGE_MB", "MEDIA_MCP_MAX_VIDEO_MB"])
def test_one_result_must_fit_in_the_store(name):
    fitting = {
        **MINIMAL,
        "MEDIA_MCP_STORE_MAX_MB": "64",
        "MEDIA_MCP_MAX_IMAGE_MB": "8",
        "MEDIA_MCP_MAX_VIDEO_MB": "8",
    }
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({**fitting, name: "65"})
    assert Settings.from_env({**fitting, name: "64"})


def test_the_store_directory_defaults_to_a_disk_backed_directory():
    settings = Settings.from_env(MINIMAL)
    assert pathlib.Path(settings.store_dir) == pathlib.Path("/var/tmp/media-mcp")  # noqa: S108


def test_every_setting_is_read_and_documented():
    env = {
        **MINIMAL,
        "MEDIA_MCP_GATEWAY_API_KEY": "dummy",
        "MEDIA_MCP_GATEWAY_TIMEOUT_SECONDS": "30",
        "MEDIA_MCP_QUALITY_MODEL": "q",
        "MEDIA_MCP_MASK_MODEL": "m",
        "MEDIA_MCP_MASK_FALLBACK_MODEL": "mf",
        "MEDIA_MCP_FALLBACK_MODEL": "f",
        "MEDIA_MCP_VIDEO_MODEL": "v",
        "MEDIA_MCP_VIDEO_FALLBACK_MODEL": "vf",
        "MEDIA_MCP_VIDEO_TIMEOUT_SECONDS": "300",
        "MEDIA_MCP_VIDEO_POLL_SECONDS": "5",
        "MEDIA_MCP_VIDEO_MAX_SECONDS": "12",
        "MEDIA_MCP_VIDEO_LAST_FRAME_MODELS": "lf, lf-fallback",
        "MEDIA_MCP_VIDEO_REFERENCE_MODELS": "ref",
        "MEDIA_MCP_VIDEO_MAX_REFERENCE_IMAGES": "2",
        "MEDIA_MCP_VIDEO_EXTEND_MODELS": "x1,x2,x3",
        "MEDIA_MCP_VIDEO_REMIX_MODELS": " r1 , r1 ",
        "MEDIA_MCP_OPENWEBUI_TIMEOUT_SECONDS": "5",
        "MEDIA_MCP_STORE_DIR": "/srv/media-store",
        "MEDIA_MCP_STORE_TTL_SECONDS": "60",
        "MEDIA_MCP_STORE_MAX_MB": "64",
        "MEDIA_MCP_STORE_MIN_FREE_MB": "512",
        "MEDIA_MCP_MAX_IMAGE_MB": "8",
        "MEDIA_MCP_MAX_INPUT_IMAGES": "4",
        "MEDIA_MCP_MAX_VIDEO_MB": "32",
        "MEDIA_MCP_PREVIEW_MAX_SIDE": "512",
        "MEDIA_MCP_PREVIEW_MAX_KB": "256",
        "MEDIA_MCP_PUBLIC_URL": "https://media.example.org/",
        "MEDIA_MCP_LINK_SIGNING_KEY": "dummy-link-signing-key-of-32-chars",
        "MEDIA_MCP_GALLERY_LINK_DAYS": "7",
        "MEDIA_MCP_PORT": "9000",
        "MEDIA_MCP_LOG_LEVEL": "debug",
        "MEDIA_MCP_JOB_WAIT_SECONDS": "45",
        "MEDIA_MCP_SHUTDOWN_GRACE_SECONDS": "3",
        "MEDIA_MCP_TOKENS": "openwebui:dummy-service-token-0001",
        "MEDIA_MCP_USER_TOKENS": "alice-laptop:dummy-personal-token-01:user-alice",
        "MEDIA_MCP_ADMIN_TOKENS": "ops:dummy-admin-token-000001",
        "MEDIA_MCP_OPENWEBUI_JWT_SECRET": "dummy-forward-user-jwt-secret",
    }
    settings = Settings.from_env(env)
    assert settings.database_url == MINIMAL["MEDIA_MCP_DATABASE_URL"]
    assert settings.job_wait == 45
    assert settings.shutdown_grace_seconds == 3
    assert settings.gateway_timeout == 30
    assert settings.high_quality_model == "q"
    assert (settings.mask_model, settings.mask_fallback_model, settings.fallback_model) == ("m", "mf", "f")
    assert settings.store_dir == "/srv/media-store"
    assert settings.store_max_bytes == 64 * 1024 * 1024
    assert settings.store_min_free_bytes == 512 * 1024 * 1024
    assert settings.max_image_bytes == 8 * 1024 * 1024
    assert (settings.video_model, settings.video_fallback_model) == ("v", "vf")
    assert (settings.video_timeout, settings.video_poll_interval, settings.video_max_seconds) == (300, 5, 12)
    assert settings.video_last_frame_models == ("lf", "lf-fallback")
    assert settings.video_reference_models == ("ref",)
    assert settings.video_max_reference_images == 2
    assert settings.video_extend_models == ("x1", "x2", "x3")
    assert settings.video_remix_models == ("r1",)
    assert settings.max_video_bytes == 32 * 1024 * 1024
    assert settings.preview_max_bytes == 256 * 1024
    assert settings.public_url == "https://media.example.org"
    assert settings.link_signing_key == "dummy-link-signing-key-of-32-chars"
    assert settings.gallery_link_days == 7
    assert settings.port == 9000
    assert settings.log_level == "DEBUG"
    assert [(t.role, t.name, t.user) for t in settings.client_tokens] == [
        ("service", "openwebui", None),
        ("user", "alice-laptop", "user-alice"),
        ("admin", "ops", None),
    ]
    assert settings.openwebui_jwt_secret == "dummy-forward-user-jwt-secret"
    readme = (ROOT / "README.md").read_text()
    for name in env:
        assert f"`{name}`" in readme, f"{name} is not documented in the README"


def test_secrets_are_not_in_the_repr():
    settings = Settings.from_env(
        {
            **MINIMAL,
            "MEDIA_MCP_GATEWAY_API_KEY": "dummy-key-value",
            "MEDIA_MCP_LINK_SIGNING_KEY": "dummy-link-signing-key-of-32-chars",
            "MEDIA_MCP_TOKENS": "openwebui:dummy-service-token-0001",
            "MEDIA_MCP_OPENWEBUI_JWT_SECRET": "dummy-forward-user-jwt-secret",
        }
    )
    assert "dummy-service-token" not in repr(settings)
    assert "dummy-forward-user-jwt-secret" not in repr(settings)
    assert "dummy-key-value" not in repr(settings)
    assert "dummy-link-signing-key" not in repr(settings)
    assert "secret" not in repr(settings)


def test_a_missing_database_url_is_refused_with_a_clear_message():
    env = {key: value for key, value in MINIMAL.items() if key != "MEDIA_MCP_DATABASE_URL"}
    with pytest.raises(ConfigError, match=r"MEDIA_MCP_DATABASE_URL is required.*PostgreSQL.*README"):
        Settings.from_env(env)
    with pytest.raises(ConfigError, match="postgresql://"):
        Settings.from_env({**MINIMAL, "MEDIA_MCP_DATABASE_URL": "mysql://media@db/media"})


def test_an_ordinary_video_call_answers_within_the_default_job_wait():
    settings = Settings.from_env({**MINIMAL, "MEDIA_MCP_VIDEO_TIMEOUT_SECONDS": "900"})
    # the primary model and the fallback may each take the whole video timeout
    assert settings.job_wait > 2 * settings.video_timeout
    settings = Settings.from_env({**MINIMAL, "MEDIA_MCP_GATEWAY_TIMEOUT_SECONDS": "1200"})
    assert settings.job_wait > 2 * settings.gateway_timeout
    assert Settings.from_env({**MINIMAL, "MEDIA_MCP_JOB_WAIT_SECONDS": "0"}).job_wait == 0


def test_example_configuration_is_valid():
    env: dict[str, str] = {}
    for line in (ROOT / "examples" / "media-mcp.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            env[name] = value
    assert all(name.startswith("MEDIA_MCP_") for name in env)
    # the database URL holds a password, so the example only shows it in a comment
    assert "MEDIA_MCP_DATABASE_URL" not in env
    settings = Settings.from_env({**env, "MEDIA_MCP_DATABASE_URL": MINIMAL["MEDIA_MCP_DATABASE_URL"]})
    # the example routes every case to a model
    assert settings.default_model
    assert settings.quality_model
    assert settings.mask_model
    assert settings.video_model


@pytest.mark.parametrize(
    "url", ["postgresql://media:se cret@db/media", "postgresql://media:pw@db/media?bad=1 2"]
)
def test_a_malformed_database_url_is_refused_without_showing_it(url):
    with pytest.raises(ConfigError) as refused:
        Settings.from_env({**MINIMAL, "MEDIA_MCP_DATABASE_URL": url})
    assert "cret" not in str(refused.value)
    assert url not in str(refused.value)


def test_free_space_reserve_can_be_turned_off():
    settings = Settings.from_env({**MINIMAL, "MEDIA_MCP_STORE_MIN_FREE_MB": "0"})
    assert settings.store_min_free_bytes == 0
