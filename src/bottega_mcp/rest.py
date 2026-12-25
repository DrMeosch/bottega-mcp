"""The REST routes: one POST route per tool of the registry, its OpenAPI document, and Swagger UI.

`POST /api/v1/tools/<tool name>` takes the tool's arguments as a JSON object (the same as MCP; an empty
body is `{}`) and answers the tool's content blocks, the result it carries (its handle, link and cost)
and its job, or `{"error": <the text MCP answers>}` with the HTTP status of the error's kind. Every
route needs a client token of bottega-mcp (`access.py`). `GET /openapi.json` describes every tool route
(operationId = tool name), and `GET /docs` shows it with Swagger UI served from this package.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent
from pydantic import ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import __version__
from .access import JWT_HEADER, InvalidJwt, TokenTable, bearer, forwarded_user
from .errors import STATUS, kind_of
from .openwebui import User
from .service import Caller
from .tools import Answer, Registry, Tool

logger = logging.getLogger(__name__)

TOOLS_PREFIX = "/api/v1/tools"
CHAT_ID_HEADER = "X-OpenWebUI-Chat-Id"
# A tool call's arguments are text and references, never image bytes.
MAX_BODY_BYTES = 1024 * 1024

REST_OFF = (
    "REST is off on this server: no client tokens are configured (BOTTEGA_MCP_TOKENS, "
    "BOTTEGA_MCP_USER_TOKENS, BOTTEGA_MCP_ADMIN_TOKENS)."
)
NO_TOKEN = "A client token of bottega-mcp is required: Authorization: Bearer <token>."  # noqa: S105
NO_SECRET = (
    f"{JWT_HEADER} cannot be checked: this server has no BOTTEGA_MCP_OPENWEBUI_JWT_SECRET (the secret Open "
    "WebUI signs it with, FORWARD_USER_INFO_HEADER_JWT_SECRET)."
)

DOCS_DIR = Path(__file__).with_name("static") / "docs"
DOCS_FILES = {
    "swagger-ui-bundle.js": "text/javascript; charset=utf-8",
    "swagger-ui.css": "text/css; charset=utf-8",
    "docs.js": "text/javascript; charset=utf-8",
}
# Swagger UI sets style attributes, so styles may be inline; scripts come from this server only.
DOCS_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
DOCS_HEADERS = {
    "Content-Security-Policy": DOCS_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
DOCS_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>bottega-mcp API</title>
<link rel="stylesheet" href="docs/swagger-ui.css">
</head>
<body>
<div id="swagger-ui"></div>
<script src="docs/swagger-ui-bundle.js"></script>
<script src="docs/docs.js"></script>
</body>
</html>
"""

STATUS_TEXT = {
    400: "The arguments are invalid, or the request cannot be done as asked",
    401: "No valid client token, or an invalid X-OpenWebUI-User-Jwt",
    403: "The call acts for no user, or names another user's items without an admin token",
    404: "No such tool, job, or image (handle)",
    409: "The call conflicts with the server's state: a pin would take pins over their limit",
    413: "An input is too large",
    422: "The model refused the request for its content policy; retry_with_fallback sends it to another one",
    429: "The user has too many jobs running, or the gateway refused the call for its rate limit",
    500: "An unexpected error",
    502: "The gateway, or Open WebUI, failed",
    503: "The database is not available right now",
    504: "The gateway timed out",
    507: "The server could not store the result",
}


