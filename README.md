# media-mcp

MCP server that generates and edits images through an OpenAI-compatible gateway, for Open WebUI.

Open WebUI's chat model calls two tools, `generate_image` and `edit_image`. The server sends each request
to an image model behind your gateway (for example LiteLLM), returns the image into the chat, and gives it
a short handle so that later turns can keep editing it. It can read images the user attached in Open WebUI,
route masked edits to a mask-capable model, and fall back to a second model when the first one fails.

- Transport: MCP Streamable HTTP at `/mcp` (stateless; JSON responses).
- Auth: Open WebUI tool server auth type **session**. The user's own Open WebUI token is checked on every
  request with Open WebUI's `GET /api/v1/users/{id}/info`. Session tokens and the sub-agent and
  automation tokens Open WebUI uses for queued turns, sub-agent runs and automations are accepted;
  Open WebUI API keys (`sk-...`) are not.
- State: results live in memory for a limited time. Nothing is written to disk.

## Tools

### `generate_image(prompt, aspect?, quality?, reference_images?)`

Creates a new image from a description.

| Argument | Meaning |
|---|---|
| `prompt` | What the image shows. |
| `aspect` | `1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `4:5`, `5:4` or `21:9`. Sent to the gateway as a `WIDTHxHEIGHT` size (gateways such as LiteLLM map it to the nearest ratio the model supports). Without it, the model's default is used. |
| `quality` | `standard` (default) or `high`. `high` uses the high-quality model. |
| `reference_images` | Optional images to take a style, character or object from. With references, the request goes to the edits endpoint with the references as input images. |

### `edit_image(prompt, image, reference_images?, mask?)`

Changes an image that is already in the chat.

| Argument | Meaning |
|---|---|
| `prompt` | The change to make. |
| `image` | The image to change (see "Image references"). |
| `reference_images` | Optional other images to combine with it. The image to change is always sent first. |
| `mask` | Optional mask image. Transparent pixels mark the region to change; a mask without transparency is read as black and white, where white marks the region. It is converted to the OpenAI form (an RGBA PNG of the image's size) and the edit goes to the mask model. |

### Image references

`image`, `reference_images` and `mask` accept:

- `last`: the most recent image this server returned in the current chat (or, when Open WebUI does not
  forward the chat id, for the current user);
- a handle such as `img_3f9a2c1b0d`, as named in an earlier result;
- an Open WebUI file URL, `/api/v1/files/<id>/content` (optionally with scheme and host), which is how Open WebUI shows attached images to
  the chat model. The host part of an absolute URL is ignored: files are always read from
  `MEDIA_MCP_OPENWEBUI_URL`, with the user's token.

### Results

Each result is one MCP image plus one line of text, for example:

```
Created image img_3f9a2c1b0d with model-a.
Edited image img_8d01e47a2c with model-b (fallback after model-a failed: HTTP 402).
```

When an image is larger than `MEDIA_MCP_PREVIEW_MAX_SIDE` pixels or `MEDIA_MCP_PREVIEW_MAX_KB`, the chat
gets a smaller preview (JPEG, or PNG when the image has transparency) and the line says so. Open WebUI
sends every earlier tool image to the chat model again on each turn, so a preview keeps that cost down.
The full image stays in the store under its handle, and edits always use the full image. When
`MEDIA_MCP_PUBLIC_URL` is set, the line also carries a signed, expiring download link to the full image.

## Routing

All model names come from configuration:

| Request | Model | Fallback |
|---|---|---|
| no mask | `MEDIA_MCP_DEFAULT_MODEL` | `MEDIA_MCP_FALLBACK_MODEL` |
| `quality: high` | `MEDIA_MCP_QUALITY_MODEL` (or the default model when unset) | `MEDIA_MCP_FALLBACK_MODEL` |
| with a mask | `MEDIA_MCP_MASK_MODEL` (masked edits are refused when unset) | `MEDIA_MCP_MASK_FALLBACK_MODEL` |

A request falls back once, after an HTTP error (402 included), a network error or timeout, an empty
result, or a result that is not a readable image. The result text names the model that answered and why
the first one was not used. When both fail, the tool returns an error naming both reasons.

Requests go to the gateway's OpenAI-style `POST {MEDIA_MCP_GATEWAY_URL}/images/generations` (JSON) and
`POST {MEDIA_MCP_GATEWAY_URL}/images/edits` (multipart: `image` or `image[]`, and `mask`, as in the
OpenAI API). The Open WebUI user id goes in the `user` field, so the gateway can track spend per user.
Results are read from `b64_json` (or a `data:` URL); a result that is only a plain URL counts as unusable.

## Open WebUI setup

1. Run the container next to Open WebUI on the same internal network (see "Run").
2. In Open WebUI, add a tool server (**Admin Settings > External Tools**, or `TOOL_SERVER_CONNECTIONS`):
   - type: **MCP (Streamable HTTP)**
   - URL: `http://media-mcp:8000/mcp`
   - auth: **Session** (Open WebUI forwards the signed-in user's token)
3. Enable the tool server for the models that should use it, with native function calling.
4. Optional: set `ENABLE_FORWARD_USER_INFO_HEADERS=true` in Open WebUI so that it forwards the chat id
   (`X-OpenWebUI-Chat-Id`). Handles and `last` are then scoped per chat instead of per user.
5. Consider turning off Open WebUI's built-in image generation for those models, so the chat model sees
   one set of image tools.

## Run

```sh
docker run -d --name media-mcp --network <open-webui-network> \
  --env-file media-mcp.env \
  -e MEDIA_MCP_GATEWAY_API_KEY \
  ghcr.io/drmeosch/media-mcp:latest
```

[`examples/media-mcp.env`](examples/media-mcp.env) is an example configuration. The image runs as a
non-root user, listens on port 8000 and has a health check (`GET /healthz`). Run one process per store:
results are kept in that process's memory.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MEDIA_MCP_GATEWAY_URL` | required | OpenAI-compatible base URL, including the version path, e.g. `http://litellm:4000/v1`. |
| `MEDIA_MCP_GATEWAY_API_KEY` | none | Key for the gateway, sent as `Authorization: Bearer`. |
| `MEDIA_MCP_GATEWAY_TIMEOUT_SECONDS` | `180` | Timeout of one model call. |
| `MEDIA_MCP_DEFAULT_MODEL` | required | Model for requests without a mask. |
| `MEDIA_MCP_QUALITY_MODEL` | default model | Model for `quality: high`. |
| `MEDIA_MCP_MASK_MODEL` | none | Mask-capable model for masked edits. Without it, masked edits are refused. |
| `MEDIA_MCP_MASK_FALLBACK_MODEL` | none | Fallback for masked edits. |
| `MEDIA_MCP_FALLBACK_MODEL` | none | Fallback for requests without a mask. |
| `MEDIA_MCP_OPENWEBUI_URL` | required | Open WebUI's internal base URL, used to check tokens and read files. |
| `MEDIA_MCP_OPENWEBUI_TIMEOUT_SECONDS` | `30` | Timeout of calls to Open WebUI. |
| `MEDIA_MCP_STORE_TTL_SECONDS` | `21600` | How long results stay available (6 hours). |
| `MEDIA_MCP_STORE_MAX_MB` | `512` | Memory limit of the result store; the oldest results are dropped first. |
| `MEDIA_MCP_MAX_IMAGE_MB` | `20` | Largest input file or result image. |
| `MEDIA_MCP_MAX_INPUT_IMAGES` | `14` | Most input images in one call (image, references and mask image). |
| `MEDIA_MCP_PREVIEW_MAX_SIDE` | `1024` | Results with a longer side get a preview of at most this size. |
| `MEDIA_MCP_PREVIEW_MAX_KB` | `768` | Results larger than this get a preview of at most this size. |
| `MEDIA_MCP_PUBLIC_URL` | none | URL at which browsers reach this server. Enables download links to full images. |
| `MEDIA_MCP_PORT` | `8000` | Listen port. |
| `MEDIA_MCP_LOG_LEVEL` | `INFO` | Log level. |

## Security notes

- **The server receives the user's Open WebUI token.** With auth type session, Open WebUI sends the
  user's own token to the tool server on every request: a JWT of type `session` for a chat in
  the browser, `subagent` for queued turns and sub-agent runs, or `automation` for automations. The
  server reads the user id from the token and checks the token with a call to Open WebUI's
  `GET /api/v1/users/{id}/info` (guarded by Open WebUI's `get_verified_user`). Open WebUI verifies the
  signature, expiry, token type and revocation, and refuses accounts that are still pending; the server
  then requires the answer to name the same user. Requests without a valid token, with a token of a
  pending account, or with an Open WebUI API key (`sk-...`) are refused (HTTP 401). The token is used
  only to read that user's files from `MEDIA_MCP_OPENWEBUI_URL`. The server never sends the token
  anywhere else, never logs it and keeps no copy of it.
- **Keep the server on an internal network.** It should be reachable by Open WebUI only, not from the
  internet. If you set `MEDIA_MCP_PUBLIC_URL`, expose only `/images/` through your reverse proxy.
- **Download links are bearer links.** Anyone with a link can download that image until it expires
  (at most `MEDIA_MCP_STORE_TTL_SECONDS`). They are only made when `MEDIA_MCP_PUBLIC_URL` is set.
- **Scoping.** Handles and `last` only resolve for the user (and chat) that created them.
- **No long-term data.** Images are held in memory, bounded in size and time, and lost on restart.
  Logs record the tool, model, outcome and duration, never prompts, images or tokens.
- **Gateway errors** are passed to the chat shortened, except authentication errors, which are not
  echoed because some gateways quote part of the key.

Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes --no-deps -r requirements-dev.txt
ruff check . && ruff format --check .
python -m pytest
```

The tests are offline: they run the server against a stub gateway and a stub Open WebUI
([`tests/stubs.py`](tests/stubs.py)) and never call a real model. The stubs can also be started on their
own for a manual check: `python -m tests.stubs --openwebui-port 8081 --gateway-port 8082`.

Dependencies are pinned with hashes. After changing `pyproject.toml`, regenerate both files:

```sh
uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.14 -o requirements.txt
uv pip compile pyproject.toml --group dev --generate-hashes --universal --python-version 3.14 \
  -c requirements.txt -o requirements-dev.txt
```

The container image is built and published to `ghcr.io/drmeosch/media-mcp` (`latest` and the short
commit sha, for linux/amd64 and linux/arm64) on every push to `main`.

## License

MIT
