# media-mcp

MCP server that generates and edits images, and generates videos, through an OpenAI-compatible gateway,
for Open WebUI.

Open WebUI's chat model calls the tools `generate_image` and `edit_image`, and `generate_video` when a video
model is configured. The server sends each request to a model behind your gateway (for example LiteLLM),
returns the image into the chat (or a link to the video), and gives the result a short handle so that later
turns can keep working with it. It can read images the user attached in Open WebUI, route masked edits to a
mask-capable model, and fall back to a second model when the first one fails.

- Transport: MCP Streamable HTTP at `/mcp` (stateless; SSE responses with keep-alive). A call is answered
  as an SSE stream that sends a keep-alive comment every 15 seconds until the result is ready (with
  protocol version 2026-07-28, a call that ends within 15 seconds is answered with plain JSON).
- Auth: Open WebUI tool server auth type **session**. The user's own Open WebUI token is checked on every
  request with Open WebUI's `GET /api/v1/users/{id}/info`. Session tokens and the sub-agent and
  automation tokens Open WebUI uses for queued turns, sub-agent runs and automations are accepted;
  Open WebUI API keys (`sk-...`) are not.
- State: results (images and videos) are kept as files in a directory (`MEDIA_MCP_STORE_DIR`) for a limited
  time, each with a metadata file; memory holds only their index. Results, their handles and their download
  links survive a restart of the server until they expire, as long as the directory does (put it on a volume).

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

### `generate_video(prompt, image?, aspect?, seconds?)`

Creates a short video clip from a description, optionally starting from an image. Offered only when
`MEDIA_MCP_VIDEO_MODEL` and `MEDIA_MCP_PUBLIC_URL` are both set.

| Argument | Meaning |
|---|---|
| `prompt` | What happens in the clip: subject, action, camera movement, style, sound. |
| `image` | Optional starting frame (see "Image references"). It is sent as PNG or JPEG. |
| `aspect` | `16:9` or `9:16`, sent as the size `1280x720` or `720x1280`. Without it, the model's default is used. |
| `seconds` | Length of the clip, from 1 to `MEDIA_MCP_VIDEO_MAX_SECONDS`. Models accept only some lengths (Veo: 4, 6 or 8); without it, the model's default is used. |

A video takes minutes. The call returns when the video is ready, the job failed, or
`MEDIA_MCP_VIDEO_TIMEOUT_SECONDS` passed.

### Image references

`image`, `reference_images` and `mask` accept:

- `last`: the most recent image this server returned in the current chat (or, when Open WebUI does not
  forward the chat id, for the current user);
- a handle such as `img_3f9a2c1b0d`, as named in an earlier result;
- an Open WebUI file URL, `/api/v1/files/<id>/content` (optionally with scheme and host), which is how Open WebUI shows attached images to
  the chat model. The host part of an absolute URL is ignored: files are always read from
  `MEDIA_MCP_OPENWEBUI_URL`, with the user's token.

A video handle (`vid_...`) is not an image reference: the tools refuse it, and `last` always means the
last image, even after a video.

### Results

Each result is one MCP image plus one line of text, for example:

```
Created image img_3f9a2c1b0d with model-a.
Edited image img_8d01e47a2c with model-b (fallback after model-a failed: HTTP 402).
```

When an image is larger than `MEDIA_MCP_PREVIEW_MAX_SIDE` pixels or `MEDIA_MCP_PREVIEW_MAX_KB`, the chat
gets a smaller preview (JPEG, or PNG when the image has transparency) and the line says so. Open WebUI
sends every earlier tool image to the chat model again on each turn, so a preview keeps that cost down.
The full image stays in the store under its handle, and edits always use the full image. When the chat
gets a preview and `MEDIA_MCP_PUBLIC_URL` is set, the line also carries a signed, expiring download link to
the full image.

A video result is one line of text, without an image: Open WebUI cannot show a video from a tool result.
The line carries a signed, expiring link to the video, which the chat model gives to the user; the
link plays the video in the browser. Without a public URL the tool is not offered, and the server
logs a warning at startup.

