from __future__ import annotations

import httpx

from alysis_code.llm.http_pool import ProviderHTTPPool


def test_pooled_httpx_accepts_unmodified_box_proxy_environment(monkeypatch):
    proxy = "http://127.0.0.1:3128"
    bypass = "127.0.0.1,localhost,::1,[::1]"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy)
        monkeypatch.setenv(name.lower(), proxy)
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("no_proxy", bypass)
    seen = []

    def sent(transport, request):
        seen.append((str(request.url), type(transport._pool).__name__ == "HTTPProxy"))
        return httpx.Response(200, json={"output": []})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sent)
    pool = ProviderHTTPPool()
    try:
        with pool.lease(scope="box", timeout=httpx.Timeout(2)) as client:
            assert client.get("https://[::1]/responses").status_code == 200
            assert client.get("https://public.example/responses").status_code == 200
        with pool.lease(scope="box", timeout=httpx.Timeout(2)) as reused:
            assert reused is client
    finally:
        pool.close()
    assert seen == [
        ("https://[::1]/responses", False),
        ("https://public.example/responses", True),
    ]
