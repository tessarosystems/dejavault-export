# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
import logging

import httpx
import pytest
from conftest import BASE, FAKE_KEY

from dejavault_export.client import (
    MAX_RETRIES,
    MAX_RETRY_AFTER,
    USER_AGENT,
    ApiError,
    GetOnlyTransport,
    RateLimiter,
    ReadOnlyClient,
    WriteRefused,
    redact_headers,
)

WRITES = ["POST", "PUT", "PATCH", "DELETE"]


def client_for(handler, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    return ReadOnlyClient(FAKE_KEY, BASE, transport=httpx.MockTransport(handler), sleep=sleeps.append)


def ok(request):
    return httpx.Response(200, json={"ok": True})


@pytest.mark.parametrize("method", WRITES)
def test_request_function_refuses_every_write(method):
    seen = []
    c = client_for(lambda r: seen.append(r) or ok(r))
    with pytest.raises(WriteRefused):
        c._send(method, f"{BASE}/organizations/123456")
    assert seen == []
    assert c.calls == 0


@pytest.mark.parametrize("method", WRITES)
def test_transport_refuses_writes_even_if_the_request_function_is_bypassed(method):
    seen = []
    c = client_for(lambda r: seen.append(r) or ok(r))
    with pytest.raises(WriteRefused):
        c._http.request(method, f"{BASE}/organizations/123456", json={"name": "x"})
    assert seen == []


@pytest.mark.parametrize("method", WRITES)
def test_get_only_transport_alone_refuses_writes(method):
    seen = []
    t = GetOnlyTransport(httpx.MockTransport(lambda r: seen.append(r) or ok(r)))
    with pytest.raises(WriteRefused):
        t.handle_request(httpx.Request(method, f"{BASE}/networks/N_1"))
    assert seen == []


def test_client_exposes_no_write_methods():
    public = {name for name in dir(ReadOnlyClient) if not name.startswith("_")}
    assert public == {"close", "get", "get_all"}


def test_get_sends_user_agent_and_bearer_key():
    seen = []
    c = client_for(lambda r: seen.append(r) or ok(r))
    assert c.get("/organizations") == {"ok": True}
    assert seen[0].method == "GET"
    assert seen[0].headers["User-Agent"] == USER_AGENT == "DejaVaultExport/1.0 TessaroSystems"
    assert seen[0].headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_base_url_must_be_https():
    with pytest.raises(ValueError, match="https://"):
        ReadOnlyClient(FAKE_KEY, "http://api.meraki.com/api/v1")


def test_429_waits_for_retry_after_then_succeeds():
    answers = [httpx.Response(429, headers={"Retry-After": "2"}, json={"errors": ["Too many requests"]}),
               httpx.Response(200, json=[1])]
    sleeps = []
    c = client_for(lambda r: answers.pop(0), sleeps)
    assert c.get("/organizations") == [1]
    assert 2.0 in sleeps
    assert c.calls == 2


def test_429_retries_are_bounded_and_waits_are_capped():
    sleeps = []
    c = client_for(lambda r: httpx.Response(429, headers={"Retry-After": "600"}), sleeps)
    with pytest.raises(ApiError) as e:
        c.get("/organizations")
    assert e.value.status == 429
    assert c.calls == MAX_RETRIES + 1
    waits = [s for s in sleeps if s >= 1.0]
    assert waits and max(waits) == MAX_RETRY_AFTER


def test_server_errors_retry_a_few_times():
    c = client_for(lambda r: httpx.Response(503))
    with pytest.raises(ApiError) as e:
        c.get("/organizations")
    assert e.value.status == 503
    assert c.calls == 4


def test_timeouts_are_retried_then_reported():
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)
    c = client_for(boom)
    with pytest.raises(ApiError) as e:
        c.get("/organizations")
    assert e.value.status is None
    assert c.calls == 4


def test_client_has_timeouts():
    c = client_for(ok)
    assert c._http.timeout.read == 30.0
    assert c._http.timeout.connect == 10.0


def test_rate_limiter_allows_at_most_five_a_second():
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    limiter = RateLimiter(clock=lambda: now[0], sleep=sleep)
    starts = []
    for _ in range(11):
        limiter.wait()
        starts.append(now[0])
    assert starts[-1] - starts[0] >= 2.0 - 1e-9
    for a, b in zip(starts, starts[5:], strict=False):
        assert b - a >= 1.0 - 1e-9


def test_client_uses_the_rate_limiter():
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    c = ReadOnlyClient(FAKE_KEY, BASE, transport=httpx.MockTransport(ok),
                       limiter=RateLimiter(clock=lambda: now[0], sleep=sleep), sleep=sleep)
    for _ in range(6):
        c.get("/organizations")
    assert now[0] >= 1.0 - 1e-9


