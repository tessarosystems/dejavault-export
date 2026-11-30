# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""The only code in this tool that talks to the Meraki Dashboard API.

Every request goes through ReadOnlyClient._send, which refuses any method other than GET before
anything leaves the machine. The transport underneath is wrapped in GetOnlyTransport, which refuses
the same thing a second time, so even a future bug elsewhere cannot send a write.
"""

from __future__ import annotations

import logging
import os
import re
import ssl
import time
import urllib.request
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, final
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

USER_AGENT = "DejaVaultExport/1.0 TessaroSystems"
DEFAULT_BASE_URL = "https://api.meraki.com/api/v1"
MAX_PER_SECOND = 5
MAX_RETRIES = 6
MAX_RETRY_AFTER = 60.0
MAX_PAGES = 10_000
MAX_REDIRECTS = 5
# Tries after a network error or a server error (500, 502, 503, 504), waiting 1, 2 and 4 seconds.
TRANSIENT_RETRIES = 3
REDIRECTS = frozenset({301, 302, 303, 307, 308})
SERVER_ERRORS = frozenset({500, 502, 503, 504})
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
REDACTED = "<redacted>"
SENSITIVE_HEADERS = {"authorization", "x-cisco-meraki-api-key", "cookie", "set-cookie", "proxy-authorization"}
# The Dashboard API's own domains (api.meraki.com and its regional clouds: Canada, China, India and the
# United States FedRAMP cloud). Meraki may hand a request on to a shard host under the same domain,
# such as n123.meraki.com, so the key may follow a link or redirect to any host under the domain of
# the base URL when that domain is one of these. For any other base URL (a test server, a gateway)
# the key goes to that exact host and nowhere else.
MERAKI_API_DOMAINS = ("meraki.com", "meraki.ca", "meraki.cn", "meraki.in", "gov-meraki.com")
LINK = re.compile(r'<([^>]+)>\s*;\s*rel="?([A-Za-z]+)"?')

log = logging.getLogger("dejavault_export")


class WriteRefusedError(RuntimeError):
    """Raised for any attempt to send a method other than GET."""


# The name 1.0.0 published, kept so code that imported it keeps working.
WriteRefused = WriteRefusedError


class ApiError(Exception):
    """Meraki answered with an error status, or could not be reached (status None)."""

    def __init__(self, status: int | None, errors: list[str], path: str) -> None:
        """Keep the status, Meraki's messages and the path, without the key or any header."""
        self.status = status
        self.errors = errors
        self.path = path
        what = f"HTTP {status}" if status is not None else "no answer"
        detail = "; ".join(errors)
        super().__init__(f"{what} for {path}" + (f": {detail}" if detail else ""))


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of the headers that is safe to print, with credentials replaced."""
    return {k: (REDACTED if k.lower() in SENSITIVE_HEADERS else v) for k, v in headers.items()}


def _meraki_domain(host: str) -> str | None:
    """Return the Meraki API domain a host is on, if any."""
    host = host.lower().rstrip(".")
    for domain in MERAKI_API_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return domain
    return None


def _same_page(a: str, b: str) -> bool:
    """Tell whether two URLs name the same page: the same host, path and query, in any order or encoding."""
    pa, pb = urlsplit(a), urlsplit(b)
    where_a = (pa.scheme, (pa.hostname or "").lower(), pa.port, pa.path)
    where_b = (pb.scheme, (pb.hostname or "").lower(), pb.port, pb.path)
    return (where_a == where_b
            and sorted(parse_qsl(pa.query, keep_blank_values=True)) == sorted(parse_qsl(pb.query, keep_blank_values=True)))


def proxy_for(url: str) -> str | None:
    """Return the proxy the environment names for this URL (HTTPS_PROXY, ALL_PROXY), unless NO_PROXY exempts it."""
    host = urlsplit(url).hostname or ""
    proxies = urllib.request.getproxies_environment()
    if not proxies or urllib.request.proxy_bypass_environment(host, proxies):
        return None
    return proxies.get("https") or proxies.get("all")


def _ssl_context() -> ssl.SSLContext | bool:
    """Return the TLS settings: checks always on, plus SSL_CERT_FILE or SSL_CERT_DIR for a company CA."""
    cafile, capath = os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR")
    if cafile or capath:
        return ssl.create_default_context(cafile=cafile or None, capath=capath or None)
    return True


class GetOnlyTransport(httpx.BaseTransport):
    """Wraps a transport and refuses every request that is not a GET."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        """Wrap `inner`."""
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Pass a GET on to the wrapped transport; refuse anything else."""
        if request.method != "GET":
            msg = f"refused to send {request.method}: this tool only reads"
            raise WriteRefusedError(msg)
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Close the wrapped transport."""
        self._inner.close()


class RateLimiter:
    """Spaces request starts so no more than `per_second` begin in any second."""

    def __init__(self, per_second: float = MAX_PER_SECOND, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        """Allow `per_second` request starts a second, measured by `clock`."""
        self.interval = 1.0 / per_second
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    def wait(self) -> None:
        """Sleep until the next request may start."""
        now = self._clock()
        if now < self._next:
            self._sleep(self._next - now)
            now = self._next
        self._next = now + self.interval


def _retry_after(response: httpx.Response) -> float:
    """Return the wait Meraki asks for in Retry-After, within 0 and MAX_RETRY_AFTER seconds."""
    try:
        value = float(response.headers.get("Retry-After", "1"))
    except ValueError:
        value = 1.0
    return min(max(value, 0.0), MAX_RETRY_AFTER)


def _backoff(attempt: int) -> float:
    """Return the wait before try `attempt` + 1 after a transient failure: 1, 2, 4, then 8 seconds."""
    return float(min(2 ** (attempt - 1), 8))


def _retry_delay(response: httpx.Response, attempt: int) -> float | None:
    """Return how long to wait before asking again, or None when the answer is final."""
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS and attempt < MAX_RETRIES:
        return _retry_after(response)
    if response.status_code in SERVER_ERRORS and attempt < TRANSIENT_RETRIES:
        return _backoff(attempt + 1)
    return None


def _errors_of(response: httpx.Response) -> list[str]:
    """Return the messages in a Meraki error answer ({"errors": [...]})."""
    try:
        body = response.json()
    except ValueError:
        return []
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        return [str(e) for e in body["errors"]]
    return []


def _next_link(response: httpx.Response, rel: str = "next") -> str | None:
    """Return the URL of a Link header relation, such as the next page."""
    for header in response.headers.get_list("link"):
        for m in LINK.finditer(header):
            if m.group(2).lower() == rel:
                return m.group(1)
    return None


@final
class ReadOnlyClient:
    """A Meraki Dashboard API reader. It can send GET requests and nothing else."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, *, transport: httpx.BaseTransport | None = None,
                 limiter: RateLimiter | None = None, sleep: Callable[[float], None] = time.sleep) -> None:
        """Set up a reader for `base_url`; `transport`, `limiter` and `sleep` are for tests."""
        if not api_key:
            msg = "an API key is required"
            raise ValueError(msg)
        base_url = base_url.rstrip("/")
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname:
            msg = "the base URL must start with https://"
            raise ValueError(msg)
        self.base_url = base_url
        self._base_host = parts.hostname.lower()
        self._base_port = parts.port
        self._domain = _meraki_domain(self._base_host)
        self._sleep = sleep
        self.limiter = limiter or RateLimiter(sleep=sleep)
        self.calls = 0
        self.proxy = None if transport else proxy_for(base_url)
        inner = transport or httpx.HTTPTransport(retries=0, proxy=httpx.Proxy(self.proxy) if self.proxy else None,
                                                 verify=_ssl_context())
        # trust_env is off because the proxy is chosen above: httpx would otherwise add its own proxy
        # transports, and requests sent through them would skip GetOnlyTransport.
        self._http = httpx.Client(
            transport=GetOnlyTransport(inner),
            trust_env=False,
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=TIMEOUT,
            follow_redirects=False,
        )

    def close(self) -> None:
        """Close the connection pool."""
        self._http.close()

    def __enter__(self) -> ReadOnlyClient:
        """Use the client in a with block, which closes it at the end."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the client."""
        self.close()

    def _allowed(self, url: str) -> bool:
        """Tell whether the key may go to a URL.

        It may go over HTTPS to the base URL's exact host, or, when the base URL is on one of Meraki's
        API domains, to a host under that same domain.
        """
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme != "https" or not host:
            return False
        if host == self._base_host and parts.port == self._base_port:
            return True
        return self._domain is not None and parts.port is None and _meraki_domain(host) == self._domain

    def _send(self, method: str, url: str, params: Mapping[str, Any] | None = None) -> httpx.Response:
        """Send one request: the single request function, which sends GET and refuses everything else.

        It follows redirects within the allowed hosts, waits out 429 answers as Retry-After asks, and
        tries again after network and server errors, a bounded number of times.
        """
        if method != "GET":
            msg = f"refused to send {method}: this tool only reads"
            raise WriteRefusedError(msg)
        if not self._allowed(url):
            raise ApiError(None, [f"refused to send the key to {urlsplit(url).hostname}"], url)
        attempt = redirects = 0
        while True:
            response, error = self._attempt(url, params)
            if response is None:
                attempt += 1
                if attempt > TRANSIENT_RETRIES:
                    raise ApiError(None, [f"{error} after {attempt} tries"], url)
                self._sleep(_backoff(attempt))
                continue
            if response.status_code in REDIRECTS and "location" in response.headers:
                redirects += 1
                url, params = self._redirect_target(response, redirects, url), None
                continue
            delay = _retry_delay(response, attempt)
            if delay is None:
                return response
            attempt += 1
            self._sleep(delay)

    def _attempt(self, url: str, params: Mapping[str, Any] | None) -> tuple[httpx.Response | None, str]:
        """Send one GET within the rate limit; a network error comes back as its name instead."""
        self.limiter.wait()
        self.calls += 1
        started = time.monotonic()
        try:
            response = self._http.request("GET", url, params=params)
        except WriteRefusedError:
            raise
        except httpx.HTTPError as e:
            log.debug("GET %s failed: %s", url, type(e).__name__)
            return None, type(e).__name__
        if log.isEnabledFor(logging.DEBUG):
            log.debug("GET %s -> %s in %.0f ms, request headers %s", response.request.url, response.status_code,
                      (time.monotonic() - started) * 1000, redact_headers(response.request.headers))
        return response, ""

    def _redirect_target(self, response: httpx.Response, redirects: int, url: str) -> str:
        """Return where a redirect points, if the key may follow it there."""
        target = urljoin(str(response.request.url), response.headers["location"])
        if redirects > MAX_REDIRECTS or not self._allowed(target):
            raise ApiError(response.status_code, [f"refused to follow a redirect to {urlsplit(target).hostname}"], url)
        return target

    def _url(self, path: str) -> str:
        """Return the full URL of a path under the base URL."""
        return self.base_url + path

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """Read one path under the base URL and return the parsed JSON body."""
        response = self._send("GET", self._url(path), params)
        return self._body(response, path)

    def get_all(self, path: str, params: Mapping[str, Any] | None = None, *, follow: str = "next") -> Any:
        """Read every page of a paged read, following the Link header's `follow` relation.

        Lists are joined, and so are the "items" of answers that wrap their rows in an object. A link
        to the page just read ends the walk (Meraki points the last page's link at itself on some
        reads); a link back to an earlier page is a loop and fails the read, so a list is never taken
        as whole with pages unread.
        """
        response = self._send("GET", self._url(path), params)
        result = self._body(response, path)
        visited = [str(response.request.url)]
        pages = 1
        while (link := _next_link(response, follow)) is not None:
            if _same_page(link, visited[-1]):
                break
            if any(_same_page(link, earlier) for earlier in visited):
                raise ApiError(None, ["the pages of this list link back to an earlier page"], path)
            pages += 1
            if pages > MAX_PAGES:
                raise ApiError(None, [f"more than {MAX_PAGES} pages"], path)
            response = self._send("GET", link)
            visited.append(str(response.request.url))
            page = self._body(response, path)
            _join(result, page, path, response.status_code)
        return result

    @staticmethod
    def _body(response: httpx.Response, path: str) -> Any:
        """Return an answer's JSON body, or raise ApiError for an error status or a body that is not JSON."""
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            raise ApiError(response.status_code, _errors_of(response), path)
        if response.status_code == HTTPStatus.NO_CONTENT or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise ApiError(response.status_code, ["the answer was not JSON"], path) from None


def _join(result: Any, page: Any, path: str, status: int) -> None:
    """Add a later page's rows to the first page's, as lists or as the "items" of wrapped answers."""
    if isinstance(result, list) and isinstance(page, list):
        result.extend(page)
    elif isinstance(result, dict) and isinstance(page, dict) and isinstance(result.get("items"), list):
        result["items"].extend(page.get("items") or [])
    else:
        raise ApiError(status, ["a later page did not match the first"], path)
