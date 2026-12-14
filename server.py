"""pdf-downloader: a local MCP server that saves a PDF from a direct URL.

One URL in, one file out. Plain HTTP only: no browser, no scraping, no link
crawling. Saves are confined to the folders listed in PDF_ALLOWED_DIRS.

Transport is stdio (launched by Claude Desktop), so stdout belongs to the MCP
protocol and all logging goes to stderr.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.message
import email.utils
import hashlib
import html
import ipaddress
import json
import logging
import math
import os
import re
import socket
import ssl
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlsplit, urlunsplit

import httpcore
import httpx
from mcp.server.fastmcp import FastMCP

# --------------------------------------------------------------------------
# Request headers. Update the User-Agent here when it gets stale.
# --------------------------------------------------------------------------
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

class Refused(Exception):
    """A request this server will not carry out as a matter of policy."""


# --------------------------------------------------------------------------
# URL rewrites. Applied once to the requested URL, before any request is made.
# If the rewritten URL fails, the original URL is tried once.
#
# Site rules come first. A generic rule for wrapper links (see "Embedded-URL
# unwrap" below) is tried only when no site rule matched.
#
# To add a site: write a function that takes the split URL and returns the new
# URL (or None when it is not a URL the rule handles), then add a RewriteRule
# to URL_REWRITES with a comment naming the site.
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class RewriteRule:
    site: str
    host: str  # exact host name, lower case
    rewrite: Callable[[SplitResult], str | None]


def _file_query_to_path(parts: SplitResult) -> str | None:
    """<prefix>/system/files?file=<path>  ->  <prefix>/system/files/<path>"""
    if not parts.path.endswith("/system/files"):
        return None
    if not parts.query.startswith("file=") or "&" in parts.query:
        return None
    path = unquote(parts.query[len("file="):]).lstrip("/")  # decoded once, kept relative
    if not path:
        return None
    if ".." in path.replace("\\", "/").split("/"):
        raise Refused('The "file=" part of the URL contains a ".." segment.')
    return urlunsplit((parts.scheme, parts.netloc, f"{parts.path}/{quote(path, safe='/')}", "", ""))


URL_REWRITES: list[RewriteRule] = [
    # TDK (product.tdk.com): "/<locale>/system/files?file=<path>" answers HTTP 403
    # "Access Denied", while the direct file path "/<locale>/system/files/<path>",
    # which a browser is redirected to, is served normally.
    RewriteRule(site="TDK", host="product.tdk.com", rewrite=_file_query_to_path),
]


# --------------------------------------------------------------------------
# Embedded-URL unwrap: one generic rewrite for wrapper links that carry the real
# URL in a query parameter. The case that prompted it is the TI link DigiKey
# hands out,
#   https://www.ti.com/general/docs/suppproductinfo.tsp?distId=10&gotoUrl=<encoded URL>
# which answers a plain HTTP client with HTTP 200 and an empty page, so there is
# no redirect to follow.
#
# It is tried only when no site rule above matched, it is applied once, and when
# in doubt it does not apply: a wrong guess could save the wrong PDF.
# --------------------------------------------------------------------------
# Hosts an embedded URL may point to besides the wrapper's own host. Lower case.
UNWRAP_ALLOWED_HOSTS: frozenset[str] = frozenset()
EMBEDDED_URL_STEP = "embedded_url"
_ABSOLUTE_HTTP = re.compile(r"https?://", re.IGNORECASE)


def _unwrap_embedded_url(parts: SplitResult) -> str | None:
    """<wrapper>?...&<name>=<absolute http(s) URL>  ->  that URL, or None."""
    if parts.scheme.lower() not in ("http", "https") or not parts.query:
        return None
    if parts.path.lower().endswith(".pdf"):
        return None  # a link that already names a PDF is sent as given
    # parse_qsl URL-decodes each value once; the result is never decoded again.
    values = [value for _, value in parse_qsl(parts.query, keep_blank_values=True)]
    found = [value for value in values if _ABSOLUTE_HTTP.match(value)]
    if len(found) != 1:
        return None  # none, or several with no way to tell which one is the target
    inner = found[0].split("#", 1)[0]  # a fragment is dropped
    if any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in inner):
        return None  # a URL followed by other text, or one that needs guessing
    try:
        host, _ = _check_url_syntax(inner)
    except Refused:
        return None
    host = host.lower()
    if host != (parts.hostname or "").lower() and host not in UNWRAP_ALLOWED_HOSTS:
        return None
    return inner


def find_rewrite(url: str) -> tuple[str, str] | None:
    """Return (rewritten URL, step name) if a rewrite applies, else None. May raise Refused.

    The step name is "site_rule:<site>" for a rule in URL_REWRITES, or "embedded_url".
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    for rule in URL_REWRITES:
        if host == rule.host:
            rewritten = rule.rewrite(parts)
            if rewritten and rewritten != url:
                return rewritten, f"site_rule:{rule.site}"
    unwrapped = _unwrap_embedded_url(parts)
    if unwrapped and unwrapped != url:
        return unwrapped, EMBEDDED_URL_STEP
    return None


def rewrite_url(url: str) -> str | None:
    """Return the rewritten URL if a rewrite applies, else None. May raise Refused."""
    found = find_rewrite(url)
    return found[0] if found else None


