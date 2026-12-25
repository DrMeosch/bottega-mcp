from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tomllib

import pytest

from bottega_mcp import __version__
from bottega_mcp.config import ConfigError, Settings
from bottega_mcp.store import MIB

ROOT = pathlib.Path(__file__).resolve().parent.parent
MINIMAL = {
    "BOTTEGA_MCP_GATEWAY_URL": "http://gateway:4000/v1/",
    "BOTTEGA_MCP_DEFAULT_MODEL": "some-model",
    "BOTTEGA_MCP_OPENWEBUI_URL": "http://open-webui:8080",
    "BOTTEGA_MCP_DATABASE_URL": "postgresql://media:secret@db:5432/media",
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
        ("BOTTEGA_MCP_GATEWAY_URL", "gateway:4000"),
        ("BOTTEGA_MCP_PUBLIC_URL", "ftp://x"),
        ("BOTTEGA_MCP_STORE_TTL_SECONDS", "soon"),
        ("BOTTEGA_MCP_STORE_TTL_SECONDS", "0"),
        ("BOTTEGA_MCP_PORT", "-1"),
        ("BOTTEGA_MCP_STORE_DIR", "relative/store"),
        ("BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS", "0"),
        ("BOTTEGA_MCP_VIDEO_POLL_SECONDS", "soon"),
        ("BOTTEGA_MCP_VIDEO_MAX_SECONDS", "0"),
        ("BOTTEGA_MCP_LINK_SIGNING_KEY", "too-short-to-sign-links"),
        ("BOTTEGA_MCP_OPENWEBUI_JWT_SECRET", "too-short"),
        ("BOTTEGA_MCP_GALLERY_LINK_DAYS", "0.5"),
        ("BOTTEGA_MCP_GALLERY_LINK_DAYS", "never"),
        ("BOTTEGA_MCP_VIDEO_MAX_REFERENCE_IMAGES", "0"),
        ("BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS", "a, b, c"),
        ("BOTTEGA_MCP_VIDEO_REFERENCE_MODELS", "a,b,c"),
        ("BOTTEGA_MCP_PIN_MAX_MB", "-1"),
        ("BOTTEGA_MCP_PIN_MAX_MB", "lots"),
    ],
)
def test_invalid_values(name, value):
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({**MINIMAL, name: value})


@pytest.mark.parametrize("name", ["BOTTEGA_MCP_MAX_IMAGE_MB", "BOTTEGA_MCP_MAX_VIDEO_MB"])
def test_one_result_must_fit_in_the_store(name):
    fitting = {
        **MINIMAL,
        "BOTTEGA_MCP_STORE_MAX_MB": "64",
        "BOTTEGA_MCP_MAX_IMAGE_MB": "8",
        "BOTTEGA_MCP_MAX_VIDEO_MB": "8",
    }
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({**fitting, name: "65"})
    assert Settings.from_env({**fitting, name: "64"})


def test_the_store_directory_defaults_to_a_disk_backed_directory():
    settings = Settings.from_env(MINIMAL)
    assert pathlib.Path(settings.store_dir) == pathlib.Path("/var/tmp/bottega-mcp")  # noqa: S108


