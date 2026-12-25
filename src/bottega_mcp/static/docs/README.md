# Swagger UI for /docs

`/docs` renders `/openapi.json` with Swagger UI, served by bottega-mcp itself (no CDN), so that the page
works under a strict Content-Security-Policy and without access to the internet.

These files are copied unchanged from the npm package `swagger-ui-dist` 5.36.0
(integrity `sha512-Lt6/Kb0gXmLdiabLhvso4VdJP9V7qJWB0zh0gzeXUV3+CMOTzMmvpJRSXN7EAjfwixwmoi9ezDbLHiexC7lA9A==`),
Apache License 2.0 (`LICENSE`, `NOTICE`; the licenses of the code bundled into it are in
`swagger-ui-bundle.js.LICENSE.txt`):

- `swagger-ui-bundle.js`
- `swagger-ui-bundle.js.LICENSE.txt`
- `swagger-ui.css`
- `LICENSE`
- `NOTICE`

`docs.js` is bottega-mcp's own: it starts Swagger UI on `openapi.json`. To update Swagger UI, replace the
copied files with those of a newer `swagger-ui-dist` release and update the version and integrity above.