DEFAULT_MAX_MB = 50.0
DEFAULT_TIMEOUT_S = 60.0
MAX_URL_LENGTH = 2048
MAX_REDIRECTS = 10
PDF_MAGIC = b"%PDF-"
CHUNK_SIZE = 64 * 1024
SNIFF_BYTES = 64 * 1024  # how much of a non-PDF body is read to describe it
SNIPPET_CHARS = 200
# Response headers copied into a not_pdf or http_error result, when the server sent them.
# They often say what answered (a CDN or firewall) and whether a redirect was meant.
REPORTED_HEADERS = ("Server", "Refresh", "Content-Length")
MAX_STEM_CHARS = 150
FALLBACK_NAME = "datasheet.pdf"
PAGE_COUNT_TIMEOUT_S = 10.0

# Rate limiting (see the "Rate limiting" section below).
DEFAULT_HOST_INTERVAL_S = 5.0  # between the starts of two requests to one host
DEFAULT_MAX_PER_MIN = 10  # requests per minute, all hosts together
DEFAULT_MAX_PER_HOUR = 60  # requests per hour, all hosts together
DEFAULT_COOLDOWN_MIN = 15.0  # back-off after a host refuses a request
MAX_SPACING_WAIT_S = 15.0  # longest wait that is slept; beyond it the call is "throttled"
COOLDOWN_STATUSES = (403, 429, 503)
STATE_MAX_AGE_S = 24 * 3600  # state.json entries older than this are ignored
STATE_PATH = Path(__file__).resolve().parent / "state.json"

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pdf-downloader")

mcp = FastMCP("pdf-downloader")


# --------------------------------------------------------------------------
# Configuration (read from the environment on every call)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Config:
    allowed_roots: tuple[Path, ...]
    default_dir: str | None
    max_mb: float
    timeout_s: float
    host_interval_s: float
    max_per_min: int
    max_per_hour: int
    cooldown_min: float

    @property
    def max_bytes(self) -> int:
        return int(self.max_mb * 1024 * 1024)

    def roots_text(self) -> str:
        return "; ".join(str(r) for r in self.allowed_roots) or "(none)"


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value <= 0:
        log.warning("%s=%r is not a positive number; using %s", name, raw, default)
        return default
    return value


def load_config() -> Config:
    roots: list[Path] = []
    for item in os.environ.get("PDF_ALLOWED_DIRS", "").split(";"):
        item = item.strip().strip('"')
        if not item:
            continue
        path = Path(item)
        if not path.is_absolute():
            log.warning("PDF_ALLOWED_DIRS entry %r is not an absolute path; ignored", item)
            continue
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("PDF_ALLOWED_DIRS entry %r cannot be resolved (%s); ignored", item, exc)
            continue
        if resolved not in roots:
            roots.append(resolved)
    default_dir = os.environ.get("PDF_DEFAULT_DIR", "").strip().strip('"') or None
    return Config(
        allowed_roots=tuple(roots),
        default_dir=default_dir,
        max_mb=_env_number("PDF_MAX_MB", DEFAULT_MAX_MB),
        timeout_s=_env_number("PDF_TIMEOUT_S", DEFAULT_TIMEOUT_S),
        host_interval_s=_env_number("PDF_HOST_INTERVAL_S", DEFAULT_HOST_INTERVAL_S),
        max_per_min=max(1, int(_env_number("PDF_MAX_PER_MIN", DEFAULT_MAX_PER_MIN))),
        max_per_hour=max(1, int(_env_number("PDF_MAX_PER_HOUR", DEFAULT_MAX_PER_HOUR))),
        cooldown_min=_env_number("PDF_COOLDOWN_MIN", DEFAULT_COOLDOWN_MIN),
    )


# --------------------------------------------------------------------------
# Folder selection
# --------------------------------------------------------------------------
def _inside_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def resolve_folder(folder: str | None, cfg: Config) -> Path:
    """Return the resolved target folder, or raise Refused. Creates nothing."""
    if not cfg.allowed_roots:
        raise Refused(
            "PDF_ALLOWED_DIRS is not set, so nothing can be saved. Set it "
            "(semicolon-separated folders) in this server's env in claude_desktop_config.json."
        )
    if folder is None or not folder.strip():
        if not cfg.default_dir:
            raise Refused(
                "No folder was given and PDF_DEFAULT_DIR is not set. "
                f"Pass a folder inside an allowed root: {cfg.roots_text()}"
            )
        raw, label = cfg.default_dir, "PDF_DEFAULT_DIR"
    else:
        raw, label = folder.strip().strip('"'), "Folder"

    path = Path(raw)
    if not path.is_absolute():
        raise Refused(
            f"{label} {raw!r} is not an absolute path. Allowed roots: {cfg.roots_text()}"
        )
    try:
        # resolve() follows symlinks and junctions and collapses "..".
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise Refused(f"{label} {raw!r} cannot be resolved ({exc}).") from exc
    if not _inside_roots(resolved, cfg.allowed_roots):
        raise Refused(
            f"{label} {str(resolved)!r} is outside the allowed roots. "
            f"Allowed roots: {cfg.roots_text()}"
        )
    if resolved.exists() and not resolved.is_dir():
        raise Refused(f"{label} {str(resolved)!r} exists but is not a folder.")
    return resolved


