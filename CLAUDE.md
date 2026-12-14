# pdf-downloader

A local MCP server, started by Claude Desktop over stdio: one URL in, one PDF out. All the code
is in `server.py`. `README.md` is the reference for behaviour.

## Commands

- Run the tests with `uv run pytest`. They use a mock server and a fake clock, never the
  internet, and take a few seconds.
- `uv` is not on the PATH in Git Bash. Use
  `C:\Users\User\AppData\Local\Programs\Python\Python312\Scripts\uv.exe`.
- The running server is the copy Claude Desktop started. A code change takes effect only after
  Claude Desktop is restarted; say so when handing work back.

## Design rules

The tool must never save the wrong file and must never look like a crawler to a site. A change
that makes more downloads succeed is not worth it if it weakens either.

- When a URL rewrite is in doubt, it does not apply and the URL is sent as given.
- Only HTTP redirects are followed. Do not read pages to find links, and do not follow a
  `Refresh` header, a `<meta>` refresh or a script. No browser, and no bot-detection
  workarounds beyond the fixed request headers.
- A refusal is respected: HTTP 403, 429, 503 or an active cooldown. Do not add retries, other
  URL forms or header changes to get past one. The only exception is the existing single try
  of the original URL after a rewritten URL fails.
- A wrapper link that carries the real URL in a query parameter is already handled by the
  generic embedded-URL unwrap. Add a site rule to `URL_REWRITES` only for a pattern that cannot
  be generalised, as TDK's cannot. Rules stay in code; there is no config file for them.
- The result fields are a contract with callers such as the `datasheet-fetch` skill. Add
  fields; do not rename one or change what it means.
- Ask before adding a dependency, or any network call other than the download itself.

## When behaviour changes

- Update `README.md` and the `download_pdf` docstring in the same change. The docstring is what
  the calling model reads.
- The existing tests are the specification. If a change needs an existing test edited, stop
  and explain why before editing it. New mock routes go in `tests/conftest.py`.

## Live checks

- Never inside pytest. Call `server.download_pdf` from Python with `PDF_ALLOWED_DIRS` set, and
  save into a `_test` subfolder of the target folder.
- Use the real `state.json`, so the rate limiter and cooldowns apply.
- One try per URL. If the status is not `saved`, report the full result and do not retry or
  try another form of the URL.

## Housekeeping

- The working tree uses CRLF line endings (`core.autocrlf=true`). Keep them when a script
  rewrites a file.
- `state.json` is runtime state and is git-ignored.
- Commit only when asked.