```
Created video vid_5c2e9a71f0 with model-v. Video link for the user: https://media.example.org/images/vid_5c2e9a71f0?exp=...&sig=...
```

## Skills

[`skills/`](skills/) holds agent skills that teach a chat model how to use the tools: when to call which
tool, which arguments to pick and how to read the results. Each skill is a folder with a `SKILL.md`
(YAML front matter with `name` and a `description` that says when to load it, then the instructions).

| Skill | Tools |
|---|---|
| [`media-images`](skills/media-images/SKILL.md) | `generate_image` and `edit_image`: handles, `last`, references and masks |
| [`media-video`](skills/media-video/SKILL.md) | `generate_video` |

Open WebUI distributions that register this server may bundle them; a client without skill support can
paste them into the model's system prompt. They are versioned with the server and checked by
`tests/test_skills.py`.

## Routing

All model names come from configuration:

| Request | Model | Fallback |
|---|---|---|
| no mask | `MEDIA_MCP_DEFAULT_MODEL` | `MEDIA_MCP_FALLBACK_MODEL` |
| `quality: high` | `MEDIA_MCP_QUALITY_MODEL` (or the default model when unset) | `MEDIA_MCP_FALLBACK_MODEL` |
| with a mask | `MEDIA_MCP_MASK_MODEL` (masked edits are refused when unset) | `MEDIA_MCP_MASK_FALLBACK_MODEL` |
| video | `MEDIA_MCP_VIDEO_MODEL` (the video tool is not offered when unset, or without `MEDIA_MCP_PUBLIC_URL`) | `MEDIA_MCP_VIDEO_FALLBACK_MODEL` |

A request falls back once, after an HTTP error (402 included), a network error or timeout, an empty
result, or a result that is not a readable image (for videos: a failed job, no video after
`MEDIA_MCP_VIDEO_TIMEOUT_SECONDS`, or a result that is not an MP4, QuickTime or WebM file). The result text
names the model that answered and why the first one was not used. When both fail, the tool returns an
error naming both reasons.

Requests go to the gateway's OpenAI-style `POST {MEDIA_MCP_GATEWAY_URL}/images/generations` (JSON) and
`POST {MEDIA_MCP_GATEWAY_URL}/images/edits` (multipart: `image` or `image[]`, and `mask`, as in the
OpenAI API). The Open WebUI user id goes in the `user` field, so the gateway can track spend per user.
Results are read from `b64_json` (or a `data:` URL); a result that is only a plain URL counts as unusable.

Videos use the gateway's OpenAI-style videos API, as LiteLLM serves it: `POST {MEDIA_MCP_GATEWAY_URL}/videos`
starts a job (JSON with `model`, `prompt`, `user`, and `size` and `seconds` when given; multipart with the
starting frame as `input_reference` when there is one), `GET /videos/{id}` is checked every
`MEDIA_MCP_VIDEO_POLL_SECONDS` until the job is `completed` or `failed`, and `GET /videos/{id}/content`
downloads the video. A status check or download that fails with a network error, a timeout, HTTP 408, 429
or 5xx is tried again (three tries in a row) before the job counts as failed; the job itself is never
started twice for one model.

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
6. Long calls: a video call runs for minutes (up to `MEDIA_MCP_VIDEO_TIMEOUT_SECONDS`, twice that when the
   fallback runs), and an image call up to `MEDIA_MCP_GATEWAY_TIMEOUT_SECONDS` (also twice with the
   fallback). Open WebUI's MCP client gives up only after 300 seconds without any data, and the keep-alive
   comments of the answer stream reset that wait, so Open WebUI keeps the call open as long as the call
   runs. `AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER` (or `AIOHTTP_CLIENT_TIMEOUT` when that is unset) does not
   lengthen that wait: when set, it limits the whole tool call, so leave both unset or set it longer than
   the longest call. A proxy between Open WebUI and this server must pass streamed responses through
   without buffering them and must not cut a response that stays open this long. For video generation,
   `MEDIA_MCP_PUBLIC_URL` must be set too, or the video tool is not offered.