def _ensure_folder(folder: Path, cfg: Config) -> None:
    """Create the folder (and parents), then confirm it still resolves inside a root."""
    folder.mkdir(parents=True, exist_ok=True)
    if not _inside_roots(folder.resolve(), cfg.allowed_roots):
        raise Refused(
            f"Folder {str(folder)!r} no longer resolves inside the allowed roots: {cfg.roots_text()}"
        )


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _clean_stem(name: str | None) -> str | None:
    """Reduce a candidate name to a safe file stem (no extension), or None."""
    if not name:
        return None
    # Keep only the last path component, so no separators and no "..".
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[ \t\r\n\f\v]+", " ", name)  # tabs and newlines become a space
    name = _ILLEGAL_CHARS.sub("", name)
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = name.strip(" .")
    if not name:
        return None
    if name.split(".")[0].strip().upper() in _RESERVED_NAMES:
        name = "_" + name
    return name[:MAX_STEM_CHARS].rstrip(" .") or None


def sanitize_filename(name: str | None) -> str:
    """Safe file name that always ends in .pdf."""
    stem = _clean_stem(name)
    return f"{stem}.pdf" if stem else FALLBACK_NAME


def _name_from_content_disposition(value: str | None) -> str | None:
    if not value:
        return None
    try:
        msg = email.message.Message()
        msg["Content-Disposition"] = value
        name = msg.get_filename()
    except Exception:
        return None
    return name if isinstance(name, str) else None


def _name_from_url(url: str) -> str | None:
    segment = urlsplit(url).path.rsplit("/", 1)[-1]
    return unquote(segment) or None


def choose_filename(content_disposition: str | None, final_url: str) -> str:
    """Content-Disposition, then the last URL segment, then datasheet.pdf."""
    for candidate in (_name_from_content_disposition(content_disposition), _name_from_url(final_url)):
        stem = _clean_stem(candidate)
        if stem:
            return f"{stem}.pdf"
    return FALLBACK_NAME


# --------------------------------------------------------------------------
# SSRF guard
# --------------------------------------------------------------------------
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _is_blocked_ip(ip_text: str) -> bool:
    """True for loopback, private, link-local, multicast and other non-public addresses."""
    try:
        ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return True
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        # Also judge any IPv4 address carried inside the IPv6 one.
        if ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            candidates.append(ip.sixtofour)
        if ip.teredo is not None:
            candidates.extend(ip.teredo)
        if ip in _NAT64_PREFIX:
            candidates.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return any(
        c.is_loopback
        or c.is_private
        or c.is_link_local
        or c.is_multicast
        or c.is_unspecified
        or c.is_reserved
        or not c.is_global
        for c in candidates
    )


async def _resolve_public(host: str, port: int) -> list[str]:
    """Resolve host and return its addresses; raise Refused if any is not public."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise socket.gaierror(f"no addresses found for {host}")
    blocked = [a for a in addresses if _is_blocked_ip(a)]
    if blocked:
        raise Refused(
            f"Host {host!r} resolves to a non-public address ({blocked[0]}); "
            "loopback, private, link-local and multicast addresses are refused."
        )
    return addresses


def _check_url_syntax(url: str) -> tuple[str, int]:
    """Check a URL without touching the network; return (host, port). Raises Refused."""
    if len(url) > MAX_URL_LENGTH:
        raise Refused(f"URL is longer than {MAX_URL_LENGTH} characters.")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise Refused(f"URL is not valid ({exc}).") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise Refused(f"Only http and https URLs are allowed (got {parts.scheme or 'no scheme'!r}).")
    if not host:
        raise Refused("URL has no host.")
    if parts.username is not None or parts.password is not None:
        raise Refused("URLs containing a username or password are not allowed.")
    return host, port or (443 if parts.scheme.lower() == "https" else 80)


async def _check_url(url: str) -> None:
    """Validate a URL (the first one and every redirect target). Raises Refused."""
    host, port = _check_url_syntax(url)
    await _resolve_public(host, port)


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Network backend that vets the resolved address at connect time.

    The socket is opened to an address that has just passed the SSRF check, so a
    DNS answer that changes between the check and the connection cannot slip
    through. TLS still uses the host name from the URL.
    """

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = await _resolve_public(host, port)
        except socket.gaierror as exc:
            raise httpcore.ConnectError(f"cannot resolve {host}: {exc}") from exc
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError(f"cannot connect to {host}")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("unix sockets are not supported")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_ssl_context: ssl.SSLContext | None = None


def _get_ssl_context() -> ssl.SSLContext:
    """The TLS context (certificate checks on), built once and reused."""
    global _ssl_context
    if _ssl_context is None:
        _ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
    return _ssl_context


