"""The admin pages: the admin account, its sessions, and every user's results, jobs and spend."""

from __future__ import annotations

import html
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import anyio
import httpx2
import psycopg
import pytest
from argon2 import PasswordHasher
from starlette.requests import Request

import bottega_mcp
from bottega_mcp import admin, admin_auth, pages
from bottega_mcp.admin_auth import (
    MAX_FAILURES,
    MAX_PASSWORD_CHECKS,
    SESSION_COOKIE,
    SIGN_IN_COOKIE,
    AdminAccount,
    SignInLimited,
    client_of,
    cross_site,
)
from bottega_mcp.config import ConfigError, Settings
from bottega_mcp.db import Database
from bottega_mcp.stats import SERIES_LENGTH, Statistics, buckets, series_start, starts
from bottega_mcp.store import PinUsage, pin_refusal
from tests.mcp_client import McpClient, ToolResult
from tests.rest_support import ADMIN_TOKEN, REST_SETTINGS, SERVICE_TOKEN, RestClient, forwarded_jwt
from tests.stubs import ALICE_ID, ALICE_TOKEN, BOB_ID, BOB_TOKEN, Behaviour, mp4

PUBLIC_URL = "https://media.example.org"
ADMIN = "/images/admin/"
USERNAME = "site-operator"
PASSWORD = "correct horse battery staple"  # a test password, used nowhere else
# Cheap parameters: the tests check the logic, not the cost of a guess.
FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
PASSWORD_HASH = FAST_HASHER.hash(PASSWORD)
OTHER_HASH = FAST_HASHER.hash("another password of the admin")
ACTOR = f"admin-account:{USERNAME}"
FORM = re.compile(r'<form method="post" action="([^"]+)"><input type="hidden" name="form" value="([^"]+)">')
JOB_ID = re.compile(r"\bjob_[A-Za-z0-9_-]{22}\b")
VIDEO_HANDLE = re.compile(r"\bvid_[0-9a-f]{10}\b")
MINIMAL = {
    "BOTTEGA_MCP_GATEWAY_URL": "http://gateway:4000/v1/",
    "BOTTEGA_MCP_DEFAULT_MODEL": "some-model",
    "BOTTEGA_MCP_OPENWEBUI_URL": "http://open-webui:8080",
    "BOTTEGA_MCP_DATABASE_URL": "postgresql://media:secret@db:5432/media",
}
ADMIN_ENV = {"BOTTEGA_MCP_ADMIN_USERNAME": USERNAME, "BOTTEGA_MCP_ADMIN_PASSWORD_HASH": PASSWORD_HASH}


@pytest.fixture(autouse=True)
def quick_sign_in(monkeypatch):
    """A sign-in answers after a second at the earliest; the tests that do not check that need not wait."""
    monkeypatch.setattr(admin, "SIGN_IN_DELAY_SECONDS", 0.0)


# --- the account in the configuration (no database) --------------------------------------------------------


def test_without_both_admin_settings_there_is_no_admin_account():
    settings = Settings.from_env(MINIMAL)
    assert settings.admin_username is None
    assert settings.admin_password_hash is None
    configured = Settings.from_env({**MINIMAL, **ADMIN_ENV})
    assert configured.admin_username == USERNAME
    assert configured.admin_password_hash == PASSWORD_HASH
    assert PASSWORD_HASH not in repr(configured)


@pytest.mark.parametrize("name", sorted(ADMIN_ENV))
def test_only_one_admin_setting_is_refused_naming_both(name):
    with pytest.raises(ConfigError) as refused:
        Settings.from_env({**MINIMAL, name: ADMIN_ENV[name]})
    message = str(refused.value)
    assert "BOTTEGA_MCP_ADMIN_USERNAME" in message
    assert "BOTTEGA_MCP_ADMIN_PASSWORD_HASH" in message
    assert PASSWORD_HASH not in message


@pytest.mark.parametrize(
    "value",
    [
        "plain-text-password-0001",
        "$2b$12$abcdefghijklmnopqrstuuJ0dFv3w1GmHqC5I6wOuVtD0wqP8fU5a",  # bcrypt
        "$argon2id$v=19$m=65536,t=3,p=4$broken",
        "$argon2id$secret-looking-value",
    ],
)
def test_a_hash_that_is_not_argon2_is_refused_without_showing_it(value):
    with pytest.raises(ConfigError, match="BOTTEGA_MCP_ADMIN_PASSWORD_HASH is not an Argon2 hash") as refused:
        Settings.from_env(
            {**MINIMAL, "BOTTEGA_MCP_ADMIN_USERNAME": USERNAME, "BOTTEGA_MCP_ADMIN_PASSWORD_HASH": value}
        )
    assert value not in str(refused.value)


@pytest.mark.parametrize("username", ["two words", "x" * 65, "tab\there"])
def test_an_unusable_admin_username_is_refused(username):
    with pytest.raises(ConfigError, match="BOTTEGA_MCP_ADMIN_USERNAME"):
        Settings.from_env({**MINIMAL, **ADMIN_ENV, "BOTTEGA_MCP_ADMIN_USERNAME": username})


def test_the_session_lifetime_is_configurable():
    default = Settings.from_env({**MINIMAL, **ADMIN_ENV}).admin_session_hours
    assert default == Settings.__dataclass_fields__["admin_session_hours"].default
    assert (
        Settings.from_env(
            {**MINIMAL, **ADMIN_ENV, "BOTTEGA_MCP_ADMIN_SESSION_HOURS": "2"}
        ).admin_session_hours
        == 2
    )
    with pytest.raises(ConfigError, match="BOTTEGA_MCP_ADMIN_SESSION_HOURS"):
        Settings.from_env({**MINIMAL, **ADMIN_ENV, "BOTTEGA_MCP_ADMIN_SESSION_HOURS": "0"})


@pytest.mark.parametrize("hours", ["inf", "nan", "8761", "1e9"])
def test_an_unusable_session_lifetime_is_refused(hours):
    with pytest.raises(ConfigError, match="BOTTEGA_MCP_ADMIN_SESSION_HOURS"):
        Settings.from_env({**MINIMAL, **ADMIN_ENV, "BOTTEGA_MCP_ADMIN_SESSION_HOURS": hours})


def test_a_non_finite_number_is_refused_for_any_setting():
    with pytest.raises(ConfigError, match="BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS"):
        Settings.from_env({**MINIMAL, "BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS": "inf"})


def run_module(
    *args: str, env: dict[str, str] | None = None, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if not key.startswith("BOTTEGA_MCP_")}
    # the package as the tests import it (from the source tree, not installed)
    clean["PYTHONPATH"] = str(pathlib.Path(bottega_mcp.__file__).resolve().parent.parent)
    return subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-m", "bottega_mcp", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env={**clean, **(env or {})},
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "admin_env",
    [
        {"BOTTEGA_MCP_ADMIN_USERNAME": USERNAME},
        {"BOTTEGA_MCP_ADMIN_PASSWORD_HASH": PASSWORD_HASH},
        {
            "BOTTEGA_MCP_ADMIN_USERNAME": USERNAME,
            "BOTTEGA_MCP_ADMIN_PASSWORD_HASH": "$argon2id$not-a-hash-value",
        },
    ],
)
def test_the_server_refuses_to_start_with_a_broken_admin_account(admin_env):
    done = run_module(env={**MINIMAL, **admin_env})
    assert done.returncode == 2
    assert "configuration error" in done.stderr
    assert "BOTTEGA_MCP_ADMIN_PASSWORD_HASH" in done.stderr
    assert admin_env.get("BOTTEGA_MCP_ADMIN_PASSWORD_HASH", "\0") not in done.stderr