class RestApi:
    def __init__(self, registry: Registry, tokens: TokenTable, *, jwt_secret: str | None) -> None:
        self._registry = registry
        self._tokens = tokens
        self._jwt_secret = jwt_secret
        self._openapi: bytes | None = None

    def routes(self) -> list[Route]:
        return [
            Route(TOOLS_PREFIX + "/{name}", self.call, methods=["POST"]),
            Route("/openapi.json", self.openapi_json, methods=["GET"]),
            Route("/docs", self.docs, methods=["GET"]),
            Route("/docs/{file}", self.docs_file, methods=["GET"]),
        ]

    # --- tool calls ----------------------------------------------------------------------------------------

    async def call(self, request: Request) -> Response:
        name = request.path_params["name"]
        caller = self._caller(request)
        if isinstance(caller, Response):
            logger.warning("rest refused tool=%r status=%d", name[:64], caller.status_code)
            return caller
        tool = self._registry.get(name)
        if tool is None:
            return _error(404, f"Unknown tool: {name[:64]}")
        arguments = await _arguments(request)
        if isinstance(arguments, Response):
            return arguments
        try:
            validated = tool.validate(arguments)
        except ValidationError as exc:
            return _error(400, f"Error executing tool {tool.name}: {exc}")
        try:
            answer = await self._registry.call(tool, caller, validated, "rest")
        except ToolError as exc:
            status = STATUS[kind_of(exc)]
            logger.info("rest tool=%s client=%s status=%d", tool.name, caller.client, status)
            return _error(status, f"Error executing tool {tool.name}: {exc}")
        except Exception:
            logger.exception("rest tool=%s failed with an unexpected error", tool.name)
            return _error(500, f"Error executing tool {tool.name}")
        logger.info("rest tool=%s client=%s status=200", tool.name, caller.client)
        return JSONResponse(_answer_json(answer))

    def _caller(self, request: Request) -> Caller | Response:
        """The caller of a REST request, or the response that refuses it."""
        if not self._tokens:
            return _error(401, REST_OFF)
        presented = bearer(request.headers)
        client = None if presented is None else self._tokens.find(presented)
        if client is None:
            return _error(401, NO_TOKEN)
        if client.role == "user" and client.user is not None:
            # A personal token is its user, whatever header it sends.
            user: User | None = User(client.user, "user")
        else:
            user = None
            jwt = request.headers.get(JWT_HEADER, "").strip()
            if jwt:
                if not self._jwt_secret:
                    return _error(401, NO_SECRET)
                try:
                    forwarded = forwarded_user(jwt, self._jwt_secret)
                except InvalidJwt as exc:
                    return _error(401, str(exc))
                user = User(forwarded.id, forwarded.role)
        chat_id: str | None = request.headers.get(CHAT_ID_HEADER, "").strip()
        if not chat_id or len(chat_id) > 200 or not chat_id.isprintable():
            chat_id = None
        return Caller(user=user, chat_id=chat_id, client=client.label, admin=client.role == "admin")

    # --- documentation -------------------------------------------------------------------------------------

    async def openapi_json(self, _: Request) -> Response:
        if self._openapi is None:
            self._openapi = json.dumps(openapi_document(self._registry), ensure_ascii=False).encode()
        return Response(self._openapi, media_type="application/json")

    async def docs(self, _: Request) -> Response:
        return HTMLResponse(DOCS_PAGE, headers=DOCS_HEADERS)

    async def docs_file(self, request: Request) -> Response:
        name = request.path_params["file"]
        media_type = DOCS_FILES.get(name)
        if media_type is None:
            return _error(404, "not found")
        return FileResponse(
            DOCS_DIR / name,
            media_type=media_type,
            headers={**DOCS_HEADERS, "Cache-Control": "public, max-age=3600"},
        )