7. For download links (`MEDIA_MCP_PUBLIC_URL`): give this server's `/images/` an address on a reverse proxy
   that the user's browser reaches, for example the proxy in front of Open WebUI, and set
   `MEDIA_MCP_PUBLIC_URL` to it. With a host name (`https://media.example.org`) the proxy forwards
   `/images/...` as it is; with a path (`https://chat.example.org/media`) it forwards
   `/media/images/...` as `/images/...`. The address does not need to be reachable from the internet.

## Run

```sh
docker run -d --name media-mcp --network <open-webui-network> \
  --env-file media-mcp.env \
  -e MEDIA_MCP_GATEWAY_API_KEY \
  -v media-mcp-store:/var/cache/media-mcp \
  ghcr.io/drmeosch/media-mcp:latest
```

[`examples/media-mcp.env`](examples/media-mcp.env) is an example configuration. The image runs as a
non-root user, listens on port 8000 and has a health check (`GET /healthz`).

Results are files in `MEDIA_MCP_STORE_DIR`, which the image sets to `/var/cache/media-mcp`, a directory
that belongs to the image's user. The store directory belongs on a volume: mount one there (as above) so
that results go to the host's disk rather than the container's writable layer, and so that they survive
when the container is restarted or recreated. Do not mount a `tmpfs`, which is memory. A video is streamed
to its file as it downloads, and download links are read from the file, so a result never has to fit in
memory. Files are readable by the server's user only. The directory must belong to that user; the server
creates it (owner-only) when it is missing.

Each result is kept until it expires, also across a restart: next to its content the directory holds its
metadata (`<handle>.json`: owner, chat, type, size, model, expiry), and at startup the server rebuilds its
index from these files. Handles, `last` and download links made before the restart keep working. At startup
the server deletes only expired results and leftovers (content without metadata, metadata without content,
and files that were still being written); other files are left alone. A lower `MEDIA_MCP_STORE_TTL_SECONDS`
or an explicit nonzero `MEDIA_MCP_STORE_MAX_MB` applies to the results already kept. Download links are signed with a key the
server keeps in the directory (`link-signing.key`), unless `MEDIA_MCP_LINK_SIGNING_KEY` is set. Run one server
per store directory.

