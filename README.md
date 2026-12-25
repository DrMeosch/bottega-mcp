# bottega-mcp

MCP server that generates and edits images, and generates, extends and remixes videos, through an
OpenAI-compatible gateway, for Open WebUI.

The name is Italian: a bottega is an artist's workshop. The program was called media-mcp until December 2026
(see [Coming from media-mcp](#coming-from-media-mcp)).

Open WebUI's chat model calls the tools `generate_image` and `edit_image`, `generate_video` when a video
model is configured, and `extend_video` and `remix_video` when models for them are configured. The server
sends each request to a model behind your gateway (for example LiteLLM), returns the image into the chat (or a link to the video), and gives the result a short handle so that
later turns can keep working with it. It can read images the user attached in Open WebUI, route masked edits to a
mask-capable model, and fall back to a second model when the first one fails.

- Transport: MCP Streamable HTTP at `/mcp` (stateless; SSE responses with keep-alive). A call is answered
  as an SSE stream that sends a keep-alive comment every 15 seconds until the result is ready (with
  protocol version 2026-07-28, a call that ends within 15 seconds is answered with plain JSON).
- Auth: Open WebUI tool server auth type **session**. The user's own Open WebUI token is checked on every
  request with Open WebUI's `GET /api/v1/users/{id}/info`. Session tokens and the sub-agent and
  automation tokens Open WebUI uses for queued turns, sub-agent runs and automations are accepted;
  Open WebUI API keys (`sk-...`) are not.
- REST: every tool is also `POST /api/v1/tools/<tool>`, described by `/openapi.json` and browsable at
  `/docs`, for scripts, other services, or Open WebUI's OpenAPI tool servers, and to reach the results when
  Open WebUI is down. It takes client tokens of this server (off until one is configured; see "REST API").
- Operations: `/healthz`, `/readyz` (database and gateway, each reported) and Prometheus `/metrics`.
- State: a PostgreSQL database (`BOTTEGA_MCP_DATABASE_URL`) plus a directory of files. Each result (image or
  video) is a file in `BOTTEGA_MCP_STORE_DIR` for a limited time and a row in the database for good: owner,
  chat, model, prompt, size, times and cost. Every tool call is a job, also a row. Results, their handles,
  their download links and running videos survive a restart of the server; the history of results and
  jobs outlives the files.
- Gallery: with `BOTTEGA_MCP_PUBLIC_URL` set, each user has a personal gallery, plain web pages with all of
  their results, reached through a signed link that a tool gives on request (see "Gallery"). Results can be
  pinned there, or with `pin_result`, to keep them past their expiry, and deleted.

## Tools

### `generate_image(prompt, aspect?, quality?, reference_images?, background?)`

Creates a new image from a description.

| Argument | Meaning |
|---|---|
| `prompt` | What the image shows. |
| `aspect` | `1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `4:5`, `5:4` or `21:9`. Sent to the gateway as a `WIDTHxHEIGHT` size (gateways such as LiteLLM map it to the nearest ratio the model supports). Without it, the model's default is used. |
| `quality` | `standard` (default) or `high`. `high` uses the high-quality model. |
| `reference_images` | Optional images to take a style, character or object from. With references, the request goes to the edits endpoint with the references as input images. |

### `edit_image(prompt, image, reference_images?, mask?, background?)`

Changes an image that is already in the chat.

| Argument | Meaning |
|---|---|
| `prompt` | The change to make. |
| `image` | The image to change (see "Image references"). |
| `reference_images` | Optional other images to combine with it. The image to change is always sent first. |
| `mask` | Optional mask image. Transparent pixels mark the region to change; a mask without transparency is read as black and white, where white marks the region. It is converted to the OpenAI form (an RGBA PNG of the image's size) and the edit goes to the mask model. |

### `generate_video(prompt, image?, last_frame?, reference_images?, aspect?, seconds?, background?)`

Creates a short video clip from a description, optionally starting from an image, going from a first to a
last frame, or showing the subject of reference images. Offered only when `BOTTEGA_MCP_VIDEO_MODEL` and
`BOTTEGA_MCP_PUBLIC_URL` are both set.

| Argument | Meaning |
|---|---|
| `prompt` | What happens in the clip: subject, action, camera movement, style, sound. |
| `image` | Optional starting frame (see "Image references"). It is sent as PNG or JPEG. |
| `last_frame` | Optional frame the clip ends on (see "Image references"); needs `image`. Offered only when `BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS` is set, and the request then goes to those models. |
| `reference_images` | Optional images of a character, object or product the clip shows (see "Image references"), at most `BOTTEGA_MCP_VIDEO_MAX_REFERENCE_IMAGES`; not together with `image` or `last_frame`. Offered only when `BOTTEGA_MCP_VIDEO_REFERENCE_MODELS` is set, and the request then goes to those models. |
| `aspect` | `16:9` or `9:16`, sent as the size `1280x720` or `720x1280`. Without it, the model's default is used. |
| `seconds` | Length of the clip, from 1 to `BOTTEGA_MCP_VIDEO_MAX_SECONDS`. Models accept only some lengths (Veo: 4, 6 or 8, and 8 with a last frame or reference images); without it, the model's default is used. |

An argument the configuration does not offer is not listed in the tool's schema, and a call that passes it
anyway is refused with an error that names the variable; it is never dropped silently.

### `extend_video(video, prompt, background?)`

Continues a video this server made into a new, longer clip with a handle and link of its own; the original
stays. Offered only when `BOTTEGA_MCP_VIDEO_EXTEND_MODELS` and `BOTTEGA_MCP_PUBLIC_URL` are set.

| Argument | Meaning |
|---|---|
| `video` | `last_video` (the most recent video this server returned in the current chat) or a video handle (`vid_...`), scoped like image handles. |
| `prompt` | What happens next. The model decides the length of the added part (Veo: 7 seconds, up to 37 in total). |

### `remix_video(video, prompt, background?)`

Makes a changed version of a video this server made, as a new clip with a handle and link of its own.
Offered only when `BOTTEGA_MCP_VIDEO_REMIX_MODELS` and `BOTTEGA_MCP_PUBLIC_URL` are set.

| Argument | Meaning |
|---|---|
| `video` | As for `extend_video`. |
| `prompt` | The change to make. |

The gateway extends or remixes a video with the model that made it, from its gateway job, so both need the
gateway's id of the video (recorded with every video result) and a gateway that still has it. A video of a
model not listed in the tool's variable, a result recorded without a gateway id, or an expired result is
refused with an error that says which; a video the gateway no longer has fails with the gateway's error.
Neither tool falls back to another model.

A video takes minutes. The call returns when the video is ready, the job failed, or
`BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS` passed.

All the tools above take `background` (default false); see "Jobs".

### Jobs

Every call of the tools above runs as a job, recorded in the database: owner, chat, tool, arguments
(the prompt and options, and image references as handles or Open WebUI file ids, never image data or
tokens), state (`running`, `succeeded`, `failed`, `cancelled`), result handle or error, and times.
A job runs on the server, not in the request: a client that disconnects (the user presses Stop, Open WebUI
drops the connection) does not stop it, and its result is stored and can be fetched later.

- Without `background`, a call waits for its job up to `BOTTEGA_MCP_JOB_WAIT_SECONDS` and answers with the
  result as before. By default that is long enough for a video and its fallback, so an ordinary call
  answers with its result. A call that takes longer answers with the job id and a line asking to call
  `check_job`.
- With `background: true`, a call answers at once with the job id.

| Tool | Does |
|---|---|
| `check_job(job_id, wait_seconds?)` | The state of the job. A finished job answers with the result exactly as the tool would have (the image shown, the video link), after a status line; a failed job with the tool's error. Waits up to `wait_seconds` (default 20, at most 60) for a running job. |
| `cancel_job(job_id)` | Stops a running job and marks it cancelled. Says so when the gateway had already started a video, which it may bill. |
| `retry_with_fallback(job_id, background?)` | Sends a request that a model refused for its content policy to the fallback model, after the user said yes (offered only when a fallback model is configured; see "Routing"). |
| `list_jobs(state?, limit?, before?, user?)` | The caller's jobs, newest first, as JSON, each with its result handle and cost, or its error; `before` takes the last job id of a page (`next_before`). |
| `delete_jobs(job_ids?, finished_older_than_hours?, user?)` | Deletes finished jobs (never running ones, never results). |
| `list_results(kind?, limit?, before?, user?)` | The caller's results from every chat, newest first, as JSON: handle, kind, model, the start of the prompt, created, expires, expired, pinned, deleted (only on deleted results), cost (what the gateway reported; `null` when it did not say), and the signed link while the file exists and `BOTTEGA_MCP_PUBLIC_URL` is set. `before` takes the last handle of a page. |
| `pin_result(handle)` | Pins one of the caller's results: it is kept past its expiry until it is unpinned or deleted (see "Pins"). Refused (a tool error; REST 409) when it would take the pins of all users over their size limit. |
| `unpin_result(handle)` | Unpins it: it expires again at its original expiry time, and when that has passed it is deleted at the next sweep, within a minute. |
| `delete_result(handle)` | Deletes one of the caller's results for good, pinned or not: the file and the prompt at once, the row stays as history (see "Delete"). |
| `gallery_link(end_earlier_links?)` | A link to the caller's gallery, for a user who asks for it. With `end_earlier_links: true`, every link the user got before stops working (offered only when `BOTTEGA_MCP_PUBLIC_URL` is set). |

Every user sees only their own jobs and results; another user's id is answered like an unknown one. An
admin client token of the REST routes reaches every user's, or one user's with `user` (see "Client tokens
and roles"); for anyone else, `user` naming another user is refused.

A video job records the gateway's video id as soon as the gateway returns it. When the server restarts
while a video is being made, it picks the job up again at startup: it checks the gateway job and downloads
the video, and never starts it again; `check_job` then returns the video. An image call that was still
running at a restart, or a video the gateway had not accepted yet, is marked failed ("interrupted by a
restart"). At shutdown, calls that cannot be resumed get `BOTTEGA_MCP_SHUTDOWN_GRACE_SECONDS` to end. Each
running job's heartbeat is renewed every few seconds; a running job whose heartbeat is a minute old (its
server is gone) is marked failed.

A video job with input images keeps a copy of them in the store directory while the job runs: the starting
frame as `frame_<job id>`, the others as `frame_<job id>.last_frame` and `frame_<job id>.reference-<n>`
(never results: no handle, no row in the results, not in `list_results`). A job resumed after a restart
whose model then fails still tries the fallback model with the same images. They are written like results
(the oldest results are deleted when the volume is full or below its reserve); when they cannot be written,
the call fails with a clear error and its job ends failed at once. The files are removed when the job ends,
and at startup when no running job names them.

### Image references

`image`, `last_frame`, `reference_images` and `mask` accept:

- `last`: the most recent image this server returned in the current chat (or, when Open WebUI does not
  forward the chat id, for the current user);
- a handle such as `img_3f9a2c1b0d`, as named in an earlier result;
- an Open WebUI file URL, `/api/v1/files/<id>/content` (optionally with scheme and host), which is how Open WebUI shows attached images to
  the chat model. The host part of an absolute URL is ignored: files are always read from
  `BOTTEGA_MCP_OPENWEBUI_URL`, with the user's token.

An image whose EXIF orientation says to turn it (a phone's photo) is sent to the gateway turned upright,
as a browser shows it (a JPEG stays a JPEG), and so is a mask; any other image is sent as it is.

A video handle (`vid_...`) is not an image reference: the tools refuse it, and `last` always means the
last image, even after a video. The `video` argument of `extend_video` and `remix_video` takes the
opposite: `last_video` or a video handle, never an image.

### Results

Each result is one MCP image plus one line of text, for example:

```
Created image img_3f9a2c1b0d with model-a.
Edited image img_8d01e47a2c with model-b (fallback after model-a failed: HTTP 402).
```

When an image is larger than `BOTTEGA_MCP_PREVIEW_MAX_SIDE` pixels or `BOTTEGA_MCP_PREVIEW_MAX_KB`, the chat
gets a smaller preview (JPEG, or PNG when the image has transparency) and the line says so. Open WebUI
sends every earlier tool image to the chat model again on each turn, so a preview keeps that cost down.
The full image stays in the store under its handle, and edits always use the full image. When the chat
gets a preview and `BOTTEGA_MCP_PUBLIC_URL` is set, the line also carries a signed, expiring download link to
the full image.

A video result is one line of text, without an image: Open WebUI cannot show a video from a tool result.
The line carries a signed, expiring link to the video, which the chat model gives to the user; the
link plays the video in the browser. Without a public URL the video tools are not offered, and the server
logs a warning at startup.

```
Created video vid_5c2e9a71f0 with model-v. Video link for the user: https://media.example.org/images/vid_5c2e9a71f0?exp=...&sig=...
```

## Gallery

With `BOTTEGA_MCP_PUBLIC_URL` set, every user has a personal gallery: web pages with all of their images and
videos from every chat, that work in any browser, on a phone too, also when Open WebUI is down or the chat
is gone. The gallery has no accounts and no cookies: the link is the key (the admin session of the
"Admin pages" opens no gallery).

- **Index** (`/images/gallery/<token>/`): the user's results, newest first, 50 per page with Newer and
  Older links, filtered to all, images or videos. Each entry has a thumbnail (for a video its poster frame with a play marker), the
  model, the start of the prompt, when it was made, and when it expires or that it is pinned. Expired and
  deleted results stay listed as history, without their content. The thumbnails are small JPEG or PNG
  previews that the server makes from the image when a page first asks for them and keeps in memory, so
  that a page of 50 results loads a few megabytes on a phone instead of the full images. A video's poster
  is its first frame, taken with `ffmpeg` (part of the image; it must be on the `PATH` when the server runs
  outside the image), scaled to at most 480 pixels and kept beside the video file in the store directory
  as a small JPEG. It is made when the video is saved, and on first use for a video saved before; it goes
  with the video (delete, expiry, eviction). ffmpeg reads the file itself, never in the server's memory,
  with at most two running at once and a time limit. When no frame can be taken (no ffmpeg, a file it
  cannot read) the entry shows a plain video icon and the failure is logged once for that video. Above
  the results, a line shows what the pins of all users take against the pin limit, and the user's own (see
  "Pins").
- **Result page** (`/images/gallery/<token>/<handle>`): the full image, or the video in a player that can
  seek (byte ranges, so a download also resumes after an interruption or a restart), the whole prompt,
  model, size, cost, when it was made and when it expires. Its buttons download the file, pin or unpin the
  result, and delete it after a confirmation page; below them, the pin usage line. A pin refused for the pin
  limit comes back to the page with the reason above the buttons. Another user's handle is answered like an
  unknown one (404).
- Pages are plain HTML made by the server, without scripts, fonts or anything loaded from elsewhere. Every
  page is sent with `Content-Security-Policy: default-src 'none'` plus only what it needs (the page's own
  style, images and media from the server, forms back to it), `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer` and `Cache-Control: private`. The pin, unpin and delete forms carry a
  token derived from the link and the result, and are refused without it. Files are streamed from disk,
  never held in memory.

**Links.** A gallery link names the user and its expiry, signed with HMAC-SHA256 under the link signing
key (`BOTTEGA_MCP_LINK_SIGNING_KEY` or the key kept in the store directory). It is valid for
`BOTTEGA_MCP_GALLERY_LINK_DAYS` (30 by default). Only the tool `gallery_link` gives one, when the user asks for it:
no other answer carries it, so that it is not sent to the chat model with every turn and is not in a chat
that the user shares. Earlier links keep working until they expire, also across a restart or a new container
on the same database and volume; `gallery_link` with `end_earlier_links: true` ends all of the user's at once,
and changing the signing key ends everyone's. An expired or altered link shows a
short page saying the link does not work (HTTP 403); ask the chat model for a new one. **A gallery link is personal**: whoever has it sees, downloads, pins and deletes
that user's results (and only theirs) until it expires, so do not share or forward it.

### Pins

A pinned result is kept past its expiry, until it is unpinned or deleted: the retention sweep skips it,
and it is never deleted to make room. Pin and unpin with the buttons of the gallery or with `pin_result`
and `unpin_result`. While a result is pinned, its download links in new answers stay valid for a gallery
link's lifetime even past the result's expiry. Unpinning returns a result to its original expiry: when that
time has already passed, it is deleted at the next sweep (within a minute).

Pinned files count toward the disk use like any other (`BOTTEGA_MCP_STORE_MAX_MB` and the free-space reserve),
and the pins of all users together have a size limit, so that they can never take the room a new result
needs: the oldest results that are not pinned are always enough to make that room, and a new result is
stored. What a pinned result takes is its file plus, for a video, its poster frame. The limit is
`BOTTEGA_MCP_PIN_MAX_MB`, or by default half of the store's budget: half of `BOTTEGA_MCP_STORE_MAX_MB` when it is
set, else half of the room the store can use now (its results plus the volume's free space, less
`BOTTEGA_MCP_STORE_MIN_FREE_MB`), which follows the free space and so shrinks as the volume fills. Either way
it always leaves the room of the largest new result free (`BOTTEGA_MCP_MAX_VIDEO_MB` and its poster when a
video model is configured, else `BOTTEGA_MCP_MAX_IMAGE_MB`): with a cap, a larger `BOTTEGA_MCP_PIN_MAX_MB` is
refused at startup; without one, it is lowered to that when a pin is checked.

A pin that is refused gets the same message on every surface (`pin_result` answers it as a tool error,
REST with HTTP 409, the gallery and the admin pages on the result page), in one of three forms. Ordinarily
pins are at their limit: pinned results take X MB of Y MB, unpin or delete a pinned result first. When the
result alone is larger than the limit, the message says so (this result is X MB, the pin limit Y MB) and
that it cannot be pinned: unpinning would not help. When the limit is 0, pinning is off right now because
the store has no room to spare beyond what new results need: the message gives the store's budget and the
room kept in it for the largest new result, and says to free disk space or raise `BOTTEGA_MCP_STORE_MAX_MB`;
the server also logs this at startup. Unpinning and deleting are always
allowed, and pinning a result that is already pinned changes nothing. The check and the pin are one
database transaction under a lock, so pins made at the same time, by several users and the admin, never
cross the limit together. The gallery's index and result pages show what pins take against the limit
(all users together, and the user's own), and so do the admin pages.

Pins are never undone for the limit: pins that take more than it (taken before the limit existed, or
before the free space or the cap shrank) are kept, the pages show that pins are over the limit, the server
logs it at startup, and new pins are refused until enough pinned results are unpinned or deleted. Only such
pins can still fill the store: a new result that then finds only pinned results to delete fails with the
usual error ("The server could not store the result (the disk may be full).").

Poster frames of videos count toward the disk use too: on the first start after an upgrade, a store that is
near `BOTTEGA_MCP_STORE_MAX_MB` may delete its oldest results that are not pinned to bring the posters under the
cap (without a cap nothing changes).

### Delete

The Delete button (after its confirmation page) and the tool `delete_result`, which works without a public URL
too, delete the result's file and its prompt (also from the job that made it, with that job's notes and errors) at once and mark its row
`deleted`, with the time and who deleted it. The result stays in the gallery and in `list_results` as
deleted history, without its content; its file, thumbnail and download routes answer 404 like any result
that is no longer kept.

## Admin pages

The admin pages show every user's results, jobs and spend in a browser, under `/images/admin/`, for one
admin account. They work without Open WebUI and on a phone. Without the account configured there are no
admin pages: every address under `/images/admin/` answers 404.

**The account.** Set both `BOTTEGA_MCP_ADMIN_USERNAME` and `BOTTEGA_MCP_ADMIN_PASSWORD_HASH`, the Argon2id hash
of the password (a PHC string, `$argon2id$v=19$...`). The password itself is configured nowhere. Make the
hash with the server's own command, which asks for the password twice without showing it, or reads it from
the first line of its standard input (never from its arguments, which other users of the machine can see):

```sh
docker run --rm -it ghcr.io/drmeosch/bottega-mcp:latest python -m bottega_mcp hash-password
```

Put the printed hash in your secret store, like the other secrets (in an env file, keep it on one line; in
a Compose file, write each `$` as `$$`). The server refuses to start when only one of the two variables is
set or when the hash is not an Argon2 hash, with an error that names the variables and does not show the
value. A password has at least 12 characters.

**Sessions.** Signing in opens a session in the database, so it survives a closed browser and a restart of
the server. The browser keeps it in the cookie `__Host-bottega_mcp_admin` (`Secure`, `HttpOnly`,
`SameSite=Strict`, `Path=/`), which holds a random token; the database keeps only its SHA-256. A session
lasts `BOTTEGA_MCP_ADMIN_SESSION_HOURS` (12 by default) from the sign-in, however much it is used, and then
the pages ask to sign in again. The Sign out button ends it at once. A new username or password hash ends
every session at once (a session belongs to the account it was opened for). Ended sessions are deleted at
the next sign-in or by the minutely retention sweep. Because the cookie is `Secure`, browsers send it only
over HTTPS (or to `localhost`): reach the pages over HTTPS.

**Pages.** All are plain HTML made by the server, like the gallery's, without anything loaded from
elsewhere, and without scripts except the studio's own (see [Studio](#studio)).

- **Results** (`/images/admin/results/`): every user's results, newest first, 50 per page with Newer and
  Older links that keep the filters: user, kind, model, tool, and a date range (from and to, UTC days,
  both included). Each entry has the thumbnail (for a video its poster), the user and the client it came
  through, the tool, the model, the start of the prompt, when it was made, and when it expires or that it
  is pinned; deleted and expired results stay listed as history. Above them, a line shows what the pins of
  all users take against the pin limit, and that pins are over it when they are (see "Pins").
- **Result page** (`/images/admin/results/<handle>`): the gallery's result page with the user, the client,
  the tool and the chat. Download, Pin, Unpin and Delete (after a confirmation page) work for any user's
  result; a pin or a delete records the admin (`admin-account:<username>`) as who made it. Admin pins count
  toward the pin limit like any other, and a refused pin is explained on the page as in the gallery. Videos
  are streamed with byte ranges.
- **Jobs** (`/images/admin/jobs/`): every user's jobs, newest first, 50 per page, filtered by user, tool and
  state. A **job page** shows its timings (created, started, finished, duration), its state, error, gateway
  model and attempt, a link to its result, and its arguments, without anything secret: values named like a
  token, key, secret, password, cookie or authorization, and bearer tokens, JWTs and API keys inside
  other text (never the prompt) are removed, and
  image bytes (a data URL or base64 text) are replaced by their size. A running job can be cancelled, a
  finished one deleted (after a confirmation page).
- **Statistics** (`/images/admin/stats`): the tool calls (jobs), the failed ones, the results and the spend
  (what the gateway reported the calls cost, in its currency, also those that failed or were cancelled) today, this week, this month and all time,
  and per day for the last 31 days, per week for 12 weeks or per month for 12 months, each also broken down
  by user, tool or model. Days, ISO weeks (from Monday) and months are in UTC. The figures come from the
  database's rows, never from the process's counters, so they survive a restart; a job a user deleted is no
  longer counted as a call. The queries use the time indexes; at 100 000 results and jobs the page takes
  well under a second.
- **Studio** (`/images/admin/studio/`): the media tools as forms, run for the admin account (see
  [Studio](#studio)).

**Requests.** Every form post (the sign-in too) carries a token: for the pages, an HMAC with the link
signing key over the session; for the sign-in form, over a random value in a second `__Host-` cookie. A post
is also refused (403) when the browser says it comes from another site (`Sec-Fetch-Site` other than
`same-origin` or `none`; from a browser without that header, an `Origin` other than the `Host`). Every
answer is sent with `Content-Security-Policy: default-src 'none'` plus only the page's own style, images and
media from the server, forms back to it, `frame-ancestors 'none'` and `base-uri 'none'`, and
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and
`X-Frame-Options: DENY`.

**Failed sign-ins.** After 5 failed sign-ins from one client address within 15 minutes, its sign-ins are
refused (HTTP 429, with `Retry-After`) until the oldest failure is 15 minutes old. Every sign-in answer
comes a second after the request at the earliest, and at most two passwords are checked at once. The
client address is the one the server sees: behind a reverse proxy, that is the proxy's, unless the proxy
is trusted with uvicorn's `FORWARDED_ALLOW_IPS` (then the `X-Forwarded-For` address it sends); an IPv6
client counts by its /64. The count is kept in the server's memory: a restart clears it. Sign-ins are
counted in `/metrics` (`bottega_mcp_admin_sign_ins_total{outcome}`, without user names), and every failure
is logged with the client address, never with the password or a token.

**Route.** The admin pages are under `/images/`, like the download links and the gallery: a reverse proxy
that forwards `/images/` to the server serves them too, and nothing else needs to be routed. Keep `/mcp`
unrouted. The admin session opens only the admin pages: it is not accepted by the REST routes, MCP or the
gallery, and the admin pages accept no gallery link and no client token. REST admin tokens work as before.

### Studio

The studio generates and edits images and videos from the browser, with every media tool the server
offers, without Open WebUI and without a REST client. It is part of the admin pages: it exists only with
the admin account, and every page and form needs the admin's session, like the other admin pages.

- **Studio** (`/images/admin/studio/`): a tile per tool, the admin's latest requests, and links to its
  results in the results list and (with `BOTTEGA_MCP_PUBLIC_URL`) in its gallery.
- **A form per tool** (`/images/admin/studio/<tool>`): `generate_image` and `edit_image`, and, when their
  models are configured, `generate_video`, `extend_video` and `remix_video`. A video form, and a field of
  one (a last frame, reference images), is shown exactly when the tool lists it on MCP and REST.
- **A job's page** (`/images/admin/studio/jobs/<job id>`): it reloads itself every few seconds (a
  `<meta http-equiv="refresh">`, no request held open) while the job runs, with a Cancel button; then it
  shows the result with Download, Pin, Unpin and Delete as the admin's result page does, and buttons to
  edit or animate an image, or extend or remix a video, in the studio; or the job's error. The job also has
  its admin job page.

A form is sent as one `multipart/form-data` post and becomes the same tool call as on MCP and REST: the
tool's own arguments, checked by the tool's own validation and run as an ordinary background job, through
the same routing, fallbacks and gateway calls. The call acts for the admin account (user
`admin-account:<username>`, client `studio`): its job and result are the admin's, listed in the results
and jobs with every other user's, counted in the statistics, in the admin's gallery, and in `/metrics`
with the surface `studio`. A restart while a job runs is handled as for any job.

| Form | Fields it sends | Tool arguments |
| --- | --- | --- |
| Generate an image | `prompt`, `aspect`, `quality`, `reference_images` (picks), `reference_files` | `prompt`, `aspect`, `quality`, `reference_images` |
| Edit an image | `image` (pick) or `image_file`, `prompt`, `mask_file`, `reference_images`, `reference_files` | `image`, `prompt`, `mask`, `reference_images` |
| Generate a video | `prompt`, `image` or `image_file`, `last_frame` or `last_frame_file`, `reference_images`, `reference_files`, `aspect`, `seconds` | the same names |
| Extend a video, Remix a video | `video` (pick), `prompt` | `video`, `prompt` |

Every form starts with the hidden field `form`, the session's form token. An image input is either a kept
result picked from the results of every user (by its thumbnail; a result's studio button picks it) or a
file uploaded with the form; an uploaded file is used instead of a pick. Each list of results to pick
shows the newest first, a page at a time: its Newer and Older buttons send the form with `show`
(`<list>:before:<handle>` or `<list>:after:<handle>`) and get it back with that list's other results, the
prompt and every choice kept and no job started (a chosen result stays at the top of its list; files are
not kept, so choose them again). The field `<list>_page` keeps where each list stands. Enter in a field
starts the request, as the Start button does. An uploaded file is handed
to the tool in memory, named `upload:image`, `upload:last_frame`, `upload:mask` or `upload:reference-<n>`
in the job's arguments: it is not stored apart from the result the tool keeps, and what it holds is read
by the server's image decoder, whatever its name or declared type says. A file that is not an image in a
supported format is refused (400) with the reason.

**Upload limits.** The post is read while it arrives and refused as soon as it breaks a limit, never after
it was read whole: a file over `BOTTEGA_MCP_MAX_IMAGE_MB`, more input images than `BOTTEGA_MCP_MAX_INPUT_IMAGES`
(the image, the frames and the references; a mask is not an input image), or a body larger than these
limits allow in all (a declared `Content-Length` over it is refused before any byte is read) answer 413
with the form again. The tool then checks its own limits as on every surface (for example the image and its
references together). The session, the same-site check and the form token are checked before any file is
read: a cross-site post is refused before its body is read, and the token must be the form's first field.

**The mask editor.** The edit form paints the region to change over the image: a brush, an eraser, the
brush size, Undo and Clear. It follows pointer events, so a mouse, a finger or a pen paints, and the page
does not scroll while a finger paints on the image. On sending, the painting is turned into a mask image
of the image's own size, black with the painted region white, and sent as `mask_file`. What the editor
shows is that mask: the painted region in color with a white border, exactly what is sent, so the eraser
leaves no trace where it took paint away. The server turns
it into the gateway's mask as any other mask (white or transparent pixels mark the region to change; a
mask of another size is scaled to the image). Without scripts, or instead of painting, upload a mask image
in the same field. The editor works at phone and desktop widths; with nothing painted, the whole image is
edited. Masked edits need `BOTTEGA_MCP_MASK_MODEL`; without it the form has no mask.

A photo whose EXIF orientation says to turn it (as phones store them) is shown upright, as browsers show
it, and is sent upright: on every surface, the server turns an input image as its orientation says before
the gateway gets it (a JPEG stays a JPEG), and a mask the same way, so a region painted on the upright photo
is the region the model changes.

**Script policy.** The studio's form pages load one script, `studio-<hash>.js`, served by the server itself
under `/images/admin/studio/static/` (its name holds a hash of its content, so it is cached for good) and
only to the signed-in admin. It draws the mask editor and checks the size and count of files before they
are sent; it makes no request of its own and the forms work without it. The studio's pages send the admin
pages' `Content-Security-Policy` plus their own style, `img-src 'self' blob:` (to show a chosen file before
it is sent) and `script-src 'self'`: no inline script, no `eval`, no other origin, and no `connect-src`
(so the script cannot send anything). Every other admin page keeps its policy without scripts.

**Refused requests.** When a model refuses a request for its content policy, the job's page has a button that
sends it to the fallback model (see "Routing"). A request with an uploaded file cannot be sent again, since the
file is not kept.

## Skills

[`skills/`](skills/) holds agent skills that teach a chat model how to use the tools: when to call which
tool, which arguments to pick and how to read the results. Each skill is a folder with a `SKILL.md`
(YAML front matter with `name` and a `description` that says when to load it, then the instructions).

| Skill | Tools |
|---|---|
| [`media-images`](skills/media-images/SKILL.md) | `generate_image` and `edit_image`: handles, `last`, references and masks |
| [`media-video`](skills/media-video/SKILL.md) | `generate_video`, `extend_video` and `remix_video` |
| [`media-jobs`](skills/media-jobs/SKILL.md) | `check_job`, `cancel_job`, `retry_with_fallback`, `list_jobs`, `delete_jobs`, `list_results`, `gallery_link`, `pin_result`, `unpin_result` and `delete_result` |

Open WebUI distributions that register this server may bundle them; a client without skill support can
paste them into the model's system prompt. They are versioned with the server and checked by
`tests/test_skills.py`.

## Routing

All model names come from configuration:

| Request | Model | Fallback |
|---|---|---|
| no mask | `BOTTEGA_MCP_DEFAULT_MODEL` | `BOTTEGA_MCP_FALLBACK_MODEL` |
| `quality: high` | `BOTTEGA_MCP_QUALITY_MODEL` (or the default model when unset) | `BOTTEGA_MCP_FALLBACK_MODEL` |
| with a mask | `BOTTEGA_MCP_MASK_MODEL` (masked edits are refused when unset) | `BOTTEGA_MCP_MASK_FALLBACK_MODEL` |
| video | `BOTTEGA_MCP_VIDEO_MODEL` (the video tool is not offered when unset, or without `BOTTEGA_MCP_PUBLIC_URL`) | `BOTTEGA_MCP_VIDEO_FALLBACK_MODEL` |
| video with `last_frame` | the first model in `BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS` (the argument is not offered when unset) | the second model there, if any |
| video with `reference_images` | the first model in `BOTTEGA_MCP_VIDEO_REFERENCE_MODELS` (the argument is not offered when unset) | the second model there, if any |
| `extend_video`, `remix_video` | the model that made the video, when `BOTTEGA_MCP_VIDEO_EXTEND_MODELS` or `BOTTEGA_MCP_VIDEO_REMIX_MODELS` lists it | none |

A request that a model refuses for its content policy is **not** sent to the fallback by itself. The answer says
so, names the other model, and asks the chat model to ask the user; when the user says yes,
`retry_with_fallback` sends that one request to the fallback model. A refusal is recognised by the error's code or
type (`content_policy_violation`, `moderation_blocked` or `content_filter`, as in the OpenAI API), or by the name
LiteLLM gives its own exception at the start of the message: `litellm.ContentPolicyViolationError:`, also after
`litellm.BadRequestError: `. No other words in a message count; any other error counts like any failure.

Any other request falls back once, after an HTTP error (402 included), a network error or timeout, an empty
result, or a result that is not a readable image (for videos: a failed job, no video after
`BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS`, or a result that is not an MP4, QuickTime or WebM file). The result text
names the model that answered and why the first one was not used. When both fail, the tool returns an
error naming both reasons.

Requests go to the gateway's OpenAI-style `POST {BOTTEGA_MCP_GATEWAY_URL}/images/generations` (JSON) and
`POST {BOTTEGA_MCP_GATEWAY_URL}/images/edits` (multipart: `image` or `image[]`, and `mask`, as in the
OpenAI API). The Open WebUI user id goes in the `user` field, so the gateway can track spend per user.
Results are read from `b64_json` (or a `data:` URL); a result that is only a plain URL counts as unusable.

Videos use the gateway's OpenAI-style videos API, as LiteLLM serves it: `POST {BOTTEGA_MCP_GATEWAY_URL}/videos`
starts a job (JSON with `model`, `prompt`, `user`, and `size` and `seconds` when given; multipart with the
starting frame as `input_reference` when there is one), `GET /videos/{id}` is checked every
`BOTTEGA_MCP_VIDEO_POLL_SECONDS` until the job is `completed` or `failed`, and `GET /videos/{id}/content`
downloads the video. A status check or download that fails with a network error, a timeout, HTTP 408, 429
or 5xx, or an answer that is not JSON, is tried again until `BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS` passed, since the
gateway may bill the video either way; the job itself is never started twice for one model.

The other video capabilities have no field in the OpenAI videos API. They use the forms LiteLLM passes on to
Google Veo:

| Capability | Request |
|---|---|
| `last_frame` | `POST /videos` as JSON, with `extra_body.instances` holding `image` and `lastFrame`, each `{"bytesBase64Encoded", "mimeType"}` (LiteLLM merges `instances` into Veo's request instance). |
| `reference_images` | `POST /videos` as JSON, with `extra_body.instances.referenceImages`: `[{"image": {...}, "referenceType": "asset"}, ...]`. |
| `extend_video` | `POST /videos/edits` as JSON: `model`, `prompt`, `user` and `video: {"id": <gateway video id>}`. For Veo, LiteLLM's edits endpoint reads the video from the gateway job and asks Veo to extend it. |
| `remix_video` | `POST /videos/{id}/remix` as JSON: `model`, `prompt`, `user` (the OpenAI videos API). |

The new job is then checked and downloaded like any other. What LiteLLM passes on (as of LiteLLM 1.115):
`last_frame`, `reference_images` and `extend_video` work with Veo 3.1 on Vertex AI (`vertex_ai/veo-3.1-generate-001`
and `-fast-001`), not with `gemini/` Veo models, where LiteLLM sends these fields in the wrong place or
answers that the endpoint is not supported. LiteLLM has no remix for Veo (it answers HTTP 500, "Video remix is
not supported"), and no `/videos/extensions` for Veo, so the length of an extension cannot be chosen; leave
`BOTTEGA_MCP_VIDEO_REMIX_MODELS` unset for Veo. Remix works for the models whose LiteLLM provider implements
it, such as OpenAI's.

## Open WebUI setup

1. Run the container next to Open WebUI on the same internal network (see "Run").
2. In Open WebUI, add a tool server (**Admin Settings > External Tools**, or `TOOL_SERVER_CONNECTIONS`):
   - type: **MCP (Streamable HTTP)**
   - URL: `http://bottega-mcp:8000/mcp`
   - auth: **Session** (Open WebUI forwards the signed-in user's token)
3. Enable the tool server for the models that should use it, with native function calling.
4. Optional: set `ENABLE_FORWARD_USER_INFO_HEADERS=true` in Open WebUI so that it forwards the chat id
   (`X-OpenWebUI-Chat-Id`). Handles and `last` are then scoped per chat instead of per user.
5. Consider turning off Open WebUI's built-in image generation for those models, so the chat model sees
   one set of image tools.
6. Long calls: a video call runs for minutes (up to `BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS`, twice that when the
   fallback runs), and an image call up to `BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS` (also twice with the
   fallback). Open WebUI's MCP client gives up only after 300 seconds without any data, and the keep-alive
   comments of the answer stream reset that wait, so Open WebUI keeps the call open as long as the call
   runs. `AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER` (or `AIOHTTP_CLIENT_TIMEOUT` when that is unset) does not
   lengthen that wait: when set, it limits the whole tool call, so leave both unset or set it longer than
   the longest call. A proxy between Open WebUI and this server must pass streamed responses through
   without buffering them and must not cut a response that stays open this long. For video generation,
   `BOTTEGA_MCP_PUBLIC_URL` must be set too, or the video tool is not offered.
7. For download links and the gallery (`BOTTEGA_MCP_PUBLIC_URL`): give this server's `/images/` an address
   on a reverse proxy that the user's browser reaches, for example the proxy in front of Open WebUI, and set
   `BOTTEGA_MCP_PUBLIC_URL` to it. Forward exactly the prefix `/images/`: it serves the download links and,
   below `/images/gallery/`, every gallery page, so nothing else needs a route. Do not route `/mcp`
   through it; only Open WebUI reaches that, on the internal network. With a host name
   (`https://media.example.org`) the proxy forwards `/images/...` as it is; with a path
   (`https://chat.example.org/media`) it forwards `/media/images/...` as `/images/...` (the gallery's links
   and redirects are relative, so they work under a path). The address does not need to be reachable from
   the internet.

## REST API

Every tool of the MCP endpoint is also a REST route, from the same definition: the same arguments, the same
checks, the same answers and the same error texts. A tool added to the server gets its route and its entry in
the OpenAPI document with it.

```sh
curl -sS http://bottega-mcp:8000/api/v1/tools/list_results \
  -H "Authorization: Bearer $BOTTEGA_MCP_PERSONAL_TOKEN" \
  -H 'Content-Type: application/json' -d '{"kind": "video", "limit": 5}'
```

- `POST /api/v1/tools/<tool>` takes the tool's arguments as a JSON object (an empty body is `{}`) and
  answers `200` with:
  - `content`: what the MCP tool answers, as blocks: `{"type": "text", "text": ...}`, and
    `{"type": "image", "mime_type": ..., "data": "data:<type>;base64,..."}` for the image (or its preview)
    shown in a chat;
  - `result`: the image or video the answer carries, or `null`: `handle`, `kind`, `model`, `mime_type`,
    `width`, `height`, `size_bytes`, `cost` (what the gateway reported the call cost; `null` when it did
    not say), `link` (a signed download link; `null` without `BOTTEGA_MCP_PUBLIC_URL`), `created_at`,
    `expires_at`, `job_id`. A video, however large, comes back as its link, never as its bytes;
  - `job`: the job the call ran as (`job_id`, `tool`, `state`), or `null`;
  - `data`: the page of `list_results` and `list_jobs`, or what `delete_jobs` deleted, or `null`.
- Errors answer `{"error": <the text MCP answers>}` with a status: `400` invalid arguments or a request
  the tool refuses, `401` no valid client token or an invalid `X-OpenWebUI-User-Jwt`, `403` a call that
  acts for no user, or names another user's items without an admin token, `404` an unknown tool, job or
  handle, `413` an input too large, `422` the model refused the request for its content policy, `429` too many running jobs of the user or the gateway's rate limit, `500` an unexpected error, `502` the
  gateway (or Open WebUI) failed, `503` the database is not available, `504` the gateway timed out, `507`
  the result could not be stored.
- A long call is answered when it ends, like over MCP: pass `"background": true` to get a job id at once,
  then `check_job`. After `BOTTEGA_MCP_JOB_WAIT_SECONDS` a call answers with its job id anyway.
- Images are referenced by handle (`img_...`) or `last`. Open WebUI file URLs can only be read through the
  MCP endpoint, which has the user's Open WebUI session. Handles and `last` are scoped to the user and the
  `X-OpenWebUI-Chat-Id` header, as over MCP: a REST call without that header works with the results made
  without one.

### OpenAPI and `/docs`

`GET /openapi.json` is an OpenAPI 3.1 document of the tool routes, generated from the tools: one `POST`
operation per tool, its `operationId` the tool's name, its request body the tool's argument schema, and
bearer authentication. `GET /docs` shows it with Swagger UI, served from this server (no CDN; strict
content security policy). Both answer without a token.

### Client tokens and roles

REST calls take a client token of this server, `Authorization: Bearer <token>`, from one of three lists.
Each is a comma list of named entries; a name is 1 to 64 letters, digits, `.`, `_` or `-`, and a token at
least 16 characters without spaces, commas or colons (for example `openssl rand -hex 32`). All three are
empty by default, and then REST is off: the tool routes answer 401, and only `/healthz`, `/readyz`,
`/metrics`, `/openapi.json` and `/docs` answer.

| Variable | Entries | Role |
|---|---|---|
| `BOTTEGA_MCP_TOKENS` | `name:token` | Service, such as Open WebUI's OpenAPI tool server connection. Acts for the user that the signed `X-OpenWebUI-User-Jwt` header names. Without that header a call acts for no user, and a tool refuses it (403). |
| `BOTTEGA_MCP_USER_TOKENS` | `name:token:user` | Personal token, bound to one Open WebUI user id (Admin Settings > Users, or the `id` of `GET /api/v1/auths/`). Acts for that user, whatever header it sends. |
| `BOTTEGA_MCP_ADMIN_TOKENS` | `name:token` | Admin: `list_results`, `list_jobs`, `delete_jobs`, `check_job`, `cancel_job`, `pin_result`, `unpin_result` and `delete_result` reach every user's results and jobs, and the listed items name the user and the client (`user`, `caller`). `list_results`, `list_jobs` and `delete_jobs` take `user` to reach one user's only. To make a result, or for `gallery_link`, it needs the forwarded user header, like a service token. The gallery link is only given for the user's own results, never to an admin looking at another user's, because it opens that user's whole gallery. |

The server refuses to start, naming the variables and entry names (never a token), when an entry is
malformed, a name is used twice in one list, or a token is given twice, also in two lists: every client
gets a token of its own, in one role. Tokens are compared in constant time and never logged; a call is
logged with its tool, the client's role and entry name (`service:openwebui`), and its status. Every result
and job row records that client (`caller`: `openwebui` for the MCP endpoint, else `service:<name>`,
`user:<name>` or `admin:<name>`), besides the user it was made for. The `user` argument is refused (403)
for anyone but an admin token naming another user. The Open WebUI role in the forwarded JWT does not make a
caller an admin; only an admin token does.

### The forwarded user: `X-OpenWebUI-User-Jwt`

Open WebUI forwards the signed-in user to tool servers as a signed JWT when it runs with
`ENABLE_FORWARD_USER_INFO_HEADERS=true` and `FORWARD_USER_INFO_HEADER_JWT_SECRET` set. Set
`BOTTEGA_MCP_OPENWEBUI_JWT_SECRET` to the same secret. A service or admin token call with that header acts for
the user in its `sub` claim (Open WebUI's user id). The JWT must be HS256, signed with that secret, and
not expired (`exp` is required; Open WebUI gives it 5 minutes); otherwise the call is refused (401), as it is
when the header comes but `BOTTEGA_MCP_OPENWEBUI_JWT_SECRET` is not set. A personal token ignores the header.
The MCP endpoint does not use the header: it keeps checking the user's own Open WebUI session.

### Open WebUI as an OpenAPI tool server

The MCP connection (see "Open WebUI setup") is the usual way. To use the REST routes instead, or as a second
way in while the MCP connection has trouble:

1. Add a service token: `BOTTEGA_MCP_TOKENS=openwebui:<token>`, and `BOTTEGA_MCP_OPENWEBUI_JWT_SECRET=<secret>`.
2. In Open WebUI set `ENABLE_FORWARD_USER_INFO_HEADERS=true` and
   `FORWARD_USER_INFO_HEADER_JWT_SECRET=<the same secret>`.
3. Add a tool server: type **OpenAPI**, URL `http://bottega-mcp:8000`, path `openapi.json`, auth **Bearer**
   with the service token.

Each call then carries the user, and the results are theirs, the same as over MCP.

### Metrics

`GET /metrics` serves Prometheus metrics:

- `bottega_mcp_tool_calls_total{tool, surface, outcome}`: calls since the start, by tool, `mcp`, `rest` or
  `studio`,
  and outcome (`ok` or the error kind: `invalid`, `forbidden`, `not_found`, `gateway`, ...);
- `bottega_mcp_tool_call_duration_seconds{tool}`: a histogram of how long calls took;
- `bottega_mcp_jobs{state}`: the jobs in the database by state;
- `bottega_mcp_spend_total{tool, model}`: what the gateway reported the calls cost: every result in the
  database, and the calls that failed or were cancelled after the model was paid (in the gateway's currency; LiteLLM reports US dollars);
- `bottega_mcp_database_up`: whether the database answered this scrape;
- `bottega_mcp_admin_sign_ins_total{outcome}`: sign-ins of the admin pages since the start: `ok`, `failed`
  (wrong username or password), `limited` (too many failures of the client), `busy` (too many password
  checks waiting) or `refused` (no valid form token, or from another site).

The jobs and the spend come from the database, so they survive a restart; the call counters start again
at zero, which Prometheus handles. No label holds a user, a token name, a prompt or a handle. A scrape needs
a client token (any role), except from a local address (loopback or a private network) that reaches the
server directly: a request with `Forwarded`, `X-Real-IP` or `X-Forwarded-*` headers came through a proxy
and needs a token. Do not route `/metrics` through a public reverse proxy without a token.

### Readiness

`GET /readyz` answers 200 when the server is ready, else 503, and reports each check:

```json
{"status": "ready", "server": {"ok": true}, "database": {"ok": true}, "gateway": {"ok": true}}
```

`server` is false until the database is migrated and the results are loaded, and while another server holds the
database's lock (see "Run"); `database` is whether the
database answers now; `gateway` whether the gateway answers its model list (`GET <gateway>/models`, which
costs nothing; asked at most every 20 seconds) and takes the key, with a `detail` when not. The image's
health check (`python -m bottega_mcp.healthcheck`) reads the server and database checks only: a gateway that
is down makes the calls fail with a clear error, and restarting this server would not help.

## Database

The server keeps its results index and its jobs in PostgreSQL (version 13 or later). Create a role and a
database for it once, as a PostgreSQL superuser (or a role allowed to create roles and databases), with
your own names and a strong password:

```sql
CREATE ROLE <role> LOGIN PASSWORD '<password>';
CREATE DATABASE <database> OWNER <role>;
```

Then point the server at it, from your secret store (the URL holds the password):

```sh
BOTTEGA_MCP_DATABASE_URL=postgresql://<role>:<password>@<host>:5432/<database>
```

That is all. The server never creates or changes roles, databases, users or grants. At startup it connects
(trying again for about a minute, so the database may start after it), takes an advisory lock, applies its
own numbered migrations that are not applied yet (each in one transaction, recorded in the table
`schema_migrations`), and releases the lock; only then is it ready. Without `BOTTEGA_MCP_DATABASE_URL`, or
when the database cannot be reached or migrated, it refuses to start with a one-line message. Its tables
are `result` (one row per result), `job` (one row per tool call), `unkept_spend` (what calls without a result
cost), `gallery_generation` (who ended their earlier gallery links) and `admin_session`. Back the database up like any other.

While the database is away at runtime, tool calls fail with a clear message, `/readyz` answers 503, and the
pool reconnects by itself once the database is back. A result made while it was away is kept: its record
waits next to its file (`<handle>.json`) and its row is written when the database is back, by the same
process or by the next one.

**Upgrading from a version without a database:** create the role and database as above, set
`BOTTEGA_MCP_DATABASE_URL`, and start the new version on the same store volume. At startup the server imports
every result it finds (its `<handle>.json` metadata) into the database and then removes that metadata
file; content files are kept. Handles, `last` and download links made before the upgrade keep working until
the results expire. The prompts of those results were never kept, so their rows have none.

The upgrade is one way. A version without a database deletes every stored image and video that has no
`<handle>.json` file, so rolling back after the upgrade loses the stored results. Back up the store volume
before upgrading.

## Run

```sh
docker run -d --name bottega-mcp --network <open-webui-network> \
  --env-file bottega-mcp.env \
  -e BOTTEGA_MCP_GATEWAY_API_KEY -e BOTTEGA_MCP_DATABASE_URL \
  -v bottega-mcp-store:/var/cache/bottega-mcp \
  ghcr.io/drmeosch/bottega-mcp:latest
```

`latest` follows `main`. Once there are releases, use a version tag instead, so that an upgrade is a decision, and
read [`CHANGELOG.md`](CHANGELOG.md) before each one. [`examples/bottega-mcp.env`](examples/bottega-mcp.env) is an
example configuration. The image runs as a
non-root user and listens on port 8000. `GET /healthz` answers 200 while the process serves HTTP
(liveness); `GET /readyz` answers 200 once the database is migrated and the results are loaded, while the
database and the gateway answer, and 503 otherwise (readiness; see "Readiness"). The image's health check
asks `/readyz` for the server and the database, with a start period of 90 seconds so that a database that
starts after the server, or a slow first migration, does not mark it unhealthy. Give the container a stop grace period (Docker: `stop_grace_period`, 10 seconds by
default) longer than `BOTTEGA_MCP_SHUTDOWN_GRACE_SECONDS`.

Results are files in `BOTTEGA_MCP_STORE_DIR`, which the image sets to `/var/cache/bottega-mcp`, a directory
that belongs to the image's user. The store directory belongs on a volume: mount one there (as above) so
that results go to the host's disk rather than the container's writable layer, and so that they survive
when the container is restarted or recreated. Do not mount a `tmpfs`, which is memory. A video is streamed
to its file as it downloads, and download links are read from the file, so a result never has to fit in
memory. Files are readable by the server's user only. The directory must belong to that user; the server
creates it (owner-only) when it is missing.

Each result is kept until it expires, also across a restart: the database is the index of the files, and
at startup the server rebuilds its in-memory index from the rows whose files are complete. Handles, `last`
and download links made before the restart keep working. When a result expires or is evicted, its file is
deleted and its row is marked expired (with the reason: `retention`, `evicted`, `missing` when the file
was gone, or `deleted` when the user deleted it), never deleted, so `list_results` keeps the
history. Pinned results do not expire and are not evicted (see "Pins"), and stay pinned across a restart. At startup the server deletes only expired
results and leftovers (content that no live row names, and files that were still being written); other
files are left alone. A result whose file is missing (for example after starting on a fresh volume with
the same database) is marked expired. A lower `BOTTEGA_MCP_STORE_TTL_SECONDS` or an explicit nonzero
`BOTTEGA_MCP_STORE_MAX_MB` applies to the results already kept. Download links are signed with a key the
server keeps in the directory (`link-signing.key`), unless `BOTTEGA_MCP_LINK_SIGNING_KEY` is set. Run one
server per store directory and per database: a server holds a lock in the database while it runs. A second one
waits up to 30 seconds for the first to stop and then refuses to start, so replace a server by stopping the old
one first (Kubernetes: `strategy: Recreate`; a rolling update that waits for the new server to be ready never
ends). A running server that finds that another one has taken the lock (after a lost database connection)
stops with a non-zero exit code. The lock needs a direct connection to PostgreSQL or a proxy that pools whole sessions.

Sizing: the store uses the volume's free space minus `BOTTEGA_MCP_STORE_MIN_FREE_MB` (5 GB by default), with
roughly the daily output times `BOTTEGA_MCP_STORE_TTL_SECONDS` in days (7 by default) as a guide. An explicit
nonzero `BOTTEGA_MCP_STORE_MAX_MB` can impose an additional cap. When it is full, the oldest results are
deleted even if they have not expired; a warning naming each one is logged, and their rows are marked
`evicted`. A new result is never refused because of the free-space reserve: when the reserve cannot be
restored even by deleting every kept result, the result is kept and a warning is logged. To write a result,
the server first deletes the oldest results only as far as the volume needs room for it (an image before it
is written; a video before the download when the gateway reports its length, and otherwise when the disk
fills up while it is written, one result at a time, and the download goes on from the chunk that failed). A
result is refused only when nothing more can be deleted and it still cannot be written. `0` turns the
reserve off. Lower the TTL, lower the free-space reserve, or raise the explicit cap to match the disk.

### Coming from media-mcp

The tools, results, download links, gallery links and pins stay as they are. What changes is what you set:

- Every setting starts with `BOTTEGA_MCP_` instead of `MEDIA_MCP_`, with the same ending and meaning. The
  server refuses to start while an old one is set, and names it.
- The image is `ghcr.io/drmeosch/bottega-mcp`, the commands are `python -m bottega_mcp ...`, and the metrics
  are `bottega_mcp_*`.
- The store folder in the image is `/var/cache/bottega-mcp`. Mount **the volume you already have** there (with
  the command above: `-v media-mcp-store:/var/cache/bottega-mcp`): it holds the results and the key that signs
  their links. The server refuses to start when a volume is still mounted at `/var/cache/media-mcp`.
- Outside the image the default store folder moved from `/var/tmp/media-mcp` to `/var/tmp/bottega-mcp`. If you
  never set it, move the old folder there, or set `BOTTEGA_MCP_STORE_DIR`: the server refuses to start while
  the old folder exists and no store folder is set.
- On Kubernetes, a Service still named `media-mcp` injects `MEDIA_MCP_` variables into the pods, which stop
  the start: rename the Service or set `enableServiceLinks: false`.
- Keep your database and its role, whatever their names. Stop the old server first.
- Open WebUI must reach the server under its new container name if you rename the container: change the URL of
  the tool server, and keep its ID.
- The admin pages ask you to sign in once more.

## Configuration

A `BOTTEGA_MCP_*` variable that is not in this table is named in a warning at startup.

| Variable | Default | Meaning |
|---|---|---|
| `BOTTEGA_MCP_GATEWAY_URL` | required | OpenAI-compatible base URL, including the version path, e.g. `http://litellm:4000/v1`. |
| `BOTTEGA_MCP_GATEWAY_API_KEY` | none | Key for the gateway, sent as `Authorization: Bearer`. |
| `BOTTEGA_MCP_GATEWAY_TIMEOUT_SECONDS` | `180` | Longest time one model call may take, from the request to the whole answer. (A video's start and each status check are such calls; `BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS` limits its download.) |
| `BOTTEGA_MCP_DEFAULT_MODEL` | required | Model for requests without a mask. |
| `BOTTEGA_MCP_QUALITY_MODEL` | default model | Model for `quality: high`. |
| `BOTTEGA_MCP_MASK_MODEL` | none | Mask-capable model for masked edits. Without it, masked edits are refused. |
| `BOTTEGA_MCP_MASK_FALLBACK_MODEL` | none | Fallback for masked edits. |
| `BOTTEGA_MCP_FALLBACK_MODEL` | none | Fallback for requests without a mask. |
| `BOTTEGA_MCP_VIDEO_MODEL` | none | Video model. The `generate_video` tool is offered only when this and `BOTTEGA_MCP_PUBLIC_URL` are set. |
| `BOTTEGA_MCP_VIDEO_FALLBACK_MODEL` | none | Fallback for videos. |
| `BOTTEGA_MCP_VIDEO_TIMEOUT_SECONDS` | `600` | Longest time one model may take for a video: start, wait and download. |
| `BOTTEGA_MCP_VIDEO_POLL_SECONDS` | `10` | How often a video job's status is checked. |
| `BOTTEGA_MCP_VIDEO_MAX_SECONDS` | `8` | Longest clip a caller may ask for (`seconds`). |
| `BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS` | none | Model for videos with a `last_frame`, and optionally a fallback, separated by a comma. Unset: the argument is not offered. |
| `BOTTEGA_MCP_VIDEO_REFERENCE_MODELS` | none | Model for videos with `reference_images`, and optionally a fallback, separated by a comma. Unset: the argument is not offered. |
| `BOTTEGA_MCP_VIDEO_MAX_REFERENCE_IMAGES` | `3` | Most `reference_images` in one video (Veo: 3). |
| `BOTTEGA_MCP_VIDEO_EXTEND_MODELS` | none | Models whose videos the gateway can extend, separated by commas. Unset: `extend_video` is not offered. |
| `BOTTEGA_MCP_VIDEO_REMIX_MODELS` | none | Models whose videos the gateway can remix, separated by commas. Unset: `remix_video` is not offered. |
| `BOTTEGA_MCP_OPENWEBUI_URL` | required | Open WebUI's internal base URL, used to check tokens and read files. |
| `BOTTEGA_MCP_OPENWEBUI_TIMEOUT_SECONDS` | `30` | Timeout of calls to Open WebUI. |
| `BOTTEGA_MCP_DATABASE_URL` | required | PostgreSQL URL, `postgresql://<role>:<password>@<host>:5432/<database>` (see "Database"). Keep it in your secret store. |
| `BOTTEGA_MCP_JOB_WAIT_SECONDS` | twice the longer of the video and gateway timeouts, plus 60 | How long a call waits for its job before it answers with the job id (see "Jobs"). `0` answers every call with a job id. |
| `BOTTEGA_MCP_MAX_RUNNING_JOBS_PER_USER` | `10` | How many jobs one user may have running at once, the admin's studio included. A call over it is refused before it loads or pays for anything. `0` means no limit. |
| `BOTTEGA_MCP_SHUTDOWN_GRACE_SECONDS` | `8` | At shutdown, how long calls that cannot be resumed may still run. Keep it below the container's stop grace period. |
| `BOTTEGA_MCP_STORE_DIR` | `/var/tmp/bottega-mcp` (the image: `/var/cache/bottega-mcp`) | Absolute path of the directory that holds the result files. |
| `BOTTEGA_MCP_STORE_TTL_SECONDS` | `604800` | How long results stay available (7 days); expired files are deleted. |
| `BOTTEGA_MCP_HISTORY_DAYS` | `0` | How many days the prompt of a result is kept after its file is gone, and what a job was asked (with its errors and notes) after it ended. The rows stay, so the statistics do not change. `0` keeps them for good. |
| `BOTTEGA_MCP_STORE_MAX_MB` | `0` | Optional disk limit of the result files; `0` means no fixed cap. The oldest results are deleted first when it is set. A video that is still downloading counts once it is complete. |
| `BOTTEGA_MCP_MAX_IMAGE_MB` | `20` | Largest input file or result image. When `BOTTEGA_MCP_STORE_MAX_MB` is nonzero, it must not exceed that cap. |
| `BOTTEGA_MCP_STORE_MIN_FREE_MB` | `5120` | Free-space reserve on the store volume; the oldest results are deleted first when a new result would cross it, but a result is never refused for it. `0` turns it off. |
| `BOTTEGA_MCP_MAX_INPUT_IMAGES` | `14` | Most input images in one call (image, references and mask image). |
| `BOTTEGA_MCP_MAX_VIDEO_MB` | `1024` | Largest result video; a download stops as soon as it passes this size. When `BOTTEGA_MCP_STORE_MAX_MB` is nonzero, it must not exceed that cap. |
| `BOTTEGA_MCP_PIN_MAX_MB` | half of the store's budget | How much the pinned results of all users may take together (see "Pins"); `0` or unset is the default: half of `BOTTEGA_MCP_STORE_MAX_MB` when it is set, else half of the room the store can use now (its results plus the free space, less `BOTTEGA_MCP_STORE_MIN_FREE_MB`). It always leaves the room of the largest new result: with a cap, a larger value is refused at startup; without one, it is lowered to that when a pin is checked. |
| `BOTTEGA_MCP_PREVIEW_MAX_SIDE` | `1024` | Results with a longer side get a preview of at most this size. |
| `BOTTEGA_MCP_PREVIEW_MAX_KB` | `700` | Results larger than this get a preview of at most this size. The largest accepted value is 700: a tool answer is one SSE event, Open WebUI rejects an event over 1 MiB, and base64 adds a third. A larger value is lowered to 700 with a warning at startup. |
| `BOTTEGA_MCP_PUBLIC_URL` | none | Address at which the user's browser reaches this server, for example a path or host name behind the same reverse proxy as Open WebUI. It does not need to be reachable from the internet. Enables download links to full images and videos, and the gallery; required for the video tools. |
| `BOTTEGA_MCP_GALLERY_LINK_DAYS` | `30` | How long a gallery link stays valid, in days (at least 1). Every `gallery_link` answer starts it anew. |
| `BOTTEGA_MCP_LINK_SIGNING_KEY` | a key kept in `BOTTEGA_MCP_STORE_DIR` | Secret (at least 32 characters) that signs download and gallery links. Without it, the server makes a random key the first time it needs one and keeps it in the store directory, so that links keep working after a restart. Changing it invalidates the links made before. |
| `BOTTEGA_MCP_TOKENS` | none | Service client tokens for the REST routes, `name:token,...` (see "Client tokens and roles"). |
| `BOTTEGA_MCP_USER_TOKENS` | none | Personal client tokens, each bound to an Open WebUI user id, `name:token:user,...`. |
| `BOTTEGA_MCP_ADMIN_TOKENS` | none | Admin client tokens, which reach every user's results and jobs, `name:token,...`. |
| `BOTTEGA_MCP_OPENWEBUI_JWT_SECRET` | none | Secret (at least 16 characters) of the `X-OpenWebUI-User-Jwt` header: Open WebUI's `FORWARD_USER_INFO_HEADER_JWT_SECRET`. |
| `BOTTEGA_MCP_ADMIN_USERNAME` | none | Username of the admin account of the admin pages (see "Admin pages"). Set it together with `BOTTEGA_MCP_ADMIN_PASSWORD_HASH`, or neither. |
| `BOTTEGA_MCP_ADMIN_PASSWORD_HASH` | none | Argon2id hash (PHC string) of the admin password, from `python -m bottega_mcp hash-password`. Keep it in your secret store. |
| `BOTTEGA_MCP_ADMIN_SESSION_HOURS` | `12` | How long an admin session lasts after its sign-in, in hours (at most `8760`). |
| `BOTTEGA_MCP_PORT` | `8000` | Listen port. |
| `BOTTEGA_MCP_LOG_LEVEL` | `INFO` | Log level. |

## Security notes

- **The server receives the user's Open WebUI token.** With auth type session, Open WebUI sends the
  user's own token to the tool server on every request: a JWT of type `session` for a chat in
  the browser, `subagent` for queued turns and sub-agent runs, or `automation` for automations. The
  server reads the user id from the token and checks the token with a call to Open WebUI's
  `GET /api/v1/users/{id}/info` (guarded by Open WebUI's `get_verified_user`). Open WebUI verifies the
  signature, expiry, token type and revocation, and refuses accounts that are still pending; the server
  then requires the answer to name the same user. Requests without a valid token, with a token of a
  pending account, or with an Open WebUI API key (`sk-...`) are refused (HTTP 401). While Open WebUI cannot be
  asked, a request is answered with HTTP 503. The token is used
  only to read that user's files from `BOTTEGA_MCP_OPENWEBUI_URL`. The server never sends the token
  anywhere else, never logs it and keeps no copy of it.
- **REST client tokens are bearer secrets.** Keep `BOTTEGA_MCP_TOKENS`, `BOTTEGA_MCP_USER_TOKENS`,
  `BOTTEGA_MCP_ADMIN_TOKENS` and `BOTTEGA_MCP_OPENWEBUI_JWT_SECRET` in your secret store. A service token
  together with the JWT secret can act for any user, and an admin token reaches every user's results and
  jobs (and can delete both), so give them only to the services and people that need them. Remove an entry
  and restart to revoke a token.
- **Keep the server on an internal network.** Its MCP endpoint should be reachable by Open WebUI only.
  If you set `BOTTEGA_MCP_PUBLIC_URL`, expose only `/images/` to your users' browsers through your reverse
  proxy (it serves the download links of both images and videos, with byte ranges so that browsers can
  seek in a video, the gallery under `/images/gallery/` and the admin pages under `/images/admin/`), never
  `/mcp`. That address does not need to
  be reachable from the internet. To reach the REST routes from elsewhere, for example while Open WebUI is
  down, route `/api/v1/tools/` (and, if wanted, `/openapi.json` and `/docs`) through the proxy too, over
  HTTPS: every call needs a client token.
- **Download links are bearer links.** Anyone with a link can download that image or video until it
  expires (at most `BOTTEGA_MCP_STORE_TTL_SECONDS`). Every video result carries one, since a video can only
  be watched through its link. Links are only made when `BOTTEGA_MCP_PUBLIC_URL` is set, and the chat
  model, which sees them, passes them on to the user.
- **Gallery links are personal bearer links.** Anyone with a user's gallery link can see, download, pin
  and delete that user's results, and no one else's, until the link expires (`BOTTEGA_MCP_GALLERY_LINK_DAYS`).
  Tell users not to share them. A user whose link got into the wrong hands ends all of their earlier links by
  asking the chat model for it (`gallery_link` with `end_earlier_links`); changing
  `BOTTEGA_MCP_LINK_SIGNING_KEY` (or the key file) ends every download and gallery link at once.
- **The admin account sees everything.** Its pages show, download, pin and delete every user's results,
  cancel and delete every user's jobs, and show every prompt. Its studio runs every media tool, so it
  spends gateway credit, and may use any user's result as an input. Use a long, unique password and keep its hash
  in your secret store; a new hash ends every session at once. Reach the pages over HTTPS only. Failed
  sign-ins are limited per client address, in memory (a restart clears the count): behind a reverse proxy,
  trust it with `FORWARDED_ALLOW_IPS`, or all users count as the proxy's address.
- **Scoping.** Handles and `last` only resolve for the user (and chat) that created them. Jobs and the
  result list are per user: `check_job`, `cancel_job`, `list_jobs`, `delete_jobs`, `list_results`,
  `pin_result`, `unpin_result`, `delete_result` and the gallery reach only the caller's own, except for an admin client
  token (see "Client tokens and roles").
- **What is kept, and for how long.** Images and videos are files in `BOTTEGA_MCP_STORE_DIR`, with the link
  signing key, all readable by the server's user only. They are bounded by the free-space reserve (and an
  optional size cap), kept on disk for the retention period (7 days by default), also across a restart,
  and deleted when they expire or are evicted; a result that expired while the server was stopped is
  deleted at the next startup. The database keeps a row per result (owner, chat,
  model, **prompt**, size, times, cost) and per tool call (its arguments, including the prompt, its state
  and error); the server never deletes these rows, except the jobs a user deletes with `delete_jobs`.
  Without `BOTTEGA_MCP_HISTORY_DAYS` the prompts in them are kept without an end date, apart from those of the
  results a user deletes; set it if your retention rules require an end. Protect the database and its backups
  like the chats themselves. No image or video data and no token is
  stored in the database. Anyone who can read the store directory can read the results and make download
  links, so keep its volume private to the server.
  Logs record the tool, model, outcome and duration, never prompts, images, videos, tokens or forwarded
  JWTs.
- **Gateway errors** are passed to the chat shortened, except authentication errors, which are not
  echoed because some gateways quote part of the key.

Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## Development

[`AGENTS.md`](AGENTS.md) has the map of the code and the rules it follows.

```sh
uv sync && . .venv/bin/activate
ruff check . && ruff format --check .
mypy
python -m pytest -n 6
```

[uv](https://docs.astral.sh/uv/) installs the dependencies as `uv.lock` pins them, with verified hashes.

The tests are offline: they run the server against a stub gateway and a stub Open WebUI
([`tests/stubs.py`](tests/stubs.py)) and never call a real model. The tests that need the database run
against a disposable PostgreSQL server named by `BOTTEGA_MCP_TEST_DATABASE_URL` (each test makes and drops a
schema of its own); without it they are skipped, except in CI, where they must run:

```sh
docker run -d --name bottega-mcp-test-db -e POSTGRES_PASSWORD=<password> -p 127.0.0.1:5432:5432 postgres:17
BOTTEGA_MCP_TEST_DATABASE_URL=postgresql://postgres:<password>@127.0.0.1:5432/postgres python -m pytest
```

The poster tests need `ffmpeg` on the `PATH` (they are skipped without it, except in CI).

The stubs can also be started on their own for a manual check: `python -m tests.stubs --openwebui-port 8081 --gateway-port 8082`.

To check a large video (1 GiB) end to end: start the stubs with `--video-mb <video-model>=1024` (the stub
gateway then makes that model's videos 1024 MB, streamed from a generator, never held in memory), run the
server against them with that model as `BOTTEGA_MCP_VIDEO_MODEL` and `BOTTEGA_MCP_MAX_VIDEO_MB` at least 1024,
generate a video, then stream its `/images/...` link whole and with a range near the end
(`curl -r <start>- -o /dev/null <link>`), watching the server's memory stay flat.

Dependencies are pinned with hashes in `uv.lock`. After changing `pyproject.toml`, run `uv lock`; CI checks that
both match. Dependabot proposes updates every week.

The container image is built on every push to `main`, for linux/amd64 and linux/arm64. It is started on both
before it is published to `ghcr.io/drmeosch/bottega-mcp` as `latest` and as the short commit sha.

To release a version: in a pull request, set it in `pyproject.toml` and `src/bottega_mcp/__init__.py`, run `uv lock`,
and turn "Unreleased" in [`CHANGELOG.md`](CHANGELOG.md) into `## <version>`. After the merge, push the tag
`v<version>` on that commit. The image already published for it then gets the tags `<version>` and
`<major>.<minor>`, and the changelog's section becomes the release notes.

## License

MIT
