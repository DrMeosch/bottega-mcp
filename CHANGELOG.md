# Changelog

What changes for the people who run or use the server. Each pull request adds its lines under "Unreleased".

## Unreleased

### Before you upgrade

- **Stop the old server before you start the new one.** A second server on the same database now waits 30
  seconds and then refuses to start (Kubernetes: `strategy: Recreate`).
- The database is migrated at the first start (migrations 0006 to 0008). Back it up first; an older version does
  not undo them.
- One user may have 10 jobs running at once. Set `MEDIA_MCP_MAX_RUNNING_JOBS_PER_USER` to change it (`0`: no
  limit).
- Answers no longer carry the gallery link, and `list_results` has no `gallery` field any more.

### Added

- `MEDIA_MCP_MAX_RUNNING_JOBS_PER_USER` limits the jobs one user can run at once.
- `retry_with_fallback` sends a request that a model refused for its content policy to the fallback model, after
  the user said yes. The studio has a button for it.
- `delete_result` deletes one of the user's results, also without a public URL.
- `gallery_link` can end all earlier gallery links of the user.
- `MEDIA_MCP_HISTORY_DAYS` clears old prompts.
- A warning at startup for `MEDIA_MCP_*` variables that are no settings.

### Changed

- A request that a model refuses for its content policy no longer goes to the fallback model by itself.
- Only `gallery_link` gives the gallery link.
- A running server stops, with a non-zero exit code, when another server has taken its database lock.
- Deleting a result deletes its prompt too.
- The spend includes failed and cancelled calls whose cost the gateway reported.

### Fixed

- A second server on the same database no longer fails the running jobs of the first. Its refusal to start is one
  line, without a traceback.
- A result whose record the database refuses at start-up no longer keeps its file after its retention period.
- The studio words a content policy refusal for the person who reads it.
- A short gateway outage no longer abandons a running video and pays for a second one.
- One record the database refuses no longer stops heartbeats, retention and new results.
- The cost of a video is kept when the server restarts while it is made.
- `last` finds the previous image after the newest one is deleted.
- Invalid text, unreadable images, failed input writes and an unreachable Open WebUI answer with the right error.
- `MEDIA_MCP_GATEWAY_TIMEOUT_SECONDS` limits the whole model call.

## 0.1.0

Every image published before there were versions: image and video tools, jobs in PostgreSQL, the gallery with
pins, the REST API, and the admin pages with the studio.