class _GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx transport whose connections all go through _GuardedBackend."""

    def __init__(self) -> None:
        super().__init__(verify=_get_ssl_context(), trust_env=False)
        if not isinstance(getattr(self, "_pool", None), httpcore.AsyncConnectionPool):
            raise RuntimeError("httpx internals changed: cannot install the SSRF guard")
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=_get_ssl_context(),
            max_connections=10,
            max_keepalive_connections=5,
            http1=True,
            http2=False,
            network_backend=_GuardedBackend(),
        )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _result(status: str, message: str, **fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status}
    out.update({k: v for k, v in fields.items() if v is not None})
    out["message"] = message
    return out


def _squash(text: str) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return re.sub(r"\s+", " ", text).strip()


def describe_body(data: bytes, encoding: str | None) -> tuple[str | None, str | None]:
    """Return (html_title, text_snippet) for a body that is not a PDF."""
    try:
        text = data.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if match:
        title = _squash(html.unescape(match.group(1)))[:SNIPPET_CHARS]
        if title:
            return title, None
    body = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", text)
    body = re.sub(r"(?s)<[^>]*>", " ", body)
    snippet = _squash(html.unescape(body))[:SNIPPET_CHARS]
    return None, snippet or None


def _reported_headers(response: httpx.Response) -> dict[str, str] | None:
    """The REPORTED_HEADERS the server sent, each as one short line; None if it sent none."""
    out: dict[str, str] = {}
    for name in REPORTED_HEADERS:
        value = _squash(response.headers.get(name) or "")[:SNIPPET_CHARS]
        if value:
            out[name] = value
    return out or None


def _body_note(title: str | None, snippet: str | None) -> str:
    if title:
        return f'page title "{title}"'
    if snippet:
        return f'starts with "{snippet}"'
    return "empty body"


def _existing_file_result(path: Path) -> dict[str, Any]:
    stat = path.stat()
    modified = datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds")
    return _result(
        "exists",
        f"{path.name} already exists ({stat.st_size:,} bytes, modified {modified}); nothing was "
        "downloaded. Ask the user before replacing it, then call again with overwrite=True.",
        path=str(path),
        bytes=stat.st_size,
        modified=modified,
    )


def _rename_no_replace(src: Path, dst: Path) -> None:
    """Move src to dst, failing with FileExistsError if dst already exists."""
    if os.name == "nt":
        os.rename(src, dst)  # Windows refuses to rename onto an existing file
    else:
        os.link(src, dst)  # fails if dst exists; os.rename would silently replace
        os.unlink(src)


def _count_pages(path: Path) -> int | None:
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    except Exception:
        return None


async def _page_count(path: Path) -> int | None:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_count_pages, path), PAGE_COUNT_TIMEOUT_S)
    except Exception:
        return None


# --------------------------------------------------------------------------
# Rate limiting
#
# 1. At least PDF_HOST_INTERVAL_S between the starts of two requests to one host.
# 2. One request at a time per host; different hosts may run side by side.
# 3. At most PDF_MAX_PER_MIN and PDF_MAX_PER_HOUR requests in total.
# 4. A host that answers 403, 429 or 503 is left alone for PDF_COOLDOWN_MIN.
# Every network request counts: redirect hops and the rewrite fallback too.
# --------------------------------------------------------------------------
def _now() -> float:
    """Wall-clock time in seconds. The tests replace this with a fake clock."""
    return time.time()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class Throttled(Exception):
    """A request the rate limiter will not let out right now."""

    def __init__(self, status: str, message: str, retry_after_s: int, reason: str | None = None):
        super().__init__(message)
        self.status = status  # "throttled" or "cooldown"
        self.message = message
        self.retry_after_s = retry_after_s
        self.reason = reason


@dataclass
class _Call:
    """Running totals for one download_pdf call."""

    waited_s: float = 0.0
    cooled_hosts: set[str] = field(default_factory=set)  # hosts this call put in cooldown


def _whole_seconds(seconds: float) -> int:
    return max(1, math.ceil(seconds))


def _duration(seconds: float) -> str:
    total = _whole_seconds(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else "", f"{secs} s" if secs else ""]
    return " ".join(p for p in parts if p)


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _rate_key(host: str) -> str:
    return host.lower().rstrip(".")


def _parse_retry_after(value: str | None, now: float) -> float | None:
    """Seconds asked for by a Retry-After header (a number or an HTTP date), or None."""
    if not value:
        return None
    value = value.strip()
    try:
        if value.isdigit():
            seconds = float(value)
        else:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - now
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if seconds > 0 else None


class RateLimiter:
    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.last_request: dict[str, float] = {}  # host -> start time of its last request
        self.cooldowns: dict[str, dict[str, Any]] = {}  # host -> {"until", "since", "reason"}
        self.recent: deque[float] = deque()  # start times in the last hour, all hosts; memory only
        self._locks: dict[str, asyncio.Lock] = {}
        self._load()

    # ---- state.json: cooldowns and last-request times survive a restart ----
    def _load(self) -> None:
        try:
            hosts = json.loads(self.state_path.read_text(encoding="utf-8"))["hosts"]
            if not isinstance(hosts, dict):
                raise ValueError("'hosts' is not an object")
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("ignoring unreadable %s (%s); starting with empty state", self.state_path, exc)
            return
        now = _now()
        oldest = now - STATE_MAX_AGE_S
        for host, entry in hosts.items():
            if not isinstance(entry, dict):
                continue
            last = entry.get("last_request")
            if _is_number(last) and oldest <= last <= now:
                self.last_request[host] = float(last)
            cooldown = entry.get("cooldown")
            if isinstance(cooldown, dict):
                until, since = cooldown.get("until"), cooldown.get("since")
                if _is_number(until) and _is_number(since) and oldest <= since <= now < until:
                    self.cooldowns[host] = {
                        "until": float(until),
                        "since": float(since),
                        "reason": str(cooldown.get("reason") or "")[:300],
                    }

    def _prune(self) -> None:
        now = _now()
        for host in [h for h, last in self.last_request.items() if last < now - STATE_MAX_AGE_S]:
            del self.last_request[host]
        for host in [h for h, c in self.cooldowns.items() if c["until"] <= now]:
            del self.cooldowns[host]
        while self.recent and self.recent[0] <= now - 3600:
            self.recent.popleft()

    def _save(self) -> None:
        self._prune()
        hosts: dict[str, dict[str, Any]] = {}
        for host, last in self.last_request.items():
            hosts.setdefault(host, {})["last_request"] = last
        for host, cooldown in self.cooldowns.items():
            hosts.setdefault(host, {})["cooldown"] = cooldown
        temp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            temp.write_text(json.dumps({"version": 1, "hosts": hosts}, indent=2), encoding="utf-8")
            os.replace(temp, self.state_path)  # atomic: readers see the old file or the new one
        except OSError as exc:
            log.warning("could not write %s: %s", self.state_path, exc)

    # ---- checks ----
    def cooldown_left(self, host: str) -> tuple[float, dict[str, Any]] | None:
        cooldown = self.cooldowns.get(host)
        if cooldown is None:
            return None
        left = cooldown["until"] - _now()
        if left <= 0:
            del self.cooldowns[host]
            return None
        return left, cooldown

    def _raise_if_cooling(self, host: str) -> None:
        state = self.cooldown_left(host)
        if state is not None:
            left, cooldown = state
            raise Throttled(
                "cooldown",
                f"{host} is in cooldown for another {_duration(left)} after answering "
                f"{cooldown['reason']}; no request was made.",
                _whole_seconds(left),
                cooldown["reason"],
            )

    def _raise_if_over_caps(self, cfg: Config) -> None:
        self._prune()
        now = _now()
        waits: list[tuple[float, str]] = []
        last_minute = [t for t in self.recent if t > now - 60]
        if len(last_minute) >= cfg.max_per_min:
            waits.append((last_minute[-cfg.max_per_min] + 60 - now, f"{cfg.max_per_min} requests per minute"))
        if len(self.recent) >= cfg.max_per_hour:
            waits.append((self.recent[-cfg.max_per_hour] + 3600 - now, f"{cfg.max_per_hour} requests per hour"))
        if waits:
            wait, limit = max(waits)
            raise Throttled(
                "throttled",
                f"The limit of {limit} (all sites together) has been reached; no request was "
                f"made. Try again in {_duration(wait)}.",
                _whole_seconds(wait),
            )

    # ---- the gate every network request goes through ----
    async def acquire(
        self, host: str, cfg: Config, call: _Call, ignore_cooldown: bool = False
    ) -> asyncio.Lock:
        """Wait for this host's turn. Returns the host's lock, held; release it after the request.

        Raises Throttled instead when the request must not be made now.
        """
        if not ignore_cooldown:
            self._raise_if_cooling(host)
        self._raise_if_over_caps(cfg)
        lock = self._locks.setdefault(host, asyncio.Lock())
        await lock.acquire()  # one request at a time per host
        try:
            if not ignore_cooldown:
                self._raise_if_cooling(host)  # may have started while we queued
            self._raise_if_over_caps(cfg)
            last = self.last_request.get(host)
            if last is not None:
                wait = min(last + cfg.host_interval_s - _now(), cfg.host_interval_s)
                if wait > MAX_SPACING_WAIT_S:
                    raise Throttled(
                        "throttled",
                        f"The next request to {host} is not due for another {_duration(wait)} "
                        f"({cfg.host_interval_s:g} s between requests to one site); no request was made.",
                        _whole_seconds(wait),
                    )
                if wait > 0:
                    log.info("waiting %.1f s before the next request to %s", wait, host)
                    await _sleep(wait)
                    call.waited_s += wait
        except BaseException:
            lock.release()
            raise
        return lock

    def record(self, host: str, cfg: Config) -> None:
        """Count a request that is about to be sent."""
        self._raise_if_over_caps(cfg)  # other hosts may have used the last slots meanwhile
        now = _now()
        self.last_request[host] = now
        self.recent.append(now)
        self._save()

    def start_cooldown(
        self, host: str, cfg: Config, http_status: int, title: str | None, retry_after: str | None
    ) -> int:
        """Put a host that refused a request into cooldown; return its length in seconds."""
        now = _now()
        seconds = cfg.cooldown_min * 60
        asked = _parse_retry_after(retry_after, now)
        if asked is not None:
            seconds = max(seconds, min(asked, STATE_MAX_AGE_S))  # the longer one, at most 24 h
        until = now + seconds
        current = self.cooldowns.get(host)
        if current is not None:
            until = max(until, current["until"])
        reason = f"HTTP {http_status}" + (f' "{title}"' if title else "")
        self.cooldowns[host] = {"until": until, "since": now, "reason": reason}
        self._save()
        log.info("%s answered %s; cooldown for %s", host, reason, _duration(until - now))
        return _whole_seconds(until - now)

    def status(self, cfg: Config) -> dict[str, Any]:
        self._prune()
        now = _now()
        hosts: dict[str, dict[str, Any]] = {}
        for host in sorted(set(self.last_request) | set(self.cooldowns)):
            last = self.last_request.get(host)
            state = self.cooldown_left(host)
            hosts[host] = {
                "last_request": _iso(last) if last is not None else None,
                "seconds_since_last_request": round(now - last, 1) if last is not None else None,
                "cooldown": None
                if state is None
                else {
                    "retry_after_s": _whole_seconds(state[0]),
                    "until": _iso(state[1]["until"]),
                    "reason": state[1]["reason"],
                },
            }
        last_minute = sum(1 for t in self.recent if t > now - 60)
        cooling = [h for h, entry in hosts.items() if entry["cooldown"]]
        return {
            "now": _iso(now),
            "hosts": hosts,
            "global": {"requests_last_minute": last_minute, "requests_last_hour": len(self.recent)},
            "limits": {
                "host_interval_s": cfg.host_interval_s,
                "max_wait_s": MAX_SPACING_WAIT_S,
                "max_per_min": cfg.max_per_min,
                "max_per_hour": cfg.max_per_hour,
                "cooldown_min": cfg.cooldown_min,
            },
            "message": f"{last_minute} of {cfg.max_per_min} requests used this minute, "
            f"{len(self.recent)} of {cfg.max_per_hour} this hour; "
            + (f"in cooldown: {', '.join(cooling)}." if cooling else "no host is in cooldown."),
        }


_limiter: RateLimiter | None = None


def get_limiter() -> RateLimiter:
    """The one limiter of this process, created (and state.json loaded) on first use."""
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter(STATE_PATH)
    return _limiter


@contextlib.asynccontextmanager
async def _deadline_paused(deadline: asyncio.Timeout):
    """Stop the PDF_TIMEOUT_S clock while waiting politely, then give back what was left."""
    loop = asyncio.get_running_loop()
    when = deadline.when()
    left = None if when is None else max(when - loop.time(), 0.0)
    deadline.reschedule(None)
    try:
        yield
    finally:
        if left is not None:
            deadline.reschedule(loop.time() + left)


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------
async def _read_head(chunks, want: int) -> bytes:
    head = b""
    async for chunk in chunks:
        head += chunk
        if len(head) >= want:
            break
    return head


async def _save_response(
    response: httpx.Response,
    folder: Path,
    target: Path | None,
    overwrite: bool,
    cfg: Config,
) -> dict[str, Any]:
    """Handle the final (non-redirect) response: validate it and write the file."""
    final_url = str(response.url)
    http_status = response.status_code
    content_type = response.headers.get("content-type")
    info = {"final_url": final_url, "http_status": http_status, "content_type": content_type}
    try:
        encoding = response.charset_encoding
    except Exception:
        encoding = None
    chunks = response.aiter_bytes(CHUNK_SIZE)

    if not 200 <= http_status < 300:
        title, snippet = describe_body(await _read_head(chunks, SNIFF_BYTES), encoding)
        return _result(
            "http_error",
            f"HTTP {http_status} from {final_url} ({_body_note(title, snippet)}).",
            page_title=title,
            text_snippet=snippet,
            response_headers=_reported_headers(response),
            **info,
        )

    if target is None:
        target = folder / choose_filename(response.headers.get("content-disposition"), final_url)
    if target.is_dir():
        return _result("error", f"{target} is a folder, not a file.", path=str(target), **info)
    if target.exists() and not overwrite:
        return {**_existing_file_result(target), **info}

    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cfg.max_bytes:
        return _result(
            "too_large",
            f"Server reports {int(declared):,} bytes, over the {cfg.max_mb:g} MB limit; nothing was saved.",
            bytes=int(declared),
            **info,
        )

    # Look at the first bytes before anything is written to disk.
    head = await _read_head(chunks, len(PDF_MAGIC))
    if not head.startswith(PDF_MAGIC):
        if len(head) < SNIFF_BYTES:
            head += await _read_head(chunks, SNIFF_BYTES - len(head))
        title, snippet = describe_body(head[:SNIFF_BYTES], encoding)
        return _result(
            "not_pdf",
            f"Not a PDF: HTTP {http_status}, content-type {content_type or 'unknown'}, "
            f"{_body_note(title, snippet)}. Nothing was saved.",
            page_title=title,
            text_snippet=snippet,
            response_headers=_reported_headers(response),
            **info,
        )
    if len(head) > cfg.max_bytes:
        return _result(
            "too_large",
            f"Download exceeded the {cfg.max_mb:g} MB limit; nothing was saved.",
            **info,
        )

    _ensure_folder(folder, cfg)
    part = target.with_name(target.name + ".part")
    try:
        handle = open(part, "xb")  # exclusive: never touch a .part we did not create
    except FileExistsError:
        return _result(
            "error",
            f"{part} already exists (another download in progress, or a leftover). "
            "It was left untouched; remove it by hand if it is stale.",
            path=str(part),
            **info,
        )

    digest = hashlib.sha256()
    total = 0
    done = False
    try:
        with handle:
            handle.write(head)
            digest.update(head)
            total = len(head)
            async for chunk in chunks:
                total += len(chunk)
                if total > cfg.max_bytes:
                    return _result(
                        "too_large",
                        f"Download exceeded the {cfg.max_mb:g} MB limit after {total:,} bytes; "
                        "nothing was saved.",
                        bytes=total,
                        **info,
                    )
                handle.write(chunk)
                digest.update(chunk)
        if overwrite:
            os.replace(part, target)
        else:
            try:
                _rename_no_replace(part, target)
            except FileExistsError:
                # The file appeared while we were downloading.
                return {**_existing_file_result(target), **info}
        done = True
    finally:
        if not done:
            try:
                part.unlink(missing_ok=True)  # only ever the .part created above
            except OSError as exc:
                log.warning("could not remove %s: %s", part, exc)

    pages = await _page_count(target)
    return _result(
        "saved",
        f"Saved {target.name} ({total:,} bytes"
        + (f", {pages} pages" if pages is not None else "")
        + f") to {target.parent}.",
        path=str(target),
        bytes=total,
        sha256=digest.hexdigest(),
        pages=pages,
        **info,
    )


async def _fetch(
    url: str,
    folder: Path,
    target: Path | None,
    overwrite: bool,
    cfg: Config,
    call: _Call,
    deadline: asyncio.Timeout,
    exempt_hosts: frozenset[str],
) -> dict[str, Any]:
    limiter = get_limiter()
    async with httpx.AsyncClient(
        headers=REQUEST_HEADERS,  # client-level, so they go out on every hop
        follow_redirects=False,  # redirects are followed by hand to re-check each target
        timeout=httpx.Timeout(cfg.timeout_s),
        transport=_GuardedTransport(),
        trust_env=False,
    ) as client:
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            host = _rate_key(_check_url_syntax(current)[0])
            async with _deadline_paused(deadline):  # polite waiting is not charged to the timeout
                lock = await limiter.acquire(host, cfg, call, ignore_cooldown=host in exempt_hosts)
            try:
                await _check_url(current)  # a refusal here is not counted as a request
                limiter.record(host, cfg)
                response = await client.send(client.build_request("GET", current), stream=True)
                try:
                    location = response.headers.get("location")
                    if response.status_code in (301, 302, 303, 307, 308) and location:
                        if hop == MAX_REDIRECTS:
                            return _result(
                                "error",
                                f"Gave up after {MAX_REDIRECTS} redirects.",
                                final_url=str(response.url),
                                http_status=response.status_code,
                            )
                        current = str(response.url.join(location).copy_with(fragment=None))
                        log.info("redirect %d -> %s", hop + 1, current)
                        continue
                    result = await _save_response(response, folder, target, overwrite, cfg)
                    if result["status"] == "http_error" and response.status_code in COOLDOWN_STATUSES:
                        seconds = limiter.start_cooldown(
                            host,
                            cfg,
                            response.status_code,
                            result.get("page_title"),
                            response.headers.get("retry-after"),
                        )
                        call.cooled_hosts.add(host)
                        result["retry_after_s"] = seconds
                        result["message"] += f" {host} is now in cooldown for {_duration(seconds)}."
                    return result
                finally:
                    await response.aclose()
            finally:
                lock.release()
    raise AssertionError("unreachable")


async def _attempt(
    url: str,
    folder: Path,
    target: Path | None,
    overwrite: bool,
    cfg: Config,
    call: _Call,
    exempt_hosts: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Fetch one URL once, turning every failure into a result.

    exempt_hosts: hosts whose cooldown this attempt may ignore (the rewrite fallback).
    """
    try:
        async with asyncio.timeout(cfg.timeout_s) as deadline:
            return await _fetch(url, folder, target, overwrite, cfg, call, deadline, exempt_hosts)
    except Throttled as exc:
        return _result(exc.status, exc.message, reason=exc.reason, retry_after_s=exc.retry_after_s)
    except Refused as exc:
        return _result("refused", str(exc))
    except (TimeoutError, httpx.TimeoutException):
        return _result("error", f"Timed out after {cfg.timeout_s:g} s; nothing was saved.")
    except socket.gaierror as exc:
        return _result("error", f"Could not resolve the host name ({exc}).")
    except httpx.HTTPError as exc:
        return _result("error", f"Network error: {type(exc).__name__}: {exc}")
    except OSError as exc:
        return _result("error", f"File error: {exc}")
    except Exception as exc:  # every outcome must come back as JSON
        log.exception("unexpected failure")
        return _result("error", f"Unexpected error: {type(exc).__name__}: {exc}")


