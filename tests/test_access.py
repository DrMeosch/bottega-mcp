"""Client token lists, the forwarded Open WebUI JWT, and what counts as a local scrape of /metrics."""

from __future__ import annotations

import pytest

from bottega_mcp.access import (
    InvalidJwt,
    TokenConfigError,
    TokenTable,
    bearer,
    forwarded_user,
    is_local_scrape,
    parse_tokens,
)
from bottega_mcp.config import ConfigError, Settings
from tests.rest_support import JWT_SECRET, forwarded_jwt
from tests.test_config import MINIMAL

SERVICE = "dummy-service-token-0001"
PERSONAL = "dummy-personal-token-01"
ADMIN = "dummy-admin-token-000001"


def tokens(**variables: str) -> dict[str, str]:
    return {f"BOTTEGA_MCP_{name}": value for name, value in variables.items()}


def test_the_three_lists_are_parsed_with_their_roles():
    parsed = parse_tokens(
        tokens(
            TOKENS=f" openwebui:{SERVICE} , backup:{SERVICE}-b",
            USER_TOKENS=f"alice-laptop:{PERSONAL}:user-alice",
            ADMIN_TOKENS=f"ops:{ADMIN},",
        ),
        "BOTTEGA_MCP_",
    )
    assert [(t.label, t.user) for t in parsed] == [
        ("service:openwebui", None),
        ("service:backup", None),
        ("user:alice-laptop", "user-alice"),
        ("admin:ops", None),
    ]
    assert all(SERVICE not in repr(token) for token in parsed)


def test_all_lists_empty_means_no_tokens():
    assert parse_tokens({}, "BOTTEGA_MCP_") == ()
    assert parse_tokens(tokens(TOKENS=" , "), "BOTTEGA_MCP_") == ()
    assert not TokenTable(())


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ({"TOKENS": f"openwebui:{SERVICE}", "ADMIN_TOKENS": f"ops:{SERVICE}"}, "BOTTEGA_MCP_ADMIN_TOKENS"),
        (
            {"TOKENS": f"openwebui:{SERVICE}", "USER_TOKENS": f"me:{SERVICE}:user-a"},
            "BOTTEGA_MCP_USER_TOKENS",
        ),
        ({"TOKENS": f"a:{SERVICE},b:{SERVICE}"}, "given twice"),
        ({"TOKENS": f"a:{SERVICE},a:{SERVICE}-2"}, "used twice"),
        ({"TOKENS": SERVICE}, "name:token"),
        ({"USER_TOKENS": f"me:{PERSONAL}"}, "name:token:user"),
        ({"ADMIN_TOKENS": f"ops:{ADMIN}:user-a"}, "name:token"),
        ({"TOKENS": f"bad name:{SERVICE}"}, "invalid name"),
        ({"TOKENS": "openwebui:short"}, "at least 16"),
        ({"TOKENS": f"{SERVICE}:openwebui"}, "at least 16"),
        ({"USER_TOKENS": f"{PERSONAL}:alice-laptop:user-a"}, "at least 16"),
        ({"TOKENS": "openwebui:with space in it 0001"}, "at least 16"),
        ({"USER_TOKENS": f"me:{PERSONAL}:not a user"}, "not an Open WebUI user id"),
    ],
)
def test_invalid_lists_refuse_the_start_naming_the_variables_never_the_token(variables, message):
    env = {**MINIMAL, **tokens(**variables)}
    with pytest.raises(ConfigError) as refused:
        Settings.from_env(env)
    text = str(refused.value)
    assert message in text
    assert "BOTTEGA_MCP_" in text
    for token in (SERVICE, PERSONAL, ADMIN, "short", "with space"):
        assert token not in text
    with pytest.raises(TokenConfigError):
        parse_tokens(env, "BOTTEGA_MCP_")


def test_one_token_in_two_roles_names_both_variables():
    env = {**MINIMAL, **tokens(TOKENS=f"openwebui:{SERVICE}", ADMIN_TOKENS=f"ops:{SERVICE}")}
    with pytest.raises(ConfigError, match=r"BOTTEGA_MCP_TOKENS .*BOTTEGA_MCP_ADMIN_TOKENS "):
        Settings.from_env(env)


def test_the_table_finds_the_presented_token():
    table = TokenTable(
        parse_tokens(tokens(TOKENS=f"openwebui:{SERVICE}", ADMIN_TOKENS=f"ops:{ADMIN}"), "BOTTEGA_MCP_")
    )
    assert table
    assert table.find(SERVICE).label == "service:openwebui"
    assert table.find(ADMIN).label == "admin:ops"
    for wrong in ("", SERVICE[:-1], SERVICE + "x", SERVICE.upper()):
        assert table.find(wrong) is None


@pytest.mark.parametrize(
    ("authorization", "token"),
    [("Bearer abc", "abc"), ("bearer  abc ", "abc"), ("Basic abc", None), ("Bearer", None), ("", None)],
)
def test_bearer(authorization, token):
    assert bearer({"authorization": authorization}) == token


def test_a_forwarded_jwt_names_its_user_and_role():
    user = forwarded_user(forwarded_jwt("user-alice", role="admin"), JWT_SECRET)
    assert (user.id, user.role) == ("user-alice", "admin")
    assert forwarded_user(forwarded_jwt("user-bob", sub=None, id="user-bob"), JWT_SECRET).id == "user-bob"
    assert forwarded_user(forwarded_jwt("user-bob", role=None), JWT_SECRET).role == "user"


@pytest.mark.parametrize(
    "jwt",
    [
        forwarded_jwt("user-alice", expires_in=-1),
        forwarded_jwt("user-alice", expires_in=None),
        forwarded_jwt("user-alice", exp="tomorrow"),
        forwarded_jwt("user-alice", exp=True),
        forwarded_jwt("user-alice", secret="another-secret-of-another-server"),
        forwarded_jwt("user-alice", algorithm="none"),
        forwarded_jwt("user-alice", algorithm="HS512"),
        forwarded_jwt("not a user id"),
        forwarded_jwt("user-alice", role="pending"),
        "",
        "a.b",
        "a.b.c",
        "....",
    ],
)
def test_invalid_forwarded_jwts(jwt):
    with pytest.raises(InvalidJwt):
        forwarded_user(jwt, JWT_SECRET)


def test_a_jwt_expires_at_its_exp():
    jwt = forwarded_jwt("user-alice", expires_in=60)
    assert forwarded_user(jwt, JWT_SECRET).id == "user-alice"
    with pytest.raises(InvalidJwt):
        forwarded_user(jwt, JWT_SECRET, now=lambda: 10**12)


@pytest.mark.parametrize(
    ("address", "headers", "local"),
    [
        ("127.0.0.1", [], True),
        ("10.1.2.3", [], True),
        ("172.20.0.5", [], True),
        ("192.168.1.10", [], True),
        ("::1", [], True),
        ("::ffff:10.0.0.7", [], True),
        ("fd00::5", [], True),
        ("203.0.113.9", [], False),
        ("2001:db8::1", [], False),
        ("127.0.0.1", [(b"x-forwarded-for", b"203.0.113.9")], False),
        ("127.0.0.1", [(b"X-Forwarded-Proto", b"https")], False),
        ("127.0.0.1", [(b"forwarded", b"for=203.0.113.9")], False),
        ("127.0.0.1", [(b"x-real-ip", b"203.0.113.9")], False),
        ("not an address", [], False),
    ],
)
def test_local_scrapes(address, headers, local):
    assert is_local_scrape((address, 1234), headers) is local
    assert is_local_scrape(None, headers) is False