def test_hash_password_reads_the_password_from_stdin_and_prints_an_argon2id_hash():
    done = run_module("hash-password", stdin=PASSWORD + "\n")
    assert done.returncode == 0, done.stderr
    printed = done.stdout.strip()
    assert printed.startswith("$argon2id$")
    assert PASSWORD not in done.stdout + done.stderr
    assert PasswordHasher().verify(printed, PASSWORD)
    # what it prints is what the server takes
    settings = Settings.from_env(
        {**MINIMAL, "BOTTEGA_MCP_ADMIN_USERNAME": USERNAME, "BOTTEGA_MCP_ADMIN_PASSWORD_HASH": printed}
    )
    assert settings.admin_password_hash == printed


def test_hash_password_never_takes_the_password_as_an_argument():
    done = run_module("hash-password", PASSWORD, stdin=PASSWORD + "\n")
    assert done.returncode == 2
    assert "$argon2" not in done.stdout
    short = run_module("hash-password", stdin="short\n")
    assert short.returncode != 0
    assert "at least" in short.stderr
    assert run_module("serve-something").returncode == 2


# --- the parts of a sign-in (no database) -----------------------------------------------------------------


def request_with(headers: dict[str, str], client: tuple[str, int] | None = ("203.0.113.7", 50000)) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/images/admin/sign-in",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
        "client": client,
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("headers", "refused"),
    [
        ({"Sec-Fetch-Site": "same-origin", "Host": "media.example.org"}, False),
        ({"Sec-Fetch-Site": "none", "Host": "media.example.org"}, False),
        ({"Sec-Fetch-Site": "same-site", "Host": "media.example.org"}, True),
        ({"Sec-Fetch-Site": "cross-site", "Host": "media.example.org"}, True),
        # a cross-site browser that also sends a matching Origin is still refused
        (
            {
                "Sec-Fetch-Site": "cross-site",
                "Origin": "https://media.example.org",
                "Host": "media.example.org",
            },
            True,
        ),
        ({"Origin": "https://media.example.org", "Host": "media.example.org"}, False),
        ({"Origin": "https://media.example.org:443", "Host": "media.example.org"}, False),
        ({"Origin": "http://localhost:8000", "Host": "localhost:8000"}, False),
        ({"Origin": "https://evil.example.net", "Host": "media.example.org"}, True),
        ({"Origin": "https://media.example.org.evil.example.net", "Host": "media.example.org"}, True),
        ({"Origin": "null", "Host": "media.example.org"}, True),
        ({"Host": "media.example.org"}, True),
    ],
)
def test_a_post_from_another_site_is_recognised(headers, refused):
    assert cross_site(request_with(headers)) is refused


def test_failed_sign_ins_count_against_the_peer_address():
    assert client_of(request_with({}, ("203.0.113.7", 1))) == "203.0.113.7"
    assert client_of(request_with({}, ("::ffff:203.0.113.7", 1))) == "203.0.113.7"
    # an IPv6 client has a whole /64 to pick addresses from
    assert client_of(request_with({}, ("2001:db8:1:2:3:4:5:6", 1))) == "2001:db8:1:2::/64"
    assert client_of(request_with({}, ("2001:db8:1:2:ffff::1", 1))) == "2001:db8:1:2::/64"
    # a header the client sets is not believed (uvicorn rewrites the peer for trusted proxies only)
    assert client_of(request_with({"X-Forwarded-For": "198.51.100.1"}, ("203.0.113.7", 1))) == "203.0.113.7"


class Monotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def offline_account(monotonic: Monotonic | None = None) -> AdminAccount:
    """An account whose failed sign-ins never reach the database."""
    return AdminAccount(
        USERNAME,
        PASSWORD_HASH,
        db=None,  # type: ignore[arg-type]
        key=b"k" * 32,
        lifetime_seconds=3600,
        monotonic=monotonic or Monotonic(),
    )


@pytest.mark.anyio
async def test_five_failures_in_fifteen_minutes_block_the_client_until_the_oldest_leaves_the_window():
    clock = Monotonic()
    account = offline_account(clock)
    for _ in range(MAX_FAILURES):
        assert await account.sign_in(USERNAME, "wrong password", client="203.0.113.7") is None
        clock.now += 10
    with pytest.raises(SignInLimited) as limited:
        await account.sign_in(USERNAME, PASSWORD, client="203.0.113.7")
    assert limited.value.retry_after == admin_auth.FAILURE_WINDOW_SECONDS - MAX_FAILURES * 10
    # another client is not blocked
    assert await account.sign_in("someone", "wrong", client="198.51.100.1") is None
    clock.now += limited.value.retry_after
    assert account.limited("203.0.113.7") is None
    assert await account.sign_in(USERNAME, "still wrong", client="203.0.113.7") is None
    assert account.limited("203.0.113.7") is not None


@pytest.mark.anyio
async def test_at_most_two_passwords_are_checked_at_once(monkeypatch):
    account = offline_account()
    running = 0
    most = 0
    lock = threading.Lock()

    def slow_verify(password: str) -> bool:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return False

    monkeypatch.setattr(account, "_verify", slow_verify)
    async with anyio.create_task_group() as group:
        for index in range(6):
            group.start_soon(lambda index=index: account.sign_in(USERNAME, "x", client=f"203.0.113.{index}"))
    assert most == MAX_PASSWORD_CHECKS


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ({"prompt": "a lighthouse", "aspect": "16:9"}, {"prompt": "a lighthouse", "aspect": "16:9"}),
        ({"api_key": "sk-abcdefghijklmnop"}, {"api_key": admin.REMOVED}),
        ({"Authorization": "Bearer abc.def"}, {"Authorization": admin.REMOVED}),
        ({"token": "x"}, {"token": admin.REMOVED}),
        (
            {"client_secret": "x", "password": "y", "cookie": "z"},
            dict.fromkeys(("client_secret", "password", "cookie"), admin.REMOVED),
        ),
        ({"nested": {"refresh_token": "x", "ok": 1}}, {"nested": {"refresh_token": admin.REMOVED, "ok": 1}}),
        ({"note": "use Bearer abcdef1234567890XYZ please"}, {"note": f"use {admin.REMOVED} please"}),
        ({"note": "key sk-0123456789abcdef01"}, {"note": f"key {admin.REMOVED}"}),
        *[
            ({field: text}, {field: text})
            for field in ("prompt", "note")
            for text in ("a standard bearer of the king rides at dawn", "the flagbearer holds a banner")
        ],
        (
            {"prompt": "use Bearer abcdef1234567890XYZ please"},
            {"prompt": "use Bearer abcdef1234567890XYZ please"},
        ),
        (
            {"note": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl"},
            {"note": admin.REMOVED},
        ),
        ({"image": "data:image/png;base64," + "A" * 200}, {"image": "[data URL of 222 characters removed]"}),
        ({"images": ["Q" * 300, "last"]}, {"images": ["[300 characters of encoded data removed]", "last"]}),
        ({"image": "img_0123456789"}, {"image": "img_0123456789"}),
        (
            {"image": "file:f0a11ce0-0000-4000-8000-000000000001"},
            {"image": "file:f0a11ce0-0000-4000-8000-000000000001"},
        ),
        ({"seconds": 8, "loop": True, "none": None}, {"seconds": 8, "loop": True, "none": None}),
    ],
)
def test_job_arguments_are_shown_without_secrets_or_data(given, shown):
    assert admin.shown_arguments(given) == shown


