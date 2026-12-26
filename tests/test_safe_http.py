from __future__ import annotations

import asyncio
import gzip
import socket
import time
import zlib

import httpx
import pytest

from alysis_code.safety import SafeHttpError, safe_http_request
from alysis_code.safety import safe_http as safe_http_mod


def _run(coro: object) -> httpx.Response:
    return asyncio.run(coro)  # type: ignore[arg-type]


def _mock_getaddrinfo(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]) -> None:
    def fake_getaddrinfo(host: str, port: int, *args: object, **kwargs: object) -> list[object]:
        del args, kwargs
        addresses = mapping[str(host)]
        family = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (address, port)) for address in addresses]

    monkeypatch.setattr(safe_http_mod.socket, "getaddrinfo", fake_getaddrinfo)


def _use_transport(monkeypatch: pytest.MonkeyPatch, transport: httpx.AsyncBaseTransport) -> None:
    real_client = safe_http_mod.EnvProxyAsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(safe_http_mod, "EnvProxyAsyncClient", _Client)


@pytest.mark.parametrize(
    "scheme",
    ["file", "gopher", "data", "about", "javascript", "ftp", "ssh"],
)
def test_safe_http_request_rejects_unsupported_schemes(scheme: str) -> None:
    with pytest.raises(SafeHttpError, match="Unsupported URL scheme"):
        _run(safe_http_request("GET", f"{scheme}://example.com/resource"))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::",
        "ff00::1",
    ],
)
def test_safe_http_request_rejects_denied_address_ranges(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"blocked.test": [address]})

    with pytest.raises(SafeHttpError, match="denied address"):
        _run(safe_http_request("GET", "http://blocked.test/resource"))


def test_safe_http_request_rejects_when_any_resolved_address_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"mixed.test": ["93.184.216.34", "127.0.0.1"]})

    with pytest.raises(SafeHttpError, match="127.0.0.1"):
        _run(safe_http_request("GET", "http://mixed.test/resource"))


def test_safe_http_request_connects_to_resolved_ip_and_preserves_host_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "example.com"
        return httpx.Response(200, json={"ok": True})

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "http://example.com/path?q=1"))

    assert response.status_code == 200
    assert response.url == "http://example.com/path?q=1"
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
def test_an_address_that_cannot_be_reached_gives_way_to_the_sites_next_one(
    monkeypatch: pytest.MonkeyPatch, failure: type[httpx.TransportError]
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["2606:2800:220::1", "93.184.216.34"]})
    asked: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.host, request.headers["host"]))
        if request.url.host == "2606:2800:220::1":
            raise failure("no way there", request=request)
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "http://example.com/path"))

    assert response.text == "done"
    assert response.url == "http://example.com/path"
    assert asked == [("2606:2800:220::1", "example.com"), ("93.184.216.34", "example.com")]


def test_a_site_that_is_gone_takes_no_longer_with_many_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses = [f"93.184.216.{number}" for number in range(1, 9)]
    _mock_getaddrinfo(monkeypatch, {"example.com": addresses})
    asked: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        await asyncio.sleep(request.extensions["timeout"]["connect"])
        raise httpx.ConnectTimeout("no way there", request=request)

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    started = time.monotonic()
    with pytest.raises(httpx.ConnectTimeout):
        _run(safe_http_request("GET", "http://example.com/path", timeout=1.0))
    assert time.monotonic() - started < 4
    assert asked == addresses


def test_a_request_the_site_received_is_not_sent_to_its_next_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34", "93.184.216.35"]})
    asked: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        raise httpx.ReadTimeout("no answer", request=request)

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(httpx.ReadTimeout):
        _run(safe_http_request("POST", "http://example.com/path", content=b"once"))
    assert asked == ["93.184.216.34"]


def test_safe_http_request_preserves_https_hostname_for_sni(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.com"
        assert request.headers["host"] == "example.com"
        return httpx.Response(200, json={"ok": True})

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "https://example.com/path?q=1"))

    assert response.status_code == 200
    assert response.url == "https://example.com/path?q=1"
    assert response.json() == {"ok": True}


def test_safe_http_request_defaults_accept_encoding_to_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, json={"ok": True})

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "https://example.com/path"))

    assert response.json() == {"ok": True}


def test_safe_http_request_preserves_explicit_accept_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "gzip"
        return httpx.Response(200, json={"ok": True})

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(
        safe_http_request(
            "GET",
            "https://example.com/path",
            headers={"Accept-Encoding": "gzip"},
        )
    )

    assert response.json() == {"ok": True}


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("truncate", [False, True])
def test_a_body_compressed_although_identity_was_asked_is_read_once_decoded(
    monkeypatch: pytest.MonkeyPatch, encoding: str, truncate: bool
) -> None:
    # A cache served its compressed copy to a request that asked for Accept-Encoding: identity.
    # The body was decoded while it was read, then the response rebuilt from it kept the
    # Content-Encoding header and was decoded again, so every such page failed to read.
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})
    page = "<!DOCTYPE html><title>Καιρός</title><p>Lyon : 5 à 10 °C, très nuageux.</p>".encode()
    body = gzip.compress(page) if encoding == "gzip" else zlib.compress(page)

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={
                "content-encoding": encoding,
                "content-length": str(len(body)),
                "content-type": "text/html; charset=utf-8",
            },
            content=body,
        )

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "https://example.com/path", truncate=truncate))

    assert response.content == page
    assert "content-encoding" not in response.headers
    assert response.text.startswith("<!DOCTYPE html>")


