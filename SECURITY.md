# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's private vulnerability reporting:
open the repository's **Security** tab and choose **Report a vulnerability**.
Do not open a public issue for a security problem.

Please include what is affected, how to reproduce it, and the impact you expect.
You will get an answer as soon as possible; fixes are released as a new container image.

## Supported versions

Only the latest image (`ghcr.io/drmeosch/bottega-mcp:latest`) receives fixes.

## Security model in short

- The server receives the user's Open WebUI token with every request (tool server auth type
  `session`): a session, sub-agent or automation token. It checks the token against Open WebUI, uses
  it only to read that user's files from Open WebUI, never sends it anywhere else and never logs it.
- It must run on an internal network next to Open WebUI, not exposed to the internet.
- The optional admin pages (`/images/admin/`) are protected by one admin account whose password is
  configured only as an Argon2id hash, with sessions in the database, `__Host-` cookies, form tokens,
  cross-site checks and a limit on failed sign-ins per client address. That account sees and manages
  every user's results and jobs, and its studio (`/images/admin/studio/`) runs every media tool for it.
  The studio's pages are the only pages that load a script: one file served by the server itself, under
  a policy of `script-src 'self'` without inline scripts, `eval` or requests of its own. Its uploads are
  read while they stream, within the configured size and count limits, and checked for the session, the
  same site and the form token before any file is read.
- Images and videos are kept as owner-only files in the store directory, per user (and per chat), for a
  limited time, also across a restart, and are deleted when they expire.

See the README's security notes for details.