def test_every_setting_is_read_and_documented():
    env = {
        **MINIMAL,
        "BOTTEGA_MCP_GATEWAY_API_KEY": "dummy",
        "BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS": "30",
        "BOTTEGA_MCP_QUALITY_MODEL": "q",
        "BOTTEGA_MCP_MASK_MODEL": "m",
        "BOTTEGA_MCP_MASK_FALLBACK_MODEL": "mf",
        "BOTTEGA_MCP_FALLBACK_MODEL": "f",
        "BOTTEGA_MCP_VIDEO_MODEL": "v",
        "BOTTEGA_MCP_VIDEO_FALLBACK_MODEL": "vf",
        "BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS": "300",
        "BOTTEGA_MCP_VIDEO_POLL_SECONDS": "5",
        "BOTTEGA_MCP_VIDEO_MAX_SECONDS": "12",
        "BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS": "lf, lf-fallback",
        "BOTTEGA_MCP_VIDEO_REFERENCE_MODELS": "ref",
        "BOTTEGA_MCP_VIDEO_MAX_REFERENCE_IMAGES": "2",
        "BOTTEGA_MCP_VIDEO_EXTEND_MODELS": "x1,x2,x3",
        "BOTTEGA_MCP_VIDEO_REMIX_MODELS": " r1 , r1 ",
        "BOTTEGA_MCP_OPENWEBUI_TIMEOUT_SECONDS": "5",
        "BOTTEGA_MCP_STORE_DIR": "/srv/media-store",
        "BOTTEGA_MCP_HISTORY_DAYS": "90",
        "BOTTEGA_MCP_STORE_TTL_SECONDS": "60",
        "BOTTEGA_MCP_STORE_MAX_MB": "64",
        "BOTTEGA_MCP_STORE_MIN_FREE_MB": "512",
        "BOTTEGA_MCP_MAX_IMAGE_MB": "8",
        "BOTTEGA_MCP_MAX_INPUT_IMAGES": "4",
        "BOTTEGA_MCP_MAX_VIDEO_MB": "32",
        "BOTTEGA_MCP_PIN_MAX_MB": "16",
        "BOTTEGA_MCP_PREVIEW_MAX_SIDE": "512",
        "BOTTEGA_MCP_PREVIEW_MAX_KB": "256",
        "BOTTEGA_MCP_PUBLIC_URL": "https://media.example.org/",
        "BOTTEGA_MCP_LINK_SIGNING_KEY": "dummy-link-signing-key-of-32-chars",
        "BOTTEGA_MCP_GALLERY_LINK_DAYS": "7",
        "BOTTEGA_MCP_PORT": "9000",
        "BOTTEGA_MCP_LOG_LEVEL": "debug",
        "BOTTEGA_MCP_JOB_WAIT_SECONDS": "45",
        "BOTTEGA_MCP_SHUTDOWN_GRACE_SECONDS": "3",
        "BOTTEGA_MCP_MAX_RUNNING_JOBS_PER_USER": "4",
        "BOTTEGA_MCP_TOKENS": "openwebui:dummy-service-token-0001",
        "BOTTEGA_MCP_USER_TOKENS": "alice-laptop:dummy-personal-token-01:user-alice",
        "BOTTEGA_MCP_ADMIN_TOKENS": "ops:dummy-admin-token-000001",
        "BOTTEGA_MCP_OPENWEBUI_JWT_SECRET": "dummy-forward-user-jwt-secret",
    }
    settings = Settings.from_env(env)
    assert settings.database_url == MINIMAL["BOTTEGA_MCP_DATABASE_URL"]
    assert settings.job_wait == 45
    assert settings.shutdown_grace_seconds == 3
    assert settings.max_running_jobs_per_user == 4
    assert settings.gateway_timeout == 30
    assert settings.high_quality_model == "q"
    assert (settings.mask_model, settings.mask_fallback_model, settings.fallback_model) == ("m", "mf", "f")
    assert settings.store_dir == "/srv/media-store"
    assert settings.history_days == 90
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
    assert settings.pin_max_bytes == 16 * 1024 * 1024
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
            "BOTTEGA_MCP_GATEWAY_API_KEY": "dummy-key-value",
            "BOTTEGA_MCP_LINK_SIGNING_KEY": "dummy-link-signing-key-of-32-chars",
            "BOTTEGA_MCP_TOKENS": "openwebui:dummy-service-token-0001",
            "BOTTEGA_MCP_OPENWEBUI_JWT_SECRET": "dummy-forward-user-jwt-secret",
        }
    )
    assert "dummy-service-token" not in repr(settings)
    assert "dummy-forward-user-jwt-secret" not in repr(settings)
    assert "dummy-key-value" not in repr(settings)
    assert "dummy-link-signing-key" not in repr(settings)
    assert "secret" not in repr(settings)


def test_a_missing_database_url_is_refused_with_a_clear_message():
    env = {key: value for key, value in MINIMAL.items() if key != "BOTTEGA_MCP_DATABASE_URL"}
    with pytest.raises(ConfigError, match=r"BOTTEGA_MCP_DATABASE_URL is required.*PostgreSQL.*README"):
        Settings.from_env(env)
    with pytest.raises(ConfigError, match="postgresql://"):
        Settings.from_env({**MINIMAL, "BOTTEGA_MCP_DATABASE_URL": "mysql://media@db/media"})


