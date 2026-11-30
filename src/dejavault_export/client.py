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
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

USER_AGENT = "DejaVaultExport/1.0 TessaroSystems"
DEFAULT_BASE_URL = "https://api.meraki.com/api/v1"
MAX_PER_SECOND = 5
MAX_RETRIES = 6
MAX_RETRY_AFTER = 60.0
MAX_PAGES = 10_000
MAX_REDIRECTS = 5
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


class WriteRefused(RuntimeError):
    """Raised for any attempt to send a method other than GET."""


class ApiError(Exception):
    """Meraki answered with an error status, or could not be reached (status None)."""

    def __init__(self, status: int | None, errors: list[str], path: str):
        self.status = status
        self.errors = errors
        self.path = path
        what = f"HTTP {status}" if status is not None else "no answer"
        detail = "; ".join(errors)
        super().__init__(f"{what} for {path}" + (f": {detail}" if detail else ""))


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """A copy of the headers that is safe to print: credentials are replaced."""
    return {k: (REDACTED if k.lower() in SENSITIVE_HEADERS else v) for k, v in headers.items()}


def _meraki_domain(host: str) -> str | None:
    host = host.lower().rstrip(".")
    for domain in MERAKI_API_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return domain
    return None


def _same_page(a: str, b: str) -> bool:
    """Whether two URLs name the same page: the same host, path and query, in any order or encoding."""
    pa, pb = urlsplit(a), urlsplit(b)
    where_a = (pa.scheme, (pa.hostname or "").lower(), pa.port, pa.path)
    where_b = (pb.scheme, (pb.hostname or "").lower(), pb.port, pb.path)
    return (where_a == where_b
            and sorted(parse_qsl(pa.query, keep_blank_values=True)) == sorted(parse_qsl(pb.query, keep_blank_values=True)))


def proxy_for(url: str) -> str | None:
    """The proxy the environment names for this URL (HTTPS_PROXY, ALL_PROXY), unless NO_PROXY exempts it."""
    host = urlsplit(url).hostname or ""
    proxies = urllib.request.getproxies_environment()
    if not proxies or urllib.request.proxy_bypass_environment(host, proxies):
        return None
    return proxies.get("https") or proxies.get("all")


def _ssl_context() -> ssl.SSLContext | bool:
    """Certificate checks always stay on; SSL_CERT_FILE or SSL_CERT_DIR add a company CA, as behind a proxy."""
    cafile, capath = os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR")
    if cafile or capath:
        return ssl.create_default_context(cafile=cafile or None, capath=capath or None)
    return True


class GetOnlyTransport(httpx.BaseTransport):
    """Wraps a transport and refuses every request that is not a GET."""

    def __init__(self, inner: httpx.BaseTransport):
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            raise WriteRefused(f"refused to send {request.method}: this tool only reads")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class RateLimiter:
    """Spaces request starts so no more than `per_second` begin in any second."""

    def __init__(self, per_second: float = MAX_PER_SECOND, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.interval = 1.0 / per_second
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    def wait(self) -> None:
        now = self._clock()
        if now < self._next:
            self._sleep(self._next - now)
            now = self._next
        self._next = now + self.interval


def _retry_after(response: httpx.Response) -> float:
    try:
        value = float(response.headers.get("Retry-After", "1"))
    except ValueError:
        value = 1.0
    return min(max(value, 0.0), MAX_RETRY_AFTER)


def _errors_of(response: httpx.Response) -> list[str]:
    try:
        body = response.json()
    except ValueError:
        return []
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        return [str(e) for e in body["errors"]]
    return []


def _next_link(response: httpx.Response, rel: str = "next") -> str | None:
    for header in response.headers.get_list("link"):
        for m in LINK.finditer(header):
            if m.group(2).lower() == rel:
                return m.group(1)
    return None


class ReadOnlyClient:
    """A Meraki Dashboard API reader. It can send GET requests and nothing else."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, *, transport: httpx.BaseTransport | None = None,
                 limiter: RateLimiter | None = None, sleep: Callable[[float], None] = time.sleep):
        if not api_key:
            raise ValueError("an API key is required")
        base_url = base_url.rstrip("/")
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("the base URL must start with https://")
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
        self._http.close()

    def __enter__(self) -> ReadOnlyClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _allowed(self, url: str) -> bool:
        """Where the key may go: HTTPS to the base URL's exact host, or, when the base URL is on one of
        Meraki's API domains, to a host under that same domain."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme != "https" or not host:
            return False
        if host == self._base_host and parts.port == self._base_port:
            return True
        return self._domain is not None and parts.port is None and _meraki_domain(host) == self._domain

    def _send(self, method: str, url: str, params: Mapping[str, Any] | None = None) -> httpx.Response:
        """The single request function. It sends GET and refuses everything else."""
        if method != "GET":
            raise WriteRefused(f"refused to send {method}: this tool only reads")
        if not self._allowed(url):
            raise ApiError(None, [f"refused to send the key to {urlsplit(url).hostname}"], url)
        attempt = 0
        redirects = 0
        while True:
            self.limiter.wait()
            self.calls += 1
            started = time.monotonic()
            try:
                response = self._http.request("GET", url, params=params)
            except WriteRefused:
                raise
            except httpx.HTTPError as e:
                log.debug("GET %s failed: %s", url, type(e).__name__)
                attempt += 1
                if attempt > 3:
                    raise ApiError(None, [f"{type(e).__name__} after {attempt} tries"], url) from None
                self._sleep(min(2 ** (attempt - 1), 8))
                continue
            if log.isEnabledFor(logging.DEBUG):
                log.debug("GET %s -> %s in %.0f ms, request headers %s", response.request.url, response.status_code,
                          (time.monotonic() - started) * 1000, redact_headers(response.request.headers))
            status = response.status_code
            if status in (301, 302, 303, 307, 308) and "location" in response.headers:
                redirects += 1
                target = urljoin(str(response.request.url), response.headers["location"])
                if redirects > MAX_REDIRECTS or not self._allowed(target):
                    raise ApiError(status, [f"refused to follow a redirect to {urlsplit(target).hostname}"], url)
                url, params = target, None
                continue
            if status == 429 and attempt < MAX_RETRIES:
                attempt += 1
                self._sleep(_retry_after(response))
                continue
            if status in (500, 502, 503, 504) and attempt < 3:
                attempt += 1
                self._sleep(min(2 ** (attempt - 1), 8))
                continue
            return response

    def _url(self, path: str) -> str:
        return self.base_url + path

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """One GET of a path under the base URL; the parsed JSON body."""
        response = self._send("GET", self._url(path), params)
        return self._body(response, path)

    def get_all(self, path: str, params: Mapping[str, Any] | None = None, *, follow: str = "next") -> Any:
        """Every page of a paged read, following the Link header's `follow` relation. Lists are
        joined, and so are the "items" of answers that wrap their rows in an object. A link to the
        page just read ends the walk (Meraki points the last page's link at itself on some reads); a
        link back to an earlier page is a loop and fails the read, so a list is never taken as whole
        with pages unread."""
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
            if isinstance(result, list) and isinstance(page, list):
                result.extend(page)
            elif isinstance(result, dict) and isinstance(page, dict) and isinstance(result.get("items"), list):
                result["items"].extend(page.get("items") or [])
            else:
                raise ApiError(response.status_code, ["a later page did not match the first"], path)
        return result

    @staticmethod
    def _body(response: httpx.Response, path: str) -> Any:
        if response.status_code >= 400:
            raise ApiError(response.status_code, _errors_of(response), path)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise ApiError(response.status_code, ["the answer was not JSON"], path) from None