def test_get_all_follows_link_header_and_joins_pages():
    def handler(request):
        if request.url.params.get("startingAfter"):
            return httpx.Response(200, json=[3])
        return httpx.Response(200, json=[1, 2],
                              headers={"Link": f"<{BASE}/x?startingAfter=2>; rel=next, <{BASE}/x>; rel=first"})
    assert client_for(handler).get_all("/x", {"perPage": 2}) == [1, 2, 3]


def test_get_all_joins_items_of_wrapped_pages():
    def handler(request):
        if request.url.params.get("startingAfter"):
            return httpx.Response(200, json={"items": [3], "meta": {}})
        return httpx.Response(200, json={"items": [1, 2], "meta": {"counts": 3}},
                              headers={"Link": f"<{BASE}/x?startingAfter=2>; rel=next"})
    assert client_for(handler).get_all("/x")["items"] == [1, 2, 3]


def test_key_is_never_sent_to_another_domain_by_a_paging_link():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(200, json=[1], headers={"Link": "<https://evil.example/x?startingAfter=1>; rel=next"})
    with pytest.raises(ApiError):
        client_for(handler).get_all("/x")
    assert seen == ["api.meraki.com"]


def test_redirects_are_followed_only_within_the_meraki_domain():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "api.meraki.com":
            return httpx.Response(307, headers={"Location": "https://n42.meraki.com/api/v1/organizations"})
        if request.url.host == "n42.meraki.com":
            return httpx.Response(200, json=[1])
        return httpx.Response(500)
    assert client_for(handler).get("/organizations") == [1]
    assert seen == ["api.meraki.com", "n42.meraki.com"]

    def bad(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
    seen.clear()
    with pytest.raises(ApiError):
        client_for(bad).get("/organizations")
    assert seen == ["api.meraki.com"]


def test_redact_headers_hides_credentials():
    out = redact_headers({"Authorization": f"Bearer {FAKE_KEY}", "X-Cisco-Meraki-API-Key": FAKE_KEY, "Accept": "x"})
    assert FAKE_KEY not in str(out)
    assert out["Accept"] == "x"


def test_debug_log_never_shows_the_key(caplog):
    c = client_for(ok)
    with caplog.at_level(logging.DEBUG, logger="dejavault_export"):
        c.get("/organizations")
    text = caplog.text
    assert "GET" in text and "<redacted>" in text
    assert FAKE_KEY not in text
    assert "authorization" in text.lower()


def test_errors_carry_status_and_meraki_message():
    c = client_for(lambda r: httpx.Response(400, json={"errors": ["Not supported"]}))
    with pytest.raises(ApiError) as e:
        c.get("/networks/N_1/switch/stp")
    assert e.value.status == 400 and e.value.errors == ["Not supported"]
    assert FAKE_KEY not in str(e.value)


def test_get_all_stops_when_a_link_points_back_at_a_page_already_read():
    def handler(request):
        return httpx.Response(200, json=[1], headers={"Link": f"<{BASE}/x?perPage=3>; rel=next"})
    c = client_for(handler)
    assert c.get_all("/x", {"perPage": 3}) == [1]
    assert c.calls == 1


def test_get_all_can_follow_prev():
    def handler(request):
        if request.url.params.get("endingBefore"):
            return httpx.Response(200, json=[2], headers={"Link": f"<{BASE}/x?endingBefore=b>; rel=prev"})
        return httpx.Response(200, json=[1], headers={"Link": f"<{BASE}/x?startingAfter=a>; rel=next, "
                                                              f"<{BASE}/x?endingBefore=b>; rel=prev"})
    assert client_for(handler).get_all("/x", follow="prev") == [1, 2]


# ---- review fixes ----

@pytest.mark.parametrize(("base", "url", "allowed"), [
    ("https://api.meraki.com/api/v1", "https://api.meraki.com/api/v1/x", True),
    ("https://api.meraki.com/api/v1", "https://n42.meraki.com/api/v1/x", True),
    ("https://api.meraki.com/api/v1", "https://evilmeraki.com/x", False),
    ("https://api.meraki.com/api/v1", "https://meraki.com.evil.example/x", False),
    ("https://api.meraki.com/api/v1", "https://api.meraki.ca/x", False),
    ("https://api.meraki.com/api/v1", "http://api.meraki.com/x", False),
    ("https://api.meraki.com/api/v1", "https://api.meraki.com:8443/x", False),
    ("https://api.gov-meraki.com/api/v1", "https://n1.gov-meraki.com/x", True),
    ("https://api.meraki.cn/api/v1", "https://n1.meraki.cn/x", True),
    ("https://api.example.co.uk/v1", "https://api.example.co.uk/x", True),
    ("https://api.example.co.uk/v1", "https://other.co.uk/x", False),
    ("https://api.example.co.uk/v1", "https://x.example.co.uk/x", False),
    ("https://10.0.0.1:8443/v1", "https://10.0.0.1:8443/x", True),
    ("https://10.0.0.1:8443/v1", "https://10.0.0.10:8443/x", False),
    ("https://10.0.0.1:8443/v1", "https://10.0.0.1/x", False),
])
def test_key_goes_only_to_the_base_host_or_its_meraki_domain(base, url, allowed):
    c = ReadOnlyClient(FAKE_KEY, base, transport=httpx.MockTransport(ok), sleep=lambda s: None)
    assert c._allowed(url) is allowed


def test_refused_host_gets_no_request_at_all():
    seen = []
    c = ReadOnlyClient(FAKE_KEY, BASE, transport=httpx.MockTransport(lambda r: seen.append(r) or ok(r)),
                       sleep=lambda s: None)
    with pytest.raises(ApiError):
        c._send("GET", "https://other.co.uk/x")
    assert seen == []


def test_link_header_with_a_comma_inside_a_url():
    def handler(request):
        if request.url.params.get("startingAfter"):
            return httpx.Response(200, json=[2])
        return httpx.Response(200, json=[1], headers={
            "Link": f'<{BASE}/x?tags=a,b&startingAfter=k>; rel="next", <{BASE}/x?tags=a,b>; rel=first'})
    seen = []
    c = client_for(lambda r: seen.append(str(r.url)) or handler(r))
    assert c.get_all("/x", {"tags": "a,b"}) == [1, 2]
    assert "startingAfter=k" in seen[1] and "tags=a" in seen[1]


def test_a_link_back_to_an_earlier_page_is_a_loop_and_fails():
    def handler(request):
        if request.url.params.get("startingAfter") == "2":
            return httpx.Response(200, json=[3], headers={"Link": f"<{BASE}/x?perPage=2>; rel=next"})
        return httpx.Response(200, json=[1, 2], headers={"Link": f"<{BASE}/x?startingAfter=2&perPage=2>; rel=next"})
    with pytest.raises(ApiError) as e:
        client_for(handler).get_all("/x", {"perPage": 2})
    assert "earlier page" in str(e.value)


def test_a_link_to_the_current_page_in_another_order_or_encoding_ends_the_walk():
    def handler(request):
        if request.url.params.get("endingBefore"):
            return httpx.Response(200, json=[2], headers={
                "Link": f"<{BASE}/x?perPage=2&endingBefore=2026-11-28T19%3A09%3A04Z>; rel=prev"})
        return httpx.Response(200, json=[1],
                              headers={"Link": f"<{BASE}/x?endingBefore=2026-11-28T19:09:04Z&perPage=2>; rel=prev"})
    c = client_for(handler)
    assert c.get_all("/x", {"perPage": 2}, follow="prev") == [1, 2]
    assert c.calls == 2


def test_proxy_comes_from_the_environment(monkeypatch):
    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    from dejavault_export.client import proxy_for
    assert proxy_for(BASE) is None
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert proxy_for(BASE) == "http://proxy.example:3128"
    monkeypatch.setenv("NO_PROXY", ".meraki.com")
    assert proxy_for(BASE) is None
    monkeypatch.delenv("NO_PROXY")
    c = ReadOnlyClient(FAKE_KEY, BASE, sleep=lambda s: None)
    assert c.proxy == "http://proxy.example:3128"
    assert c._http.trust_env is False, "httpx's own proxy transports would skip GetOnlyTransport"
    assert isinstance(c._http._transport, GetOnlyTransport)
    assert not [t for t in c._http._mounts.values() if t is not None]


def test_proxy_is_handed_to_the_transport_as_an_httpx_proxy(monkeypatch):
    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    seen = {}
    real = httpx.HTTPTransport

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(httpx, "HTTPTransport", spy)
    ReadOnlyClient(FAKE_KEY, BASE, sleep=lambda s: None)
    assert isinstance(seen["proxy"], httpx.Proxy)
    assert str(seen["proxy"].url) == "http://proxy.example:3128"


def test_write_refused_keeps_its_1_0_0_name():
    from dejavault_export.client import WriteRefusedError
    assert WriteRefused is WriteRefusedError