def test_safe_http_request_wraps_invalid_compressed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "application/json"},
            content=b'{"ok": true}',
        )

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(SafeHttpError, match="Response decompression failed"):
        _run(safe_http_request("GET", "https://example.com/path"))


def test_safe_http_request_validates_redirect_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_getaddrinfo(
        monkeypatch,
        {
            "example.com": ["93.184.216.34"],
            "next.test": ["93.184.216.35"],
        },
    )
    seen_hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.headers["host"])
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"Location": "http://next.test/final"})
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    response = _run(safe_http_request("GET", "http://example.com/start"))

    assert response.text == "done"
    assert response.url == "http://next.test/final"
    assert seen_hosts == ["example.com", "next.test"]


@pytest.mark.parametrize("literal", [True, False])
@pytest.mark.parametrize("prefix", ["::ffff:", "64:ff9b::"])
@pytest.mark.parametrize("destination", ["127.0.0.1", "169.254.169.254", "192.168.1.1"])
def test_a_redirect_to_a_private_address_is_refused_in_its_ipv6_spelling(
    monkeypatch: pytest.MonkeyPatch, prefix: str, destination: str, literal: bool
) -> None:
    address = prefix + destination
    _mock_getaddrinfo(
        monkeypatch,
        {"example.com": ["93.184.216.34"], "inside.test": [address], address: [address]},
    )
    asked: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["host"])
        return httpx.Response(
            302, headers={"Location": f"http://[{address}]/" if literal else "http://inside.test/"}
        )

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(SafeHttpError, match="denied address"):
        _run(safe_http_request("GET", "http://example.com/start"))
    assert asked == ["example.com"]


def test_a_redirect_through_nat64_to_a_public_address_is_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_getaddrinfo(
        monkeypatch, {"example.com": ["93.184.216.34"], "next.test": ["64:ff9b::5db8:d823"]}
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"Location": "http://next.test/final"})
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    assert _run(safe_http_request("GET", "http://example.com/start")).text == "done"


@pytest.mark.parametrize(
    ("location", "keeps_key"),
    [
        ("https://api.example.com/v2/search", True),
        ("/v2/search", True),
        ("https://other.test/search", False),
        ("https://api.example.com:8443/search", False),
        ("http://api.example.com/search", False),
    ],
)
def test_a_redirect_to_another_site_does_not_get_the_key(
    monkeypatch: pytest.MonkeyPatch, location: str, keeps_key: bool
) -> None:
    _mock_getaddrinfo(
        monkeypatch, {"api.example.com": ["93.184.216.34"], "other.test": ["93.184.216.35"]}
    )
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(307, headers={"Location": location})
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))
    keys = {"Authorization": "Bearer made-up", "X-API-Key": "made-up", "x-goog-api-key": "made-up"}

    _run(
        safe_http_request(
            "GET", "https://api.example.com/search", headers={**keys, "User-Agent": "test"}
        )
    )

    first, second = requests
    assert all(name in first.headers for name in keys)
    assert [name in second.headers for name in keys] == [keeps_key] * len(keys)
    assert second.headers["user-agent"] == "test"


@pytest.mark.parametrize(
    ("status", "location", "repeated"),
    [
        (307, "https://api.example.com/v2/search", True),
        (307, "https://other.test/search", False),
        (308, "https://other.test/search", False),
    ],
)
@pytest.mark.parametrize("body", [{"json": {"api_key": "made-up"}}, {"content": b"code=made-up"}])
def test_a_redirect_to_another_site_does_not_get_what_the_request_holds(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    location: str,
    repeated: bool,
    body: dict[str, object],
) -> None:
    _mock_getaddrinfo(
        monkeypatch, {"api.example.com": ["93.184.216.34"], "other.test": ["93.184.216.35"]}
    )
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, headers={"Location": location})
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))
    request = safe_http_request("POST", "https://api.example.com/search", **body)  # type: ignore[arg-type]

    if repeated:
        assert _run(request).text == "done"
        assert requests[1].content == requests[0].content
    else:
        with pytest.raises(SafeHttpError, match="sends this request on to another site"):
            _run(request)
        assert len(requests) == 1


def test_a_redirect_from_http_to_https_keeps_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_getaddrinfo(monkeypatch, {"api.example.com": ["93.184.216.34"]})
    keys: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization"))
        if len(keys) == 1:
            return httpx.Response(308, headers={"Location": "https://api.example.com/search"})
        return httpx.Response(200, text="done")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    _run(
        safe_http_request(
            "GET", "http://api.example.com/search", headers={"Authorization": "Bearer made-up"}
        )
    )
    assert keys == ["Bearer made-up"] * 2


def test_safe_http_request_enforces_redirect_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://example.com/again"})

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(SafeHttpError, match="Too many redirects"):
        _run(safe_http_request("GET", "http://example.com/start", max_redirects=1))


def test_safe_http_request_enforces_max_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"abcdef")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(SafeHttpError, match="max_bytes=3"):
        _run(safe_http_request("GET", "http://example.com/resource", max_bytes=3))


def test_safe_http_request_preserves_httpx_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_getaddrinfo(monkeypatch, {"example.com": ["93.184.216.34"]})

    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    _use_transport(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(httpx.ReadTimeout):
        _run(safe_http_request("GET", "http://example.com/resource", timeout=0.01))