def test_an_ordinary_video_call_answers_within_the_default_job_wait():
    settings = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS": "900"})
    # the primary model and the fallback may each take the whole video timeout
    assert settings.job_wait > 2 * settings.video_timeout
    settings = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS": "1200"})
    assert settings.job_wait > 2 * settings.gateway_timeout
    assert Settings.from_env({**MINIMAL, "BOTTEGA_MCP_JOB_WAIT_SECONDS": "0"}).job_wait == 0


def example_env() -> dict[str, str]:
    """The settings of the example configuration, with a database URL (which it only shows in a comment)."""
    env: dict[str, str] = {}
    for line in (ROOT / "examples" / "bottega-mcp.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            env[name] = value
    assert all(name.startswith("BOTTEGA_MCP_") for name in env)
    # the database URL holds a password, so the example only shows it in a comment
    assert "BOTTEGA_MCP_DATABASE_URL" not in env
    return {**env, "BOTTEGA_MCP_DATABASE_URL": MINIMAL["BOTTEGA_MCP_DATABASE_URL"]}


def test_example_configuration_is_valid():
    settings = Settings.from_env(example_env())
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
        Settings.from_env({**MINIMAL, "BOTTEGA_MCP_DATABASE_URL": url})
    assert "cret" not in str(refused.value)
    assert url not in str(refused.value)


def test_free_space_reserve_can_be_turned_off():
    settings = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_STORE_MIN_FREE_MB": "0"})
    assert settings.store_min_free_bytes == 0


# --- the pin limit ------------------------------------------------------------------------------------

CAPPED = {
    **MINIMAL,
    "BOTTEGA_MCP_STORE_MAX_MB": "64",
    "BOTTEGA_MCP_MAX_IMAGE_MB": "8",
    "BOTTEGA_MCP_MAX_VIDEO_MB": "32",
    "BOTTEGA_MCP_VIDEO_MODEL": "v",
}


def test_the_pin_limit_is_unset_by_default_so_the_store_derives_it():
    assert Settings.from_env(MINIMAL).pin_max_bytes == 0
    assert Settings.from_env({**MINIMAL, "BOTTEGA_MCP_PIN_MAX_MB": "0"}).pin_max_bytes == 0
    assert Settings.from_env(CAPPED).pin_max_bytes == 0


def test_the_largest_new_result_is_the_largest_video_with_its_poster_or_the_largest_image():
    settings = Settings.from_env(CAPPED)
    assert settings.makes_videos
    assert settings.largest_result_bytes == 32 * MIB + 512 * 1024 + 4096
    images_only = Settings.from_env({key: value for key, value in CAPPED.items() if "VIDEO_MODEL" not in key})
    assert not images_only.makes_videos
    assert images_only.largest_result_bytes == 8 * MIB + 4096
    # an extend or remix model makes videos too
    assert Settings.from_env({**MINIMAL, "BOTTEGA_MCP_VIDEO_REMIX_MODELS": "r"}).makes_videos


@pytest.mark.parametrize("videos", [True, False])
def test_a_pin_limit_must_leave_the_largest_new_result_room_under_the_cap(videos):
    env = CAPPED if videos else {key: value for key, value in CAPPED.items() if "VIDEO_MODEL" not in key}
    settings = Settings.from_env(env)
    room = (settings.store_max_bytes - settings.largest_result_bytes) // MIB
    assert Settings.from_env({**env, "BOTTEGA_MCP_PIN_MAX_MB": str(room)}).pin_max_bytes == room * MIB
    largest = "BOTTEGA_MCP_MAX_VIDEO_MB" if videos else "BOTTEGA_MCP_MAX_IMAGE_MB"
    with pytest.raises(ConfigError, match=rf"BOTTEGA_MCP_PIN_MAX_MB .*{largest}.*: at most {room}$"):
        Settings.from_env({**env, "BOTTEGA_MCP_PIN_MAX_MB": str(room + 1)})


def test_without_a_cap_any_pin_limit_is_accepted_and_bounded_by_the_free_space_later():
    settings = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_PIN_MAX_MB": "10000000"})
    assert settings.pin_max_bytes == 10_000_000 * MIB


def test_a_cap_with_no_room_beyond_the_largest_result_refuses_pins(caplog):
    env = {**CAPPED, "BOTTEGA_MCP_MAX_VIDEO_MB": CAPPED["BOTTEGA_MCP_STORE_MAX_MB"]}
    with caplog.at_level("WARNING"):
        Settings.from_env(env)
    assert "pins are refused" in caplog.text
    with pytest.raises(ConfigError, match="leaves no room for pins"):
        Settings.from_env({**env, "BOTTEGA_MCP_PIN_MAX_MB": "1"})


def test_an_unknown_setting_is_named_with_the_likely_one_and_never_its_value(caplog):
    env = {**MINIMAL, "BOTTEGA_MCP_VIDEO_MODLE": "veo-secret", "BOTTEGA_MCP_ZZZZZZ": "x", "OTHER": "x"}
    Settings.from_env(env)
    assert [record.getMessage() for record in caplog.records] == [
        "BOTTEGA_MCP_VIDEO_MODLE is not a setting of this server (did you mean BOTTEGA_MCP_VIDEO_MODEL?)",
        "BOTTEGA_MCP_ZZZZZZ is not a setting of this server",
    ]
    assert "veo-secret" not in caplog.text


def test_old_settings_stop_the_start_and_are_all_named_without_their_values():
    # also with nothing else set: an operator who only upgraded the image is told why
    env = {"MEDIA_MCP_STORE_MAX_MB": "64", "MEDIA_MCP_GATEWAY_API_KEY": "old-secret-value"}
    for given in (env, {**MINIMAL, **env}):
        with pytest.raises(ConfigError) as refused:
            Settings.from_env(given)
        message = str(refused.value)
        assert "MEDIA_MCP_GATEWAY_API_KEY, MEDIA_MCP_STORE_MAX_MB" in message
        assert "BOTTEGA_MCP_" in message
        assert "old-secret-value" not in message


def test_an_empty_old_setting_is_unset():
    assert Settings.from_env({**MINIMAL, "MEDIA_MCP_STORE_MAX_MB": " "}).store_max_bytes == 0


def test_a_volume_left_at_the_old_store_folder_stops_the_start(monkeypatch):
    # without this every result would be marked expired and the link key replaced
    monkeypatch.setattr("os.path.ismount", lambda path: path == "/var/cache/media-mcp")
    with pytest.raises(ConfigError, match=r"/var/cache/media-mcp.*/var/cache/bottega-mcp"):
        Settings.from_env({**MINIMAL, "BOTTEGA_MCP_STORE_DIR": "/var/cache/bottega-mcp"})
    kept = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_STORE_DIR": "/var/cache/media-mcp/"})
    assert kept.store_dir == "/var/cache/media-mcp/"


def test_the_example_names_only_settings_of_the_server(caplog):
    example = (ROOT / "examples" / "bottega-mcp.env").read_text()
    names = re.findall(r"^(?:# )?(BOTTEGA_MCP_[A-Z_]+)=", example, re.M)
    assert len(names) > 30
    # Empty values are read as unset, so that only the names count here.
    Settings.from_env({**dict.fromkeys(names, ""), **MINIMAL, "BOTTEGA_MCP_TEST_DATABASE_URL": "x"})
    assert "is not a setting" not in caplog.text


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("LOG_LEVEL", "VERBOSE", "must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL"),
        ("PORT", "70000", "must be at most 65535"),
    ],
)
def test_a_bad_log_level_or_port_is_one_clear_line(name, value, reason):
    env = {**os.environ, **MINIMAL, f"BOTTEGA_MCP_{name}": value, "PYTHONPATH": str(ROOT / "src")}
    run = subprocess.run(
        [sys.executable, "-m", "bottega_mcp"], env=env, capture_output=True, text=True, timeout=30
    )
    assert run.returncode == 2
    assert run.stderr.strip() == f"bottega-mcp: configuration error: BOTTEGA_MCP_{name} {reason}"


def test_the_version_is_the_same_everywhere():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__


def test_a_folder_left_at_the_old_default_stops_the_start(monkeypatch):
    monkeypatch.setattr("os.path.isdir", lambda path: path == "/var/tmp/media-mcp")  # noqa: S108
    named = r"/var/tmp/media-mcp.*/var/tmp/bottega-mcp.*BOTTEGA_MCP_STORE_DIR"  # noqa: S108
    with pytest.raises(ConfigError, match=named):
        Settings.from_env(MINIMAL)
    chosen = Settings.from_env({**MINIMAL, "BOTTEGA_MCP_STORE_DIR": "/var/tmp/bottega-mcp"})  # noqa: S108
    assert chosen.store_dir == "/var/tmp/bottega-mcp"  # noqa: S108