async def _arguments(request: Request) -> dict[str, Any] | Response:
    """The JSON object of the request body (an empty body is `{}`), or the response that refuses it."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _error(413, f"The request body is larger than {MAX_BODY_BYTES // 1024} KiB.")
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _error(413, f"The request body is larger than {MAX_BODY_BYTES // 1024} KiB.")
    except ClientDisconnect:
        return _error(400, "The request body was not received.")
    if not body.strip():
        return {}
    try:
        arguments = json.loads(body)
    except ValueError:
        return _error(400, "The request body is not JSON: send the tool's arguments as a JSON object.")
    if not isinstance(arguments, dict):
        return _error(400, "The request body must be a JSON object of the tool's arguments.")
    return arguments


def _answer_json(answer: Answer) -> dict[str, Any]:
    return {
        "content": [_block(block) for block in answer.content],
        "result": answer.result,
        "job": answer.job,
        "data": answer.data,
    }


def _block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, TextContent):
        return {"type": "text", "text": block.text}
    if isinstance(block, ImageContent):
        # A data URI: Open WebUI shows such an image in the chat instead of passing it to the model.
        return {
            "type": "image",
            "mime_type": block.mime_type,
            "data": f"data:{block.mime_type};base64,{block.data}",
        }
    return block.model_dump(mode="json", by_alias=True, exclude_none=True)


def _error(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": message}, status_code=status, headers=headers)


# --- OpenAPI ---------------------------------------------------------------------------------------------


def openapi_document(registry: Registry) -> dict[str, Any]:
    """The OpenAPI 3.1 description of the tool routes, generated from the registry."""
    schemas: dict[str, Any] = {**_COMPONENT_SCHEMAS}
    paths: dict[str, Any] = {}
    for tool in registry:
        paths[f"{TOOLS_PREFIX}/{tool.name}"] = {"post": _operation(tool, schemas)}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "bottega-mcp",
            "version": __version__,
            "description": (
                "Image and video generation and editing. Every tool of the MCP endpoint (/mcp) is also a "
                "POST route here, with the same arguments and answers. Authenticate with a client token "
                "of bottega-mcp (Authorization: Bearer). A service token acts for the Open WebUI user in "
                f"the signed {JWT_HEADER} header; a personal token for its own user."
            ),
            "license": {"name": "MIT", "identifier": "MIT"},
        },
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "bearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "A client token of bottega-mcp (BOTTEGA_MCP_TOKENS, "
                    "BOTTEGA_MCP_USER_TOKENS, BOTTEGA_MCP_ADMIN_TOKENS)",
                }
            },
        },
        "security": [{"bearer": []}],
    }


def _operation(tool: Tool, schemas: dict[str, Any]) -> dict[str, Any]:
    schema = _hoisted(tool.name, tool.input_schema, schemas)
    responses: dict[str, Any] = {
        "200": {
            "description": "The tool's answer",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ToolResponse"}}},
        }
    }
    for status, text in STATUS_TEXT.items():
        responses[str(status)] = {
            "description": text,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
        }
    return {
        "operationId": tool.name,
        "summary": tool.title,
        "description": tool.description,
        "tags": ["tools"],
        "requestBody": {
            "required": bool(schema.get("required")),
            "content": {"application/json": {"schema": schema}},
        },
        "responses": responses,
    }


def _hoisted(tool: str, schema: dict[str, Any], schemas: dict[str, Any]) -> dict[str, Any]:
    """`schema` with its `$defs` moved to the components (as `<tool>.<name>`) and its references to them
    rewritten, so that OpenAPI tools resolve them."""
    schema = copy.deepcopy(schema)
    definitions = schema.pop("$defs", {})
    if not definitions:
        return schema
    prefix = "#/$defs/"

    def rewrite(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(prefix):
                node = {**node, "$ref": f"#/components/schemas/{tool}.{ref.removeprefix(prefix)}"}
            return {key: rewrite(value) for key, value in node.items()}
        if isinstance(node, list):
            return [rewrite(item) for item in node]
        return node

    for name, definition in definitions.items():
        schemas[f"{tool}.{name}"] = rewrite(definition)
    return rewrite(schema)


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


_COMPONENT_SCHEMAS: dict[str, Any] = {
    "TextBlock": {
        "type": "object",
        "required": ["type", "text"],
        "properties": {"type": {"const": "text"}, "text": {"type": "string"}},
    },
    "ImageBlock": {
        "type": "object",
        "required": ["type", "mime_type", "data"],
        "properties": {
            "type": {"const": "image"},
            "mime_type": {"type": "string"},
            "data": {"type": "string", "description": "The image (or its preview) as a data: URI"},
        },
    },
    "Result": {
        "type": "object",
        "description": "The image or video the answer carries. Its file is reached by `link` (a signed "
        "link, when the server has a public URL), never inline beyond the preview in `content`.",
        "required": ["handle", "kind", "model", "cost", "job_id"],
        "properties": {
            "handle": {"type": "string"},
            "kind": {"enum": ["image", "video"]},
            "model": {"type": "string"},
            "mime_type": {"type": "string"},
            "width": _nullable({"type": "integer"}),
            "height": _nullable({"type": "integer"}),
            "size_bytes": {"type": "integer"},
            "cost": _nullable(
                {
                    "type": "number",
                    "description": "What the gateway reported the call cost (null: it did not say)",
                }
            ),
            "link": _nullable({"type": "string", "format": "uri"}),
            "created_at": {"type": "string", "format": "date-time"},
            "expires_at": {"type": "string", "format": "date-time"},
            "job_id": {"type": "string"},
        },
    },
    "Job": {
        "type": "object",
        "required": ["job_id", "tool", "state"],
        "properties": {
            "job_id": {"type": "string"},
            "tool": {"type": "string"},
            "state": {"enum": ["running", "succeeded", "failed", "cancelled"]},
        },
    },
    "ToolResponse": {
        "type": "object",
        "required": ["content", "result", "job", "data"],
        "properties": {
            "content": {
                "type": "array",
                "description": "What the MCP tool answers",
                "items": {
                    "oneOf": [
                        {"$ref": "#/components/schemas/TextBlock"},
                        {"$ref": "#/components/schemas/ImageBlock"},
                    ]
                },
            },
            "result": _nullable({"$ref": "#/components/schemas/Result"}),
            "job": _nullable({"$ref": "#/components/schemas/Job"}),
            "data": _nullable({"type": "object", "description": "The page of a list, or what a delete did"}),
        },
    },
    "Error": {
        "type": "object",
        "required": ["error"],
        "properties": {"error": {"type": "string"}},
    },
}