Sizing: the store uses the volume's free space minus `MEDIA_MCP_STORE_MIN_FREE_MB` (5 GB by default), with
roughly the daily output times `MEDIA_MCP_STORE_TTL_SECONDS` in days (7 by default) as a guide. An explicit
nonzero `MEDIA_MCP_STORE_MAX_MB` can impose an additional cap. When it is full, the oldest results are deleted
even if they have not expired; a warning naming each one is logged. A new result is never refused because of the free-space reserve: when the reserve
cannot be restored even by deleting every kept result, the result is kept and a warning is logged. To write a
result, the server first deletes the oldest results only as far as the volume needs room for it (an image
before it is written; a video before the download when the gateway reports its length, and otherwise when
the disk fills up while it is written, one result at a time, and the download goes on from the chunk that failed). A result is refused
only when nothing more can be deleted and it still cannot be written. `0` turns the reserve off. Lower the TTL, lower the free-space reserve, or raise the explicit cap to
match the disk.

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
| `MEDIA_MCP_VIDEO_MODEL` | none | Video model. The `generate_video` tool is offered only when this and `MEDIA_MCP_PUBLIC_URL` are set. |
| `MEDIA_MCP_VIDEO_FALLBACK_MODEL` | none | Fallback for videos. |
| `MEDIA_MCP_VIDEO_TIMEOUT_SECONDS` | `600` | Longest time one model may take for a video: start, wait and download. |
| `MEDIA_MCP_VIDEO_POLL_SECONDS` | `10` | How often a video job's status is checked. |
| `MEDIA_MCP_VIDEO_MAX_SECONDS` | `8` | Longest clip a caller may ask for (`seconds`). |
| `MEDIA_MCP_OPENWEBUI_URL` | required | Open WebUI's internal base URL, used to check tokens and read files. |
| `MEDIA_MCP_OPENWEBUI_TIMEOUT_SECONDS` | `30` | Timeout of calls to Open WebUI. |
| `MEDIA_MCP_STORE_DIR` | `/var/tmp/media-mcp` (the image: `/var/cache/media-mcp`) | Absolute path of the directory that holds the result files. |
| `MEDIA_MCP_STORE_TTL_SECONDS` | `604800` | How long results stay available (7 days); expired files are deleted. |
| `MEDIA_MCP_STORE_MAX_MB` | `0` | Optional disk limit of the result files; `0` means no fixed cap. The oldest results are deleted first when it is set. A video that is still downloading counts once it is complete. |
| `MEDIA_MCP_MAX_IMAGE_MB` | `20` | Largest input file or result image. When `MEDIA_MCP_STORE_MAX_MB` is nonzero, it must not exceed that cap. |
| `MEDIA_MCP_STORE_MIN_FREE_MB` | `5120` | Free-space reserve on the store volume; the oldest results are deleted first when a new result would cross it, but a result is never refused for it. `0` turns it off. |
| `MEDIA_MCP_MAX_INPUT_IMAGES` | `14` | Most input images in one call (image, references and mask image). |
| `MEDIA_MCP_MAX_VIDEO_MB` | `1024` | Largest result video; a download stops as soon as it passes this size. When `MEDIA_MCP_STORE_MAX_MB` is nonzero, it must not exceed that cap. |
| `MEDIA_MCP_PREVIEW_MAX_SIDE` | `1024` | Results with a longer side get a preview of at most this size. |
| `MEDIA_MCP_PREVIEW_MAX_KB` | `700` | Results larger than this get a preview of at most this size. The largest accepted value is 700: a tool answer is one SSE event, Open WebUI rejects an event over 1 MiB, and base64 adds a third. A larger value is lowered to 700 with a warning at startup. |
| `MEDIA_MCP_PUBLIC_URL` | none | Address at which the user's browser reaches this server, for example a path or host name behind the same reverse proxy as Open WebUI. It does not need to be reachable from the internet. Enables download links to full images and videos; required for `generate_video`. |
| `MEDIA_MCP_LINK_SIGNING_KEY` | a key kept in `MEDIA_MCP_STORE_DIR` | Secret (at least 32 characters) that signs download links. Without it, the server makes a random key the first time it needs one and keeps it in the store directory, so that links keep working after a restart. Changing it invalidates the links made before. |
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
- **Keep the server on an internal network.** Its MCP endpoint should be reachable by Open WebUI only.
  If you set `MEDIA_MCP_PUBLIC_URL`, expose only `/images/` to your users' browsers through your reverse
  proxy (it serves the download links of both images and videos, with byte ranges so that browsers can
  seek in a video). That address does not need to be reachable from the internet.
- **Download links are bearer links.** Anyone with a link can download that image or video until it
  expires (at most `MEDIA_MCP_STORE_TTL_SECONDS`). Every video result carries one, since a video can only
  be watched through its link. Links are only made when `MEDIA_MCP_PUBLIC_URL` is set, and the chat
  model, which sees them, passes them on to the user.
- **Scoping.** Handles and `last` only resolve for the user (and chat) that created them.
- **Retention.** Images and videos are files in `MEDIA_MCP_STORE_DIR`, with their metadata (owner,
  chat, type, size, model, expiry) and the link signing key, all readable by the server's user only. They
  are bounded in total size. Results are kept on disk for the retention period (7 days by default), across
  restarts, and deleted when they expire or are evicted; a result that expired while the server was stopped is deleted at the next startup.
  Anyone who can read the directory can read the results and make download links, so keep its volume private
  to the server.
  Logs record the tool, model, outcome and duration, never prompts, images, videos or tokens.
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