# --- the pages (database) ----------------------------------------------------------------------------------


class Browser:
    """A browser on the admin pages. It keeps the __Host- cookies itself (they are Secure, and the test server
    speaks plain HTTP on localhost, where browsers keep them too) and sends what a browser sends with a form
    of the same site."""

    def __init__(self, stack) -> None:
        self.stack = stack
        self.cookies: dict[str, str] = {}
        self.http = httpx2.Client(base_url=stack.url, timeout=30)

    def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: Any):
        sent = dict(headers or {})
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
        response = self.http.request(method, path, headers=sent, **kwargs)
        for line in response.headers.get_list("set-cookie"):
            cookie = SimpleCookie()
            cookie.load(line)
            for name, morsel in cookie.items():
                if morsel["max-age"] == "0" or not morsel.value:
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value
        return response

    def get(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("GET", path, **kwargs)

    def post(
        self, path: str, data: dict[str, str], *, site: str | None = "same-origin", **headers: str
    ) -> httpx2.Response:
        sent = dict(headers)
        if site is not None:
            sent["Sec-Fetch-Site"] = site
        return self.request("POST", path, data=data, headers=sent)

    def submit(self, page: httpx2.Response, action: str, **extra: str) -> httpx2.Response:
        """Send the form of `page` whose address ends in `action`, from that page."""
        target, token = form_of(page, action)
        return self.post(urljoin(str(page.url), target), {"form": token, **extra})

    def sign_in(self, username: str = USERNAME, password: str = PASSWORD) -> httpx2.Response:
        page = self.get(ADMIN + "sign-in")
        assert page.status_code == 200, page.text
        return self.submit(page, "sign-in", username=username, password=password)

    def moved(self) -> None:
        """Go on with the server the stack runs now (a restarted one listens on another port)."""
        self.http.close()
        self.http = httpx2.Client(base_url=self.stack.url, timeout=30)

    def close(self) -> None:
        self.http.close()


def form_of(page: httpx2.Response, action: str) -> tuple[str, str]:
    for target, value in FORM.findall(page.text):
        if html.unescape(target).endswith(action):
            return html.unescape(target), html.unescape(value)
    raise AssertionError(f"no form for {action} in {page.url}")


def location(response: httpx2.Response) -> str:
    """Where a redirect leads, as a path."""
    assert response.status_code == 303, (response.status_code, response.text[:300])
    return urlsplit(urljoin(str(response.url), response.headers["location"])).path


def assert_admin_headers(response: httpx2.Response) -> None:
    policy = response.headers["content-security-policy"]
    assert policy.startswith("default-src 'none';")
    for part in (
        "img-src 'self'",
        "media-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
    ):
        assert part in policy
    assert f"style-src 'sha256-{pages.STYLE_HASH}'" in policy
    assert "script-src" not in policy
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    if response.headers.get("content-type", "").startswith("text/html"):
        assert "<script" not in response.text
        assert "http://" not in response.text
        assert "https://" not in response.text


def admin_settings(**overrides: Any) -> dict[str, Any]:
    return {
        "public_url": PUBLIC_URL,
        "admin_username": USERNAME,
        "admin_password_hash": PASSWORD_HASH,
        **overrides,
    }


@pytest.fixture
def started(stack):
    return stack.start(**admin_settings())


@pytest.fixture
def browser(started):
    browser = Browser(started)
    yield browser
    browser.close()


@pytest.fixture
def signed_in(browser):
    assert location(browser.sign_in()) == ADMIN
    return browser


def connect(stack, token: str, chat_id: str | None = None) -> McpClient:
    client = stack.client(token, chat_id=chat_id)
    client.initialize()
    return client


@pytest.fixture
def alice(started):
    return connect(started, ALICE_TOKEN, chat_id="chat-1")


@pytest.fixture
def bob(started):
    return connect(started, BOB_TOKEN)


def ok(result: ToolResult) -> ToolResult:
    assert not result.is_error, result.text
    return result


def query(stack, sql: str, *params: Any) -> list[dict[str, Any]]:
    with psycopg.connect(stack.database_url) as connection:
        connection.row_factory = psycopg.rows.dict_row
        return connection.execute(sql, params).fetchall()  # type: ignore[arg-type]


def execute(stack, sql: str, *params: Any) -> None:
    with psycopg.connect(stack.database_url) as connection:
        connection.execute(sql, params)  # type: ignore[arg-type]


def handles(page: httpx2.Response) -> list[str]:
    """The results a list page shows, in order."""
    return list(
        dict.fromkeys(re.findall(r'<li class="card"><a href="((?:img|vid)_[0-9a-f]{10})"', page.text))
    )


def job_ids(page: httpx2.Response) -> list[str]:
    return re.findall(r'<li><a href="(job_[A-Za-z0-9_-]{22})"', page.text)


def metric(stack, outcome: str) -> float:
    body = httpx2.get(stack.url + "/metrics").text
    match = re.search(r'^bottega_mcp_admin_sign_ins_total\{outcome="' + outcome + r'"\} (\S+)$', body, re.M)
    return float(match.group(1)) if match else 0.0


PAGES = ["", "results/", "jobs/", "stats", "stats?by=user&every=week"]


def test_without_the_admin_account_every_admin_address_is_not_found(stack):
    for settings in ({"public_url": PUBLIC_URL}, {}):
        stack.start(**settings)
        for method in ("GET", "POST", "HEAD", "PUT", "DELETE"):
            for path in ("/images/admin", ADMIN, ADMIN + "sign-in", ADMIN + "results/", ADMIN + "a/b/c?x=1"):
                response = httpx2.request(method, stack.url + path, data={"username": USERNAME})
                assert response.status_code == 404, (method, path)
                if method != "HEAD":
                    assert response.json() == {"error": "not found"}
                assert SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_sign_in_opens_a_session_in_a_host_cookie(started, browser, caplog):
    caplog.set_level(logging.INFO, logger="bottega_mcp.admin")
    page = browser.get(ADMIN + "sign-in")
    assert page.status_code == 200
    assert_admin_headers(page)
    assert 'type="password"' in page.text
    nonce = page.headers["set-cookie"]
    assert nonce.startswith(SIGN_IN_COOKIE + "=")
    signed = browser.submit(page, "sign-in", username=USERNAME, password=PASSWORD)
    assert location(signed) == ADMIN
    assert_admin_headers(signed)
    [cookie_line] = [
        line for line in signed.headers.get_list("set-cookie") if line.startswith(SESSION_COOKIE + "=")
    ]
    attributes = [part.strip().lower() for part in cookie_line.split(";")]
    assert {"httponly", "path=/", "samesite=strict", "secure"} <= set(attributes)
    assert not any(part.startswith("domain") for part in attributes)
    lifetime = int(started.settings.admin_session_hours * 3600)
    [max_age] = [int(part.split("=")[1]) for part in attributes if part.startswith("max-age=")]
    assert lifetime - 5 <= max_age <= lifetime
    token = browser.cookies[SESSION_COOKIE]
    assert len(token) >= 43
    # the database keeps a hash of the token, never the token
    [row] = query(started, "SELECT * FROM admin_session")
    assert row["token_sha256"] == admin_auth.token_key(token)
    assert token not in json.dumps(row, default=str)
    lasts = (row["expires_at"] - row["created_at"]).total_seconds()
    assert abs(lasts - started.settings.admin_session_hours * 3600) < 1
    assert location(browser.get(ADMIN)) == ADMIN + "results/"
    listing = browser.get(ADMIN + "results/")
    assert listing.status_code == 200
    assert_admin_headers(listing)
    assert "Sign out" in listing.text
    # signed in, the sign-in form leads on to the pages
    assert location(browser.get(ADMIN + "sign-in")) == ADMIN
    assert metric(started, "ok") == 1
    assert PASSWORD not in caplog.text
    assert token not in caplog.text


def test_every_page_and_form_needs_a_session(started, alice, browser):
    image = ok(alice.call("generate_image", prompt="alice's secret lighthouse"))
    job = query(started, "SELECT id FROM job")[0]["id"]
    paths = [
        *PAGES,
        f"results/{image.handle}",
        f"results/{image.handle}/file",
        f"results/{image.handle}/download",
        f"results/{image.handle}/thumb",
        f"results/{image.handle}/delete",
        f"jobs/{job}",
        f"jobs/{job}/delete",
    ]
    for cookie in (None, "not-a-session", "x" * 43):
        browser.cookies = {} if cookie is None else {SESSION_COOKIE: cookie}
        for path in paths:
            response = browser.get(ADMIN + path)
            assert location(response) == ADMIN + "sign-in", path
            assert_admin_headers(response)
            assert "lighthouse" not in response.text
        for path in (
            f"results/{image.handle}/pin",
            f"results/{image.handle}/delete",
            f"jobs/{job}/cancel",
            f"jobs/{job}/delete",
            "sign-out",
        ):
            response = browser.post(ADMIN + path, {"form": "anything"})
            assert response.status_code == 403, path
            assert_admin_headers(response)
    assert query(started, "SELECT pinned_at, expired_at FROM result") == [
        {"pinned_at": None, "expired_at": None}
    ]
    assert len(query(started, "SELECT id FROM job")) == 1


def test_a_wrong_username_or_password_is_refused_and_logged_without_secrets(started, browser, caplog):
    caplog.set_level(logging.INFO, logger="bottega_mcp.admin")
    for username, password in (
        (USERNAME, "wrong password 1"),
        ("root", PASSWORD),
        ("", ""),
        (USERNAME, PASSWORD + " "),
    ):
        refused = browser.sign_in(username, password)
        assert refused.status_code == 401
        assert_admin_headers(refused)
        assert "Wrong username or password" in refused.text
        assert SESSION_COOKIE not in browser.cookies
    assert query(started, "SELECT * FROM admin_session") == []
    assert metric(started, "failed") == 4
    assert "failed sign-in from 127.0.0.1" in caplog.text
    assert "wrong password" not in caplog.text
    assert PASSWORD not in caplog.text
    # the labels never name a user
    assert USERNAME not in httpx2.get(started.url + "/metrics").text


def test_six_wrong_passwords_answer_429_also_for_the_right_one(started, browser):
    for _ in range(MAX_FAILURES):
        assert browser.sign_in(USERNAME, "wrong password").status_code == 401
    for password in ("wrong password", PASSWORD):
        limited = browser.sign_in(USERNAME, password)
        assert limited.status_code == 429
        assert_admin_headers(limited)
        assert int(limited.headers["retry-after"]) > 0
        assert "Too many failed sign-ins" in limited.text
    assert SESSION_COOKIE not in browser.cookies
    assert metric(started, "limited") == 2


def test_every_sign_in_answers_a_second_after_it_came_at_the_earliest(started, browser, monkeypatch):
    monkeypatch.setattr(admin, "SIGN_IN_DELAY_SECONDS", 1.0)
    for password in ("wrong password", PASSWORD):
        page = browser.get(ADMIN + "sign-in")
        target, token = form_of(page, "sign-in")
        began = time.monotonic()
        answer = browser.post(ADMIN + target, {"form": token, "username": USERNAME, "password": password})
        assert time.monotonic() - began >= 1.0
        assert answer.status_code in (303, 401)
    began = time.monotonic()
    assert browser.post(ADMIN + "sign-in", {"form": "forged"}).status_code == 403
    assert time.monotonic() - began >= 1.0


def test_sign_in_needs_the_form_token_of_its_cookie_and_the_same_site(started, browser):
    page = browser.get(ADMIN + "sign-in")
    _, token = form_of(page, "sign-in")
    fields = {"form": token, "username": USERNAME, "password": PASSWORD}
    nonce = browser.cookies[SIGN_IN_COOKIE]

    def send(cookie: str | None, data: dict[str, str], **kwargs: Any) -> int:
        # a refused sign-in sends a new form with a new cookie: each try starts from the first one
        browser.cookies = {} if cookie is None else {SIGN_IN_COOKIE: cookie}
        return browser.post(ADMIN + "sign-in", data, **kwargs).status_code

    assert send(None, fields) == 403  # no cookie
    assert send(nonce + "x", fields) == 403  # another cookie
    assert send(nonce, {**fields, "form": token[:-1]}) == 403
    assert send(nonce, fields, site="cross-site") == 403
    assert send(nonce, fields, site="same-site") == 403
    assert send(nonce, fields, site=None, Origin="https://evil.example.net") == 403
    assert send(nonce, fields, site=None) == 403  # neither header
    assert query(started, "SELECT * FROM admin_session") == []
    assert metric(started, "refused") == 7
    assert metric(started, "failed") == 0
    host = urlsplit(started.url).netloc
    assert send(nonce, fields, site=None, Origin=f"http://{host}") == 303
    assert SESSION_COOKIE in browser.cookies


def test_forms_need_the_sessions_token_and_the_same_site(started, alice, bob, signed_in):
    image = ok(bob.call("generate_image", prompt="bob's"))
    page = signed_in.get(ADMIN + f"results/{image.handle}")
    target, token = form_of(page, "/pin")
    pin = ADMIN + "results/" + target
    other = Browser(started)
    assert location(other.sign_in()) == ADMIN
    other_page = other.get(ADMIN + f"results/{image.handle}")
    _, other_token = form_of(other_page, "/pin")
    assert other_token != token
    assert signed_in.post(pin, {"form": other_token}).status_code == 403
    assert signed_in.post(pin, {}).status_code == 403
    assert signed_in.post(pin, {"form": token}, site="cross-site").status_code == 403
    assert (
        signed_in.post(pin, {"form": token}, site=None, Origin="https://evil.example.net").status_code == 403
    )
    assert signed_in.post(pin, {"form": token}, site=None).status_code == 403
    assert query(started, "SELECT pinned_at FROM result") == [{"pinned_at": None}]
    # a cross-site delete is refused before anything happens
    _, delete_token = form_of(signed_in.get(ADMIN + f"results/{image.handle}/delete"), "delete")
    refused = signed_in.post(
        ADMIN + f"results/{image.handle}/delete", {"form": delete_token}, site="cross-site"
    )
    assert refused.status_code == 403
    assert_admin_headers(refused)
    assert query(started, "SELECT expired_at FROM result") == [{"expired_at": None}]
    # from the page itself (a typed address sends Sec-Fetch-Site: none)
    assert location(signed_in.post(pin, {"form": token}, site="none")) == ADMIN + f"results/{image.handle}"
    other.close()


def test_sign_out_ends_the_session_for_good(started, signed_in):
    token = signed_in.cookies[SESSION_COOKIE]
    page = signed_in.get(ADMIN + "results/")
    out = signed_in.submit(page, "sign-out")
    assert location(out) == ADMIN + "sign-in"
    assert_admin_headers(out)
    assert SESSION_COOKIE not in signed_in.cookies
    assert query(started, "SELECT * FROM admin_session") == []
    signed_in.cookies[SESSION_COOKIE] = token
    assert location(signed_in.get(ADMIN + "results/")) == ADMIN + "sign-in"


def test_an_expired_session_is_refused_and_removed_at_the_next_sign_in(started, signed_in):
    token = signed_in.cookies[SESSION_COOKIE]
    execute(started, "UPDATE admin_session SET expires_at = now() - interval '1 second'")
    assert location(signed_in.get(ADMIN + "results/")) == ADMIN + "sign-in"
    other = Browser(started)
    assert location(other.sign_in()) == ADMIN
    [row] = query(started, "SELECT token_sha256 FROM admin_session")
    assert row["token_sha256"] != admin_auth.token_key(token)
    other.close()


def test_a_session_does_not_renew_itself(started, signed_in):
    [before] = query(started, "SELECT expires_at, last_seen_at FROM admin_session")
    execute(started, "UPDATE admin_session SET last_seen_at = last_seen_at - interval '1 hour'")
    assert signed_in.get(ADMIN + "results/").status_code == 200
    [after] = query(started, "SELECT expires_at, last_seen_at FROM admin_session")
    assert after["expires_at"] == before["expires_at"]
    assert after["last_seen_at"] >= before["last_seen_at"]


def test_a_session_survives_a_restart_and_ends_when_the_hash_changes(stack):
    stack.start(**admin_settings())
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    token = browser.cookies[SESSION_COOKIE]
    stack.start(**admin_settings())
    browser.moved()
    assert browser.get(ADMIN + "results/").status_code == 200
    stack.start(**admin_settings(admin_password_hash=OTHER_HASH))
    browser.moved()
    assert location(browser.get(ADMIN + "results/")) == ADMIN + "sign-in"
    assert query(stack, "SELECT * FROM admin_session") == []
    # the old password no longer opens anything; going back to the old hash does not bring the session back
    assert browser.sign_in().status_code == 401
    stack.start(**admin_settings())
    browser.moved()
    browser.cookies[SESSION_COOKIE] = token
    assert location(browser.get(ADMIN + "results/")) == ADMIN + "sign-in"
    # a new username ends the sessions too
    assert location(browser.sign_in()) == ADMIN
    stack.start(**admin_settings(admin_username="operator"))
    browser.moved()
    assert location(browser.get(ADMIN + "results/")) == ADMIN + "sign-in"
    browser.close()


@pytest.mark.anyio
async def test_a_session_lasts_its_fixed_lifetime_and_the_sweep_removes_it(database_url):
    db = Database(database_url)
    await db.open()
    now = [1_800_000_000.0]
    account = AdminAccount(
        USERNAME, PASSWORD_HASH, db=db, key=b"k" * 32, lifetime_seconds=3600, clock=lambda: now[0]
    )
    try:
        signed = await account.sign_in(USERNAME, PASSWORD, client="203.0.113.7")
        assert signed is not None
        token, session = signed
        assert session.expires_at == now[0] + 3600
        now[0] += 3599
        assert await account.session(token) is not None
        assert account.remaining(session) == 1
        now[0] += 1
        assert await account.session(token) is None
        await account.purge()
        async with db.connection() as connection:
            cursor = await connection.execute("SELECT count(*) FROM admin_session")
            assert await cursor.fetchone() == (0,)
    finally:
        await db.close()


# --- what the admin sees ---------------------------------------------------------------------------------


def test_the_results_list_shows_every_users_results_newest_first(started, alice, bob, signed_in):
    first = ok(alice.call("generate_image", prompt="alice's lighthouse"))
    second = ok(bob.call("generate_image", prompt="bob's harbour"))
    video = VIDEO_HANDLE.search(ok(alice.call("generate_video", prompt="alice's waves")).text).group(0)  # type: ignore[union-attr]
    deleted = ok(bob.call("generate_image", prompt="bob's deleted one"))
    confirm = signed_in.get(ADMIN + f"results/{deleted.handle}/delete")
    assert location(signed_in.submit(confirm, "delete")) == ADMIN + "results/"
    page = signed_in.get(ADMIN + "results/")
    assert page.status_code == 200
    assert handles(page) == [deleted.handle, video, second.handle, first.handle]
    text = html.unescape(page.text)
    assert "alice's lighthouse" in text
    assert "bob's harbour" in text
    for shown in (
        ALICE_ID,
        BOB_ID,
        "via openwebui",
        "generate_image",
        "generate_video",
        started.settings.default_model,
        "Expires ",
        "Deleted",
    ):
        assert shown in text, shown
    # the thumbnail of another user's result
    thumb = signed_in.get(ADMIN + f"results/{second.handle}/thumb")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"].startswith("image/")
    assert_admin_headers(thumb)
    poster = signed_in.get(ADMIN + f"results/{video}/thumb")
    assert poster.status_code == 200


def test_a_results_filter_ending_on_the_last_day_means_no_end_date(started, alice, signed_in):
    ok(alice.call("generate_image", prompt="alice's"))
    page = signed_in.get(ADMIN + "results/?to=9999-12-31")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "alice&#x27;s" in page.text or "alice's" in page.text


def test_the_results_list_filters_and_its_pages_keep_the_filters(started, alice, bob, signed_in, monkeypatch):
    monkeypatch.setattr(pages, "PAGE_SIZE", 2)
    made = [ok(alice.call("generate_image", prompt=f"alice {n}")).handle for n in range(5)]
    bobs = ok(bob.call("generate_image", prompt="bob's")).handle
    edited = ok(alice.call("edit_image", prompt="night", image="last")).handle
    video = VIDEO_HANDLE.search(ok(bob.call("generate_video", prompt="waves")).text).group(0)  # type: ignore[union-attr]

    def seen(query_string: str) -> list[str]:
        found: list[str] = []
        page = signed_in.get(ADMIN + "results/" + query_string)
        while True:
            assert page.status_code == 200
            found += handles(page)
            older = re.search(r'<a class="button" href="\./(\?[^"]*)">Older</a>', page.text)
            if older is None:
                return found
            link = html.unescape(older.group(1))
            assert "user=" in link or "user" not in query_string
            page = signed_in.get(ADMIN + "results/" + link)

    newest_first = [video, edited, bobs, *made[::-1]]
    assert seen("") == newest_first
    assert seen(f"?user={ALICE_ID}") == [edited, *made[::-1]]
    assert seen(f"?user={BOB_ID}") == [video, bobs]
    assert seen("?kind=video") == [video]
    assert seen("?kind=image&user=" + BOB_ID) == [bobs]
    assert seen("?tool=edit_image") == [edited]
    assert seen(f"?model={started.settings.video_model}") == [video]
    today = datetime.now(UTC).date()
    assert seen(f"?from={today}&to={today}") == newest_first
    assert seen(f"?to={today - timedelta(days=1)}") == []
    assert seen(f"?from={today + timedelta(days=1)}") == []
    # unknown values are ignored, not an error
    assert seen("?kind=sound&tool=rm&from=2026-02-30&before=nonsense") == newest_first
    # the newer link of a filtered page goes back with the filter
    page = signed_in.get(ADMIN + f"results/?user={ALICE_ID}&before={made[3]}")
    assert handles(page) == [made[2], made[1]]
    newer = html.unescape(re.search(r'href="\./(\?[^"]*)">Newer</a>', page.text).group(1))  # type: ignore[union-attr]
    assert parse_qs(newer[1:])["user"] == [ALICE_ID]
    assert handles(signed_in.get(ADMIN + "results/" + newer)) == [made[4], made[3]]
    # the filter form shows what is chosen
    form = signed_in.get(ADMIN + f"results/?user={BOB_ID}&kind=video").text
    assert f'name="user" value="{BOB_ID}"' in form
    assert '<option value="video" selected>' in form


def test_the_admin_opens_pins_and_deletes_another_users_result(started, alice, bob, signed_in):
    image = ok(bob.call("generate_image", prompt="bob's harbour"))
    ok(alice.call("generate_image", prompt="alice's"))
    page = signed_in.get(ADMIN + f"results/{image.handle}")
    assert page.status_code == 200
    assert_admin_headers(page)
    text = html.unescape(page.text)
    for shown in ("bob's harbour", BOB_ID, "openwebui", "generate_image", started.settings.default_model):
        assert shown in text
    assert f'href="{image.handle}/download"' in page.text
    download = signed_in.get(ADMIN + f"results/{image.handle}/download")
    assert download.status_code == 200
    assert download.headers["content-disposition"].startswith("attachment")
    assert_admin_headers(download)
    assert location(signed_in.submit(page, "/pin")) == ADMIN + f"results/{image.handle}"
    [row] = query(started, "SELECT pinned_at, pinned_by FROM result WHERE handle = %s", image.handle)
    assert row["pinned_at"] is not None
    assert row["pinned_by"] == ACTOR
    pinned = signed_in.get(ADMIN + f"results/{image.handle}")
    assert "never while pinned" in pinned.text
    assert location(signed_in.submit(pinned, "/unpin")) == ADMIN + f"results/{image.handle}"
    assert query(started, "SELECT pinned_at FROM result WHERE handle = %s", image.handle) == [
        {"pinned_at": None}
    ]
    # deleting asks first, naming whose result it is
    confirm = signed_in.get(ADMIN + f"results/{image.handle}/delete")
    assert confirm.status_code == 200
    assert f"of {BOB_ID}" in confirm.text
    assert query(started, "SELECT expired_at FROM result WHERE handle = %s", image.handle) == [
        {"expired_at": None}
    ]
    assert location(signed_in.submit(confirm, "delete")) == ADMIN + "results/"
    [row] = query(started, "SELECT expired_at, deleted_by FROM result WHERE handle = %s", image.handle)
    assert row["expired_at"] is not None
    assert row["deleted_by"] == ACTOR
    assert signed_in.get(ADMIN + f"results/{image.handle}/file").status_code == 404
    history = signed_in.get(ADMIN + f"results/{image.handle}")
    assert history.status_code == 200
    assert f"by {ACTOR}" in history.text


def test_the_admin_sees_pin_usage_and_a_pin_over_the_limit_is_refused_on_the_result_page(stack):
    stack.start(**admin_settings())
    alice, bob = connect(stack, ALICE_TOKEN, chat_id="chat-1"), connect(stack, BOB_TOKEN)
    kept = ok(alice.call("generate_image", prompt="alice's")).handle
    other = ok(bob.call("generate_image", prompt="bob's")).handle
    ok(alice.call("pin_result", handle=kept))
    sizes = {row["handle"]: row["size_bytes"] for row in query(stack, "SELECT * FROM result")}
    pinned, needed = sizes[kept], sizes[other]
    # the next server lets pins take just what is pinned now
    stack.start(**admin_settings(pin_max_bytes=pinned))
    browser = Browser(stack)
    try:
        assert location(browser.sign_in()) == ADMIN
        usage = PinUsage(pinned=pinned, limit=pinned)
        results = browser.get(ADMIN + "results/")
        assert pages.pins_html(usage) in results.text
        assert "the limit of all users&#x27; pins" in results.text
        page = browser.get(ADMIN + f"results/{other}")
        assert pages.pins_html(usage) in page.text
        refused = browser.submit(page, "/pin")
        assert refused.status_code == 303
        assert refused.headers["location"] == f"../{other}?refused=pin"
        assert query(stack, "SELECT pinned_at FROM result WHERE handle = %s", other) == [{"pinned_at": None}]
        page = browser.get(ADMIN + f"results/{other}?refused=pin")
        assert page.status_code == 200
        assert_admin_headers(page)
        alert = f'<p class="error alert" role="alert">{html.escape(pin_refusal(usage, needed))}</p>'
        assert alert in page.text
        # unpinning is always allowed, and makes room for the other pin
        assert location(browser.submit(browser.get(ADMIN + f"results/{kept}"), "/unpin")) == (
            ADMIN + f"results/{kept}"
        )
        assert location(browser.submit(browser.get(ADMIN + f"results/{other}"), "/pin")) == (
            ADMIN + f"results/{other}"
        )
        [row] = query(stack, "SELECT pinned_by FROM result WHERE handle = %s", other)
        assert row["pinned_by"] == ACTOR
        # pins over a lowered limit stay, and the pages say so
        stack.start(**admin_settings(pin_max_bytes=1))
        browser.moved()
        results = browser.get(ADMIN + "results/")
        assert "Over the limit: new pins are refused" in results.text
        assert query(stack, "SELECT pinned_at IS NOT NULL AS kept FROM result WHERE handle = %s", other) == [
            {"kept": True}
        ]
    finally:
        browser.close()


def test_a_video_is_served_with_byte_ranges(started, alice, signed_in):
    video = VIDEO_HANDLE.search(ok(alice.call("generate_video", prompt="waves")).text).group(0)  # type: ignore[union-attr]
    page = signed_in.get(ADMIN + f"results/{video}")
    assert f'<video src="{video}/file"' in page.text
    data = mp4(4096, started.settings.video_model)
    part = signed_in.get(ADMIN + f"results/{video}/file", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.headers["content-range"] == "bytes 100-199/4096"
    assert part.content == data[100:200]
    assert_admin_headers(part)


def test_the_jobs_list_filters_and_pages(started, alice, bob, signed_in, monkeypatch):
    monkeypatch.setattr(pages, "PAGE_SIZE", 2)
    for n in range(3):
        ok(alice.call("generate_image", prompt=f"alice {n}"))
    ok(bob.call("generate_image", prompt="bob"))
    started.gateway.behaviours[started.settings.default_model] = Behaviour(mode="http")
    started.gateway.behaviours[started.settings.fallback_model] = Behaviour(mode="http")
    assert bob.call("generate_image", prompt="fails").is_error
    everything = [row["id"] for row in query(started, "SELECT id FROM job ORDER BY created_at DESC, id DESC")]
    assert len(everything) == 5

    def seen(query_string: str) -> list[str]:
        found: list[str] = []
        page = signed_in.get(ADMIN + "jobs/" + query_string)
        while True:
            assert page.status_code == 200
            assert_admin_headers(page)
            found += job_ids(page)
            older = re.search(r'<a class="button" href="\./(\?[^"]*)">Older</a>', page.text)
            if older is None:
                return found
            page = signed_in.get(ADMIN + "jobs/" + html.unescape(older.group(1)))

    assert seen("") == everything
    bobs = [
        row["id"]
        for row in query(
            started, "SELECT id FROM job WHERE user_id = %s ORDER BY created_at DESC, id DESC", BOB_ID
        )
    ]
    assert seen(f"?user={BOB_ID}") == bobs
    failed = [row["id"] for row in query(started, "SELECT id FROM job WHERE state = 'failed'")]
    assert seen("?state=failed") == failed
    assert seen(f"?state=succeeded&user={BOB_ID}&tool=generate_image") == [bobs[1]]
    assert seen("?tool=generate_video") == []


def test_the_job_page_shows_timings_and_arguments_without_secrets(started, alice, signed_in):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    [job] = query(started, "SELECT * FROM job")
    arguments = {
        "prompt": "a lighthouse",
        "api_key": "sk-live-0123456789abcdef",
        "headers": {"Authorization": "Bearer abcdefghijkl"},
        "image": "data:image/png;base64," + "iVBORw0KGgo" * 40,
        "blob": "A" * 500,
    }
    execute(started, "UPDATE job SET arguments = %s::jsonb WHERE id = %s", json.dumps(arguments), job["id"])
    page = signed_in.get(ADMIN + f"jobs/{job['id']}")
    assert page.status_code == 200
    assert_admin_headers(page)
    text = html.unescape(page.text)
    for gone in ("sk-live-0123456789abcdef", "abcdefghijkl", "iVBORw0KGgo", "A" * 100):
        assert gone not in text
    assert "[removed]" in text
    assert "characters removed]" in text
    assert "a lighthouse" in text
    for label in ("Created", "Started", "Finished", "Duration", "Caller", ALICE_ID):
        assert label in text, label
    assert f'href="../results/{image.handle}"' in page.text
    assert signed_in.get(ADMIN + "jobs/job_" + "x" * 22).status_code == 404
    assert signed_in.get(ADMIN + "jobs/not-a-job").status_code == 404


def test_the_admin_cancels_another_users_running_job_and_deletes_it(started, bob, signed_in):
    # a video the model takes a minute to make (the stub answers each status check at once)
    started.gateway.behaviours[started.settings.video_model] = Behaviour(seconds=60)
    started_job = bob.call("generate_video", prompt="slow", background=True)
    job_id = JOB_ID.search(started_job.text).group(0)  # type: ignore[union-attr]
    page = signed_in.get(ADMIN + f"jobs/{job_id}")
    assert "running" in page.text
    assert f'href="{job_id}/delete"' not in page.text
    # a running job cannot be deleted
    _, token = form_of(page, "/cancel")
    assert signed_in.post(ADMIN + f"jobs/{job_id}/delete", {"form": token}).status_code == 409
    assert (
        signed_in.post(ADMIN + f"jobs/{job_id}/cancel", {"form": token}, site="cross-site").status_code == 403
    )
    assert query(started, "SELECT state FROM job") == [{"state": "running"}]
    assert location(signed_in.submit(page, "/cancel")) == ADMIN + f"jobs/{job_id}"
    assert query(started, "SELECT state FROM job") == [{"state": "cancelled"}]
    assert "cancelled" in bob.call("check_job", job_id=job_id).text
    confirm = signed_in.get(ADMIN + f"jobs/{job_id}/delete")
    assert confirm.status_code == 200
    assert BOB_ID in confirm.text
    assert location(signed_in.submit(confirm, "delete")) == ADMIN + "jobs/"
    assert query(started, "SELECT * FROM job") == []
    assert signed_in.get(ADMIN + f"jobs/{job_id}").status_code == 404


def stats_row(page: httpx2.Response, name: str) -> list[str]:
    """The figures of the first row named `name` (a period or a key) in the statistics page."""
    match = re.search(
        r"<t[hd](?: scope=\"row\")?>"
        + re.escape(html.escape(name))
        + r"</t[hd]>((?:<td class=\"num\">[^<]*</td>){4})",
        page.text,
    )
    assert match, name
    return re.findall(r'<td class="num">([^<]*)</td>', match.group(1))


def test_the_statistics_match_the_stored_rows(started, alice, bob, signed_in):
    model = started.settings.default_model
    started.gateway.behaviours[model] = Behaviour(cost="0.25")
    for n in range(3):
        ok(alice.call("generate_image", prompt=f"alice {n}"))
    ok(bob.call("generate_image", prompt="bob"))
    started.gateway.behaviours[model] = Behaviour(mode="http")
    started.gateway.behaviours[started.settings.fallback_model] = Behaviour(mode="http")
    assert bob.call("generate_image", prompt="fails").is_error
    [sums] = query(
        started,
        "SELECT (SELECT count(*) FROM job) AS calls, "
        "(SELECT count(*) FROM job WHERE state = 'failed') AS failed, "
        "(SELECT count(*) FROM result) AS results, (SELECT sum(cost) FROM result) AS spend",
    )
    assert (sums["calls"], sums["failed"], sums["results"], sums["spend"]) == (5, 1, 4, Decimal("1.00"))
    page = signed_in.get(ADMIN + "stats")
    assert page.status_code == 200
    assert_admin_headers(page)
    for period in ("Today", "This week", "This month", "All time"):
        assert stats_row(page, period) == ["5", "1", "4", "1"], period
    assert stats_row(page, datetime.now(UTC).date().isoformat()) == ["5", "1", "4", "1"]
    by_user = signed_in.get(ADMIN + "stats?by=user")
    assert stats_row(by_user, ALICE_ID) == ["3", "0", "3", "0.75"]
    assert stats_row(by_user, BOB_ID) == ["2", "1", "1", "0.25"]
    by_tool = signed_in.get(ADMIN + "stats?by=tool&every=month")
    assert stats_row(by_tool, "generate_image") == ["5", "1", "4", "1"]
    assert stats_row(by_tool, datetime.now(UTC).strftime("%Y-%m")) == ["5", "1", "4", "1"]
    by_model = signed_in.get(ADMIN + "stats?by=model&every=week")
    assert stats_row(by_model, model) == ["4", "0", "4", "1"]
    assert stats_row(by_model, "unknown") == ["1", "1", "0", "0"]
    assert len(re.findall(r'<tr class="total"><th scope="row">', by_model.text)) == 4 + SERIES_LENGTH["week"]


def test_stats_periods_follow_utc_iso_weeks_and_months():
    now = datetime(2026, 3, 4, 10, 30, tzinfo=UTC)  # a Wednesday
    begin = starts(now)
    assert begin["today"] == datetime(2026, 3, 4, tzinfo=UTC)
    assert begin["week"] == datetime(2026, 3, 2, tzinfo=UTC)
    assert begin["month"] == datetime(2026, 3, 1, tzinfo=UTC)
    assert series_start(now, "day") == datetime(2026, 2, 2, tzinfo=UTC)
    assert series_start(now, "month") == datetime(2025, 4, 1, tzinfo=UTC)
    days = buckets(now, "day")
    assert len(days) == SERIES_LENGTH["day"]
    assert days[0] == now.date()
    weeks = buckets(now, "week")
    assert len(weeks) == SERIES_LENGTH["week"]
    assert all(week.weekday() == 0 for week in weeks)
    months = buckets(now, "month")
    assert months[0] == now.date().replace(day=1)
    assert months[-1] == datetime(2025, 4, 1).date()
    assert len(set(months)) == SERIES_LENGTH["month"]


@pytest.mark.anyio
async def test_stats_count_each_row_in_its_utc_day_week_and_month(database_url):
    db = Database(database_url)
    await db.open()
    now = datetime(2026, 3, 2, 0, 30, tzinfo=UTC)  # a Monday, just after midnight
    rows = [
        # (when, user, state, cost)
        (now - timedelta(hours=1), "u1", "succeeded", "1.5"),  # Sunday 1 March: last week, this month
        (now - timedelta(minutes=50), "u1", "failed", None),  # Sunday 1 March
        (now - timedelta(days=2), "u2", "succeeded", "2"),  # Saturday 28 February: last week and month
        (now - timedelta(minutes=20), "u2", "succeeded", "0.5"),  # today
        (now - timedelta(days=400), "u3", "succeeded", "10"),  # before every series
    ]
    try:
        async with db.connection() as connection:
            for index, (when, user, state, cost) in enumerate(rows):
                job_id = f"job_{index:022d}"
                handle = f"img_{index:010x}" if state == "succeeded" else None
                await connection.execute(
                    "INSERT INTO job (id, user_id, tool, arguments, state, result_handle, created_at, "
                    "heartbeat_at) VALUES (%s, %s, 'generate_image', '{}', %s, %s, %s, %s)",
                    (job_id, user, state, handle, when, when),
                )
                if handle:
                    await connection.execute(
                        "INSERT INTO result (handle, kind, user_id, model, size_bytes, file_name, mime_type, "
                        "created_at, expires_at, cost, tool) "
                        "VALUES (%s, 'image', %s, 'm', 1, 'f', 'image/png', %s, %s, %s, 'generate_image')",
                        (handle, user, when, when + timedelta(days=7), Decimal(cost)),
                    )
        statistics = Statistics(db)
        totals = await statistics.totals(now, "user")
        assert (totals["today"].total.calls, totals["today"].total.spend) == (1, Decimal("0.5"))
        assert (totals["week"].total.calls, totals["week"].total.results) == (1, 1)
        assert totals["month"].total.calls == 3  # March 1 and 2
        assert totals["month"].total.failed == 1
        assert totals["month"].total.spend == Decimal("2.0")
        assert totals["all"].total.calls == 5
        assert totals["all"].total.spend == Decimal("14.0")
        assert totals["all"].lines["u3"].spend == Decimal("10")
        days = dict(await statistics.series(now, "day", None))
        assert days[now.date()].total.calls == 1
        assert days[(now - timedelta(days=1)).date()].total.calls == 2
        assert days[(now - timedelta(days=1)).date()].total.spend == Decimal("1.5")
        assert days[(now - timedelta(days=2)).date()].total.spend == Decimal("2")
        assert sum(breakdown.total.calls for breakdown in days.values()) == 4
        weeks = await statistics.series(now, "week", "user")
        assert weeks[0][0] == now.date()
        assert weeks[0][1].total.calls == 1
        assert weeks[1][1].total.calls == 3
        assert weeks[1][1].lines["u1"].failed == 1
        months = dict(await statistics.series(now, "month", None))
        assert months[now.date().replace(day=1)].total.calls == 3
        assert months[datetime(2026, 2, 1).date()].total.calls == 1
    finally:
        await db.close()


def test_stored_text_is_escaped_on_every_page(started, alice, signed_in):
    payload = "<script>alert(1)</script><img src=x onerror=alert(2)>\"'&"
    image = ok(alice.call("generate_image", prompt="lighthouse " + payload))
    execute(started, "UPDATE result SET user_id = %s, caller = %s, chat_id = %s", payload, payload, payload)
    execute(started, "UPDATE job SET user_id = %s, caller = %s, error = %s", payload, payload, payload)
    [job] = query(started, "SELECT id FROM job")
    escaped = html.escape(payload)
    for path in (
        "results/",
        f"results/?{urlencode({'user': payload})}",
        f"results/{image.handle}",
        f"results/{image.handle}/delete",
        "jobs/",
        f"jobs/?{urlencode({'user': payload})}",
        f"jobs/{job['id']}",
        "stats?by=user",
    ):
        page = signed_in.get(ADMIN + path)
        assert page.status_code == 200, path
        assert "<script>" not in page.text, path
        assert "<img src=x" not in page.text, path
        assert escaped in page.text or html.escape(payload[:60]) in page.text, path


def test_admin_headers_are_on_every_answer(started, alice, signed_in):
    image = ok(alice.call("generate_image", prompt="a lighthouse"))
    for path in (
        "",
        "sign-in",
        "results",
        "results/",
        f"results/{image.handle}",
        f"results/{image.handle}/file",
        f"results/{image.handle}/thumb",
        "jobs/",
        "stats",
        "nothing/here",
        f"results/img_{'0' * 10}",
    ):
        response = signed_in.get(ADMIN + path)
        assert response.status_code in (200, 303, 404), path
        assert_admin_headers(response)
    signed_out = Browser(started)
    for path in ("", "sign-in", "results/"):
        assert_admin_headers(signed_out.get(ADMIN + path))
    signed_out.close()


def test_an_admin_session_opens_nothing_but_the_admin_pages(stack):
    stack.start(**admin_settings(**REST_SETTINGS))
    browser = Browser(stack)
    assert location(browser.sign_in()) == ADMIN
    cookie = {"Cookie": f"{SESSION_COOKIE}={browser.cookies[SESSION_COOKIE]}"}
    rest = httpx2.post(stack.url + "/api/v1/tools/list_results", json={}, headers=cookie)
    assert rest.status_code == 401
    mcp = httpx2.post(
        stack.url + "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**cookie, "Accept": "application/json, text/event-stream"},
    )
    assert mcp.status_code == 401
    assert httpx2.get(stack.url + "/images/gallery/x.1.y/", headers=cookie).status_code == 403
    # a REST admin token opens no admin page
    bearer = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    assert location(httpx2.get(stack.url + ADMIN + "results/", headers=bearer)) == ADMIN + "sign-in"
    # nor does a gallery link
    service = RestClient(stack.url, SERVICE_TOKEN, jwt=forwarded_jwt(ALICE_ID))
    service.ok("generate_image", prompt="alice's")
    token = service.ok("gallery_link")["data"]["gallery"].rstrip("/").rsplit("/", 1)[1]
    for path in (f"{token}/", f"results/?token={token}", f"{token}/results/"):
        response = httpx2.get(stack.url + ADMIN + path)
        assert response.status_code in (303, 404), path
        assert "alice" not in response.text
    service.close()
    browser.close()
