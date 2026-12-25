"""What the REST tests share: client tokens, Open WebUI's forwarded JWT, and a small REST client."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import httpx2

from bottega_mcp.access import ClientToken
from tests.stubs import ALICE_ID

# Dummy values, never real tokens.
SERVICE_TOKEN = "service-token-for-open-webui-0001"
ADMIN_TOKEN = "admin-token-for-the-operator-0001"
ALICE_PERSONAL_TOKEN = "personal-token-of-alice-00000001"
JWT_SECRET = "forward-user-jwt-secret-for-tests"
PUBLIC_URL = "https://media.example.org"

CLIENT_TOKENS = (
    ClientToken("service", "openwebui", SERVICE_TOKEN),
    ClientToken("user", "alice-laptop", ALICE_PERSONAL_TOKEN, ALICE_ID),
    ClientToken("admin", "ops", ADMIN_TOKEN),
)
REST_SETTINGS: dict[str, Any] = {
    "client_tokens": CLIENT_TOKENS,
    "openwebui_jwt_secret": JWT_SECRET,
    "public_url": PUBLIC_URL,
}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def forwarded_jwt(
    user_id: str,
    *,
    secret: str = JWT_SECRET,
    expires_in: int | None = 300,
    algorithm: str = "HS256",
    **claims: Any,
) -> str:
    """A JWT like the one Open WebUI forwards in X-OpenWebUI-User-Jwt (`_mint_forward_user_jwt`)."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": user_id,
        "email": f"{user_id}@example.com",
        "name": user_id,
        "role": "user",
        "iss": "open-webui",
        "iat": now,
    }
    if expires_in is not None:
        payload["exp"] = now + expires_in
    payload.update(claims)
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"alg": algorithm, "typ": "JWT"}, payload)
    )
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(signature) if algorithm == 'HS256' else ''}"


class RestClient:
    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        jwt: str | None = None,
        chat_id: str | None = None,
        timeout: float = 30,
    ) -> None:
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if jwt is not None:
            headers["X-OpenWebUI-User-Jwt"] = jwt
        if chat_id is not None:
            headers["X-OpenWebUI-Chat-Id"] = chat_id
        self.http = httpx2.Client(base_url=base_url, headers=headers, timeout=timeout)

    def call(self, tool: str, **arguments: Any) -> httpx2.Response:
        return self.http.post(f"/api/v1/tools/{tool}", json=arguments)

    def ok(self, tool: str, **arguments: Any) -> dict[str, Any]:
        response = self.call(tool, **arguments)
        assert response.status_code == 200, response.text
        return response.json()

    def close(self) -> None:
        self.http.close()


def text_of(body: dict[str, Any]) -> str:
    return "\n".join(block["text"] for block in body["content"] if block["type"] == "text")
