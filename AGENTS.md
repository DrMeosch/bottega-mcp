# Working on bottega-mcp

Rules for coding agents, and for people. What the server does and every setting are in the [README](README.md).

## Set up and check

```sh
uv sync && . .venv/bin/activate
docker run -d --name bottega-mcp-test-db -e POSTGRES_PASSWORD=test -p 127.0.0.1:5432:5432 postgres:17
export CI=1 BOTTEGA_MCP_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5432/postgres

ruff check . && ruff format --check .
mypy
python -m pytest -n 6                     # everything, about 90 seconds
python -m pytest tests/test_jobs.py -k cancel   # while you work
```

**Always set both variables.** Without the database two thirds of the tests are skipped, and the run still looks
green. With `CI=1` a missing database or `ffmpeg` is a failure. A result with more than a skip or two proves
nothing.

## Where things are

| Module (`src/bottega_mcp/`) | Holds |
|---|---|
| `tools.py` | Every tool, defined once; MCP, REST and OpenAPI all come from it. Text the chat model reads |
| `service.py` | What a tool call does: checks, inputs, model calls, the answer |
| `routing.py` | Which model a request goes to, and its fallback |
| `gateway.py` | The HTTP client of the model gateway |
| `jobs.py` | Jobs: running, waiting, heartbeats, resuming after a restart, spend of calls without a result |
| `store.py` | Result files and their rows, expiry, eviction, pins |
| `images.py`, `videos.py`, `posters.py` | Pillow work, video types, poster frames with ffmpeg |
| `links.py` | Signed download and gallery links |
| `rest.py`, `access.py` | REST routes and OpenAPI; client tokens and the forwarded user |
| `openwebui.py` | Checking a user's token and reading their files |
| `pages.py` | HTML parts, style and headers that all web pages share |
| `gallery.py`, `admin.py`, `admin_auth.py`, `studio.py`, `uploads.py` | The web pages, their sign-in and forms |
| `db.py`, `migrations/` | Connections, the one-server lock, migrations |
| `config.py`, `app.py` | Settings; how everything is put together, and the maintenance loop |

## Rules

- **Money.** A start at the gateway is billed. Never send one twice for the same model, and never give up on a
  video that may still finish. When the first model refuses a request for its content policy, only the user
  decides whether another model gets it.
- **Errors** for a caller are `ToolFailure(message, kind)`. The kind decides the HTTP status (`errors.py`), and the
  message is shown to the user, so it holds no path, token or stack trace.
- **Private data.** Never log prompts, tokens, links or image bytes. Never store tokens or image bytes in the
  database.
- **Scope.** Every read or change of a result or job names its owner. Another user's item answers exactly like one
  that does not exist.
- **Event loop.** Pillow, hashing and large files go to a worker thread. The store's index is changed only on the
  event loop, and never relied on across an `await` without looking again.
- **One bad row stops nothing.** Writes that wait for the database are tried one by one.
- **Web pages** carry no script (the studio has its one file), and every stored text goes through `esc()`.
- **Private names** (`_name`) stay in their module; a test checks it.

## What changes together

- A setting: `config.py`, the README's table, `examples/bottega-mcp.env`, `tests/test_config.py`.
- A tool or argument: `tools.py`, its skill in `skills/`, the README's table of tools.
- The database: a new file in `migrations/` with the next free number. Never edit one that is on `main`; when
  another branch took your number, take the next one.
- Dependencies: `pyproject.toml`, then `uv lock`.
- Anything a user or operator notices: a line in `CHANGELOG.md` under "Unreleased".

## Tests

- They are offline. `tests/stubs.py` plays the gateway and Open WebUI; `Behaviour(...)` makes a model fail, wait, cost
  something or refuse. The `stack` fixture is a real server against them.
- Write the failing test first, and see it fail for the right reason.
- Every warning is an error. An HTTP client that is not closed fails the run, often in the test after it: use
  `stack.client()`, or close it.
- Wait for a state (`eventually(...)`), not for a time. A job's end is answered before its row is written: read the
  row with `ended_row(...)`.

## Pull requests

One issue, one branch. The title is a conventional commit (`fix(bottega_mcp): ...`), the text follows the template.
When the code disagrees with the issue, stop and say so there. Report a vulnerability privately
([SECURITY.md](SECURITY.md)), never in an issue or a pull request.
