# pdf-downloader

A local MCP server that downloads a PDF from a direct URL and saves it to a folder you choose
at call time. It is meant for datasheets, usually the `DatasheetUrl` returned by the DigiKey MCP.

One URL in, one file out. It makes plain HTTP requests only: no browser, no scraping, no
following links inside pages. It runs over stdio and is started by Claude Desktop; there is
nothing to start by hand.

## Tools

### `download_pdf(url, filename=None, folder=None, overwrite=False)`

| Argument | Meaning |
|---|---|
| `url` | Direct `http://` or `https://` link to the PDF, at most 2048 characters. |
| `filename` | Name to save as. Path parts, `..` and characters Windows does not allow are removed, and `.pdf` is added if missing. If omitted, the name comes from the `Content-Disposition` header, then the last segment of the URL, then `datasheet.pdf`. |
| `folder` | Absolute path of the target folder. See [Folder rules](#folder-rules). If omitted, `PDF_DEFAULT_DIR` is used. |
| `overwrite` | `False` by default. An existing file is replaced only when this is `True`. |

How a download runs:

1. The folder and file name are worked out. If the file already exists and `overwrite` is
   `False`, the call stops with `exists` and nothing is downloaded.
2. The URL is fetched, following up to 10 redirects. If a [URL rewrite](#url-rewrites)
   applies, the rewritten URL is fetched instead.
3. The first bytes must be `%PDF-`. If they are not, nothing is written to disk.
4. The body is streamed to `<name>.pdf.part` in the target folder, and the size limit is
   enforced while streaming.
5. The `.part` file is renamed to the final name.

The server never deletes or changes any file other than the `.part` file it created itself. If
a `<name>.pdf.part` is already there, it is left alone and the call returns `error`.

### `allowed_folders()`

Returns the configured roots, the default folder and whether it is usable, and the size and
time limits.

### `rate_status()`

Returns the state of the [rate limiter](#rate-limiting): for each site, the time of the last
request and any cooldown with the time left; the number of requests in the last minute and
hour; and the configured limits.

## Result format

Every call returns JSON with a `status` and a one-line `message`. Other fields appear when they
apply.

| `status` | Meaning | Extra fields |
|---|---|---|
| `saved` | The file was written. | `path`, `bytes`, `sha256`, `pages`, `final_url`, `http_status`, `content_type` |
| `exists` | The file is already there and was not replaced. Ask before calling again with `overwrite=True`. | `path`, `bytes`, `modified` |
| `not_pdf` | The server answered, but not with a PDF: a login page, a bot-challenge page or a broken link. | `http_status`, `content_type`, `final_url`, `response_headers`, and `page_title` or `text_snippet` (first 200 characters) |
| `http_error` | HTTP status outside 2xx. | `http_status`, `content_type`, `final_url`, `response_headers`, and `page_title` or `text_snippet` |
| `too_large` | Bigger than `PDF_MAX_MB`. | `bytes`, `final_url`, `http_status`, `content_type` |
| `refused` | Folder outside the allowed roots, or a URL that is not allowed. | |
| `throttled` | A rate limit was reached. No request was made. | `retry_after_s` |
| `cooldown` | The site refused a request recently and is being left alone. No request was made. | `retry_after_s`, `reason` (status code and page title of the refusal) |
| `error` | Anything else: timeout, DNS failure, too many redirects, file error. | |

`pages` is read with pypdf and is left out if the count cannot be read.

`response_headers` holds the `Server`, `Refresh` and `Content-Length` headers, each only if the
server sent it, and is left out if it sent none of them. They are a clue to what answered and
why, most useful when the body is empty and there is no page title. They are only reported: a
`Refresh` header is never followed. The list is `REPORTED_HEADERS` in `server.py`.

Every result also carries:

- `retry_after_s`: seconds to wait before trying again. It is set for `throttled` and
  `cooldown`, and for an `http_error` that has just put the site into cooldown. Otherwise
  `null`.
- `waited_s`: seconds this call waited to keep requests to one site apart. Usually `0`.
- `requested_url`: the URL exactly as it was given.
- `rewritten_url`: the URL that was tried first because a rewrite applied, or `null` when none
  did. It is set whether or not that try worked; `final_url` is the URL that answered.
- `rewrite_step`: which rewrite produced `rewritten_url`: `site_rule:<site>` for a
  [site rule](#site-rules), `embedded_url` for the
  [embedded-URL unwrap](#embedded-url-unwrap), or `null`.
- `attempts`: present only when the rewritten URL failed and the original was tried. It lists
  both tries in order, each with `url`, `step` (the `rewrite_step` value for the first try,
  `original` for the second), `status`, `http_status`, `content_type`, `final_url`,
  `response_headers` and `message`. The top-level fields then describe the try of the original
  URL.

A site that blocks automated clients shows up as `not_pdf` when it sends a challenge page with
HTTP 200, and as `http_error` when it sends 403. In both cases the page title is in the result,
for example `"Just a moment..."` or `"Access Denied"`.

## Environment variables

Set these in the `env` block of the Claude Desktop config entry.

| Variable | Default | Meaning |
|---|---|---|
| `PDF_ALLOWED_DIRS` | none | Semicolon-separated folders that saves are confined to, for example `D:\BLDC;D:\Phase-Patent;D:\diff-probe`. If it is unset, every save is refused. |
| `PDF_DEFAULT_DIR` | none | Folder used when a call gives no `folder`. It must be inside an allowed root. |
| `PDF_MAX_MB` | `50` | Largest download accepted, in MB. |
| `PDF_TIMEOUT_S` | `60` | Time limit in seconds for one try of a URL, including its redirects. It is also the limit for each connect and read. Time spent waiting for the rate limiter is not counted. |
| `PDF_HOST_INTERVAL_S` | `5` | Least time in seconds between the starts of two requests to the same site. |
| `PDF_MAX_PER_MIN` | `10` | Most requests per minute, all sites together. |
| `PDF_MAX_PER_HOUR` | `60` | Most requests per hour, all sites together. |
| `PDF_COOLDOWN_MIN` | `15` | Minutes a site is left alone after it answers 403, 429 or 503. |

A value that is not a positive number is ignored and the default is used.

## Folder rules

- Each call may name its own target folder, for example `D:\BLDC\datasheets` or
  `D:\diff-probe\datasheets`.
- The folder must be an absolute path. It is resolved first, so `..`, symlinks and junctions are
  followed, and the result must be inside one of the `PDF_ALLOWED_DIRS` roots. Otherwise the
  call returns `refused` and the message lists the allowed roots.
- A folder that does not exist yet is created, parents included, but only once there is a
  valid PDF to put in it.
- With no `folder`, `PDF_DEFAULT_DIR` is used and has to pass the same check.

## URL rewrites

Some datasheet links do not serve the PDF as given, while another form of the same link does.
A rewrite turns the one into the other before any request is made. It changes only the URL:
the headers and everything else about the request stay the same. A rewrite works on the text
of the URL alone. Nothing is read from a page to find a link, and the `%PDF-` check applies to
whatever comes back.

There are two kinds. Site rules are tried first; the embedded-URL unwrap is tried only when no
site rule matched. At most one rewrite is applied to a URL, once.

If the rewritten URL ends in `http_error`, `not_pdf` or `error`, the original URL is tried
once and the result lists both tries under `attempts`. So a call tries at most two URLs. Each
try has its own `PDF_TIMEOUT_S`, and the second try waits its turn like any other request to
that site.

### Site rules

`URL_REWRITES`, near the top of `server.py`, is a short list of explicit rules for sites whose
working form cannot be worked out in general.

| Site | From | To |
|---|---|---|
| TDK (`product.tdk.com`) | `/<locale>/system/files?file=<path>` | `/<locale>/system/files/<path>` |

- A rule applies only to its exact host, and only when the URL has exactly the expected shape.
  Any other URL is sent as given.
- For the TDK rule, `<path>` is URL-decoded once and kept below `/system/files/`. A `..`
  segment in it gets `refused`.
- To add a site, write a function that takes the split URL and returns the new URL, or `None`
  when it does not apply, and add a `RewriteRule` with a comment naming the site.

### Embedded-URL unwrap

Some links are wrappers that carry the real URL in a query parameter. The link DigiKey gives
for TI parts is one:

```
https://www.ti.com/general/docs/suppproductinfo.tsp?distId=10&gotoUrl=https%3A%2F%2Fwww.ti.com%2Flit%2Fgpn%2Ftps2552
```

A browser is sent on to the `gotoUrl` address. A plain HTTP client gets HTTP 200 with an empty
page and no redirect, so the result was `not_pdf`. The unwrap rule fetches
`https://www.ti.com/lit/gpn/tps2552` instead and never requests the wrapper. It needs no entry
per site.

A wrong guess here could save the wrong PDF, so the rule applies only when all of this holds,
and otherwise the URL is sent as given:

- Exactly one query parameter has a value that is, as a whole, an absolute `http` or `https`
  URL. With none, or with two or more, there is no rewrite. The parameter's name does not
  matter.
- The path of the link itself does not end in `.pdf`. A link that already names a PDF is
  never replaced by something in its query.
- The embedded URL is on the same host as the link (compared without case), or on a host
  listed in `UNWRAP_ALLOWED_HOSTS` in `server.py`, which is empty. A subdomain is a different
  host.
- The embedded URL passes the same checks as any URL given to the tool: no user name or
  password, at most 2048 characters. It must contain no spaces or backslashes.

The value is URL-decoded once, as any query string is, and its fragment is dropped. The result
is not unwrapped again, even if it is itself a wrapper.

## Rate limiting

The aim is that no site ever sees this server behave like a crawler. Every network request
counts as a request: the first one, each redirect hop, and the second try after a failed URL
rewrite.

1. **Spacing per site.** Two requests to the same host start at least `PDF_HOST_INTERVAL_S`
   apart. If the wait is 15 s or less, the server waits, logs it to stderr, and reports it in
   `waited_s`. If it would be longer, which only happens when the interval is set above 15,
   no request is made and the result is `throttled`.
2. **One at a time per site.** Requests to the same host never overlap. Different hosts may
   run at the same time.
3. **Overall caps.** At most `PDF_MAX_PER_MIN` requests per minute and `PDF_MAX_PER_HOUR` per
   hour across all sites. Over a cap, the result is `throttled` and `retry_after_s` says when
   the next request is allowed.
4. **Cooldown after a refusal.** When a host answers 403, 429 or 503, it is left alone for
   `PDF_COOLDOWN_MIN` minutes. Calls for that host return `cooldown` without touching the
   network. A `Retry-After` header that asks for longer is honoured, up to 24 hours.

The one exception to rule 4: when a rewritten URL is refused, the original URL is still tried
once in the same call, so the rewrite cannot make things worse. The host is in cooldown
afterwards either way.

Calls that never reach the network (`exists`, `refused`) do not count against any limit.

Several downloads from one site are therefore slow on purpose: about 5 s apart, and a URL that
redirects twice on the same host takes at least 10 s.

### State

Cooldowns and the last request time per site are kept in `state.json` next to `server.py`, so
restarting Claude Desktop does not clear them. The file is rewritten atomically after each
request. Entries older than 24 hours are ignored, and a missing or damaged file simply means
starting empty. The per-minute and per-hour counts live in memory only and start at zero after
a restart.

To clear a cooldown by hand, quit Claude Desktop and delete `state.json`. The state belongs to
one server process; two copies running at once would each keep their own counts.

## Network behaviour

Every request, including each one after a redirect, carries these headers:

```
User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36
Accept: application/pdf,text/html;q=0.9,*/*;q=0.8
Accept-Language: en-US,en;q=0.9
```

The User-Agent is the `USER_AGENT` constant at the top of `server.py`. There are no other
bot-detection workarounds. Only HTTP redirects (301, 302, 303, 307, 308) are followed. A
`Refresh` header, a `<meta>` refresh, a script or a link inside a page is not.

Safety rules:

- Only `http` and `https` URLs, with no user name or password in them.
- The host is resolved and the request is refused if any of its addresses is loopback, private,
  link-local, multicast or otherwise not a public address, for IPv4 and IPv6. This is checked
  for the first URL, again for every redirect target, and once more at the moment the
  connection is opened.
- Proxy settings, `.netrc` and other environment settings are ignored. Connections are direct.
- Downloaded content is treated as data. It is not opened or run; the only things read from it
  are the `%PDF-` header and the page count.
- No telemetry and no network calls other than the download itself.

## Claude Desktop config

Add this under `mcpServers` in `%APPDATA%\Claude\claude_desktop_config.json`, then restart
Claude Desktop:

```json
"pdf-downloader": {
  "command": "uv",
  "args": ["run", "--directory", "D:\\mcp-servers\\pdf-downloader", "server.py"],
  "env": {
    "PDF_ALLOWED_DIRS": "D:\\BLDC;D:\\Phase-Patent;D:\\diff-probe",
    "PDF_DEFAULT_DIR": "D:\\BLDC\\datasheets",
    "PDF_MAX_MB": "50",
    "PDF_TIMEOUT_S": "60"
  }
}
```

`"command": "uv"` works only if `uv` is on the PATH that Claude Desktop sees. If the server
fails to start, use the full path instead, as the `digikey` entry does:
`"C:\\Users\\User\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\uv.exe"`.

## Development

```
uv sync
uv run pytest
```

The tests use a mock HTTP server on `127.0.0.1` and never touch the internet. Time is faked,
so the rate-limit tests do not really wait, and each test gets its own `state.json` in a
temporary folder. The symlink test is skipped unless the account may create symlinks; the
junction test covers the same case on Windows.

`mcp` is pinned below 2.0 because 2.x renames `FastMCP` to `MCPServer`.

Logs go to stderr, which Claude Desktop writes to `%APPDATA%\Claude\logs\mcp-server-pdf-downloader.log`.