# A rewritten URL that ends in one of these is followed by one try of the original URL.
_FALLBACK_STATUSES = ("http_error", "not_pdf", "error")


def _attempt_summary(url: str, step: str, result: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "status", "http_status", "content_type", "final_url", "response_headers",
        "retry_after_s", "message",
    )
    return {"url": url, "step": step, **{k: result[k] for k in keys if k in result}}


def _with_urls(
    result: dict[str, Any],
    requested: str,
    rewrite: tuple[str, str] | None,
    waited_s: float = 0.0,
) -> dict[str, Any]:
    """Put the fields every result carries around the outcome of the call.

    rewrite: (rewritten URL, step name) as find_rewrite returned it, or None.
    """
    rest = {k: v for k, v in result.items() if k not in ("status", "retry_after_s", "message")}
    rewritten, step = rewrite or (None, None)
    return {
        "status": result["status"],
        "requested_url": requested,
        "rewritten_url": rewritten,  # null when no rewrite applied
        "rewrite_step": step,  # which rewrite produced it: "site_rule:<site>" or "embedded_url"
        **rest,
        "retry_after_s": result.get("retry_after_s"),  # null unless there is something to wait for
        "waited_s": round(waited_s, 2),  # seconds slept to keep requests to one host apart
        "message": result["message"],
    }


