from __future__ import annotations

import os

import httpx
import pytest

from alysis_code.cancellation import InteractiveCancellationToken
from alysis_code.llm.cancellable_http import (
    cancellation_aware_httpx_client,
    provider_httpx_client,
)


@pytest.mark.parametrize("async_path", [False, True])
@pytest.mark.parametrize("loopback", ["::1,[::1]", "[::1]", "[::1]:8787"])
def test_provider_httpx_accepts_unmodified_bracketed_ipv6_no_proxy(
    monkeypatch, async_path, loopback
):
    no_proxy = f"127.0.0.1,localhost,{loopback},[2001:db8::7]:8443,.allowed.example"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:3128")
        monkeypatch.setenv(name.lower(), "http://127.0.0.1:3128")
    monkeypatch.setenv("NO_PROXY", no_proxy)
    monkeypatch.setenv("no_proxy", no_proxy)
    got = []
    closed = set()

    def sent(transport, request):
        # Both routes still go through HTTPX’s selection. Intercept the selected
        # transport at the point where it would open a socket.
        got.append((str(request.url), type(transport._pool).__name__ == "HTTPProxy"))
        return httpx.Response(200, json={"output": []})

    async def sent_async(transport, request):
        got.append((str(request.url), type(transport._pool).__name__ == "AsyncHTTPProxy"))
        return httpx.Response(200, json={"output": []})

    exit_sync = httpx.HTTPTransport.__exit__
    exit_async = httpx.AsyncHTTPTransport.__aexit__

    def closed_sync(transport, *args):
        closed.add(id(transport))
        return exit_sync(transport, *args)

    async def closed_async(transport, *args):
        closed.add(id(transport))
        return await exit_async(transport, *args)

    monkeypatch.setattr(httpx.HTTPTransport, "__exit__", closed_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__aexit__", closed_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sent)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", sent_async)

    expected = [
        ("http://127.0.0.1:8787/responses", False),
        ("http://localhost:8787/responses", False),
        ("http://[::1]:8787/responses", False),
        ("https://[::1]:8787/responses", False),
        ("http://[::1]:8788/responses", loopback == "[::1]:8787"),
        ("https://[::1]/responses", loopback == "[::1]:8787"),
        ("https://[::2]:8787/responses", True),
        ("https://[2001:db8::7]:8443/responses", False),
        ("https://[2001:db8::7]:9443/responses", True),
        ("https://[2001:db8::8]:8443/responses", True),
        ("https://api.allowed.example/responses", False),
        ("https://allowed.example/responses", True),
        ("https://localhost.example/responses", True),
        ("https://public.example/responses", True),
    ]
    ctx = (
        cancellation_aware_httpx_client(
            timeout_s=2, transport=None, cancellation_token=InteractiveCancellationToken()
        )
        if async_path
        else provider_httpx_client(timeout=2)
    )
    with ctx as client:
        for url, _ in expected:
            assert client.post(url, json={"input": []}).status_code == 200
    assert got == expected
    assert closed
    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == no_proxy


@pytest.mark.parametrize("malformed", ["[::1]:not-a-port", "[::1]:8443/path", "[bad]:443"])
def test_provider_proxy_compat_does_not_turn_malformed_brackets_into_bypass(malformed):
    from alysis_code.llm.httpx_proxy_compat import _literal_pattern

    pattern = f"all://*{malformed}"
    assert _literal_pattern(pattern) == pattern