async def _download(
    url: str, filename: str | None, folder: str | None, overwrite: bool
) -> dict[str, Any]:
    cfg = load_config()
    url = (url or "").strip()
    rewrite: tuple[str, str] | None = None  # (rewritten URL, step name)
    try:
        target_folder = resolve_folder(folder, cfg)
        _check_url_syntax(url)
        rewrite = find_rewrite(url)  # applied once; the rewritten URL is never rewritten again
        target: Path | None = None
        if filename is not None and filename.strip():
            target = target_folder / sanitize_filename(filename)
            if target.is_dir():
                result = _result("error", f"{target} is a folder, not a file.", path=str(target))
                return _with_urls(result, url, rewrite)
            if target.exists() and not overwrite:
                # No network request needed.
                return _with_urls(_existing_file_result(target), url, rewrite)
    except Refused as exc:
        return _with_urls(_result("refused", str(exc)), url, rewrite)
    except OSError as exc:
        return _with_urls(_result("error", f"File error: {exc}"), url, rewrite)

    call = _Call()
    if rewrite is None:
        result = await _attempt(url, target_folder, target, overwrite, cfg, call)
        return _with_urls(result, url, None, call.waited_s)

    rewritten, step = rewrite
    log.info("%s rewrite: fetching %s", step, rewritten)
    result = await _attempt(rewritten, target_folder, target, overwrite, cfg, call)
    if result["status"] in _FALLBACK_STATUSES:
        first = result
        log.info("rewritten URL gave %s; trying the original URL once", first["status"])
        # This one try may go ahead even if the first attempt just put the host in cooldown.
        result = await _attempt(
            url, target_folder, target, overwrite, cfg, call, frozenset(call.cooled_hosts)
        )
        result["attempts"] = [
            _attempt_summary(rewritten, step, first),
            _attempt_summary(url, "original", result),
        ]
        why = f"HTTP {first['http_status']}" if "http_status" in first else first["status"]
        result["message"] = (
            f"Rewritten URL failed ({why}), so the original URL was tried: {result['message']}"
        )
    return _with_urls(result, url, rewrite, call.waited_s)


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------
@mcp.tool()
async def download_pdf(
    url: str,
    filename: str | None = None,
    folder: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Download one PDF from a direct http(s) URL and save it to a local folder.

    Args:
        url: Direct link to the PDF (for example a DigiKey DatasheetUrl).
        filename: Name to save as. Sanitized and given a .pdf extension. If omitted,
            the name comes from Content-Disposition, then the URL, then "datasheet.pdf".
        folder: Absolute path of the target folder. Must be inside an allowed root
            (see allowed_folders); created if missing. If omitted, the default folder is used.
        overwrite: Replace an existing file. Leave False on the first call.

    Returns JSON with "status" and a one-line "message":
        saved      - file written; includes path, bytes, sha256, pages.
        exists     - the file is already there and was NOT replaced (path, bytes, modified).
                     Ask the user before calling again with overwrite=True.
        not_pdf    - the server sent something else (login or bot-challenge page, broken
                     link); includes http_status, content_type, final_url and the page
                     title or the first 200 characters of text. Nothing is saved.
        http_error - HTTP status outside 2xx.
                     not_pdf and http_error also carry "response_headers" (Server, Refresh,
                     Content-Length, when sent) as a clue to what answered. They are only
                     reported: a Refresh header or a link in a page is never followed.
        too_large  - larger than the configured size limit.
        refused    - folder outside the allowed roots, or a URL that is not allowed.
        throttled  - a rate limit was reached; no request was made. Try again after
                     retry_after_s seconds.
        cooldown   - the site recently refused a request (HTTP 403, 429 or 503) and is being
                     left alone; no request was made. "reason" says why; try again after
                     retry_after_s seconds. Do not retry sooner or with a different URL form.
        error      - anything else (timeout, DNS failure, file error).

    Every result has "retry_after_s" (null unless there is something to wait for) and
    "waited_s" (seconds this call waited to keep requests to one site apart). Requests to
    the same site are spaced a few seconds apart, so several downloads from one site are slow
    on purpose. See rate_status for the limits.

    Every result also has "requested_url" (the URL as given), "rewritten_url" (the URL
    actually tried first when a built-in rewrite applied, else null) and "rewrite_step"
    (which rewrite that was, else null): "site_rule:<site>" for a rule written for one site,
    or "embedded_url" when the link was a wrapper that carried the real URL in a query
    parameter, on the same site, such as "...?gotoUrl=https%3A%2F%2F...". Pass such wrapper
    links as given; do not unwrap them by hand. If the rewritten URL failed and the original
    was tried, "attempts" lists both, each with the "step" that produced it.
    """
    result = await _download(url, filename, folder, overwrite)
    log.info("download_pdf %s -> %s: %s", url, result["status"], result["message"])
    return result


@mcp.tool()
def allowed_folders() -> dict[str, Any]:
    """Show where download_pdf may save: the allowed root folders and the default folder."""
    cfg = load_config()
    default_ok = False
    default_note = "PDF_DEFAULT_DIR is not set; every call must name a folder."
    if cfg.default_dir:
        try:
            resolve_folder(None, cfg)
            default_ok = True
            default_note = f"Default folder: {cfg.default_dir}."
        except Refused as exc:
            default_note = f"Default folder is not usable: {exc}"
    if cfg.allowed_roots:
        message = f"Saves are allowed inside: {cfg.roots_text()}. {default_note}"
    else:
        message = "PDF_ALLOWED_DIRS is not set; all saves are refused."
    return {
        "allowed_roots": [str(r) for r in cfg.allowed_roots],
        "default_dir": cfg.default_dir,
        "default_dir_usable": default_ok,
        "max_mb": cfg.max_mb,
        "timeout_s": cfg.timeout_s,
        "message": message,
    }


@mcp.tool()
def rate_status() -> dict[str, Any]:
    """Show the rate limiter: per site the last request time and any cooldown with the time
    left, the number of requests in the last minute and hour, and the configured limits."""
    return get_limiter().status(load_config())


if __name__ == "__main__":
    mcp.run()  # stdio transport
