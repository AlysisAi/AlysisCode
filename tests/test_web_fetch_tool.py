from __future__ import annotations

import asyncio
import json
import socket
import ssl
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

import alysis_code.tools.web as web_mod


@pytest.mark.parametrize("prefix", ["64:ff9b::", "::ffff:"])
@pytest.mark.parametrize(
    "destination",
    [
        "8.8.8.8",
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "192.168.1.1",
        "100.64.0.1",
        "224.1.1.1",
        "240.0.0.1",
    ],
)
def test_owl_translated_fetch_checks_ipv4_on_literals_and_dns(prefix, destination):
    address = prefix + destination
    for url in (f"https://[{address}]/", "https://vite.dev/"):

        def validate(url=url):
            web_mod._validate_fetch_target(url, resolver=lambda *_: ["1.1.1.1", address])

        if destination == "8.8.8.8":
            validate()
        else:
            with pytest.raises(web_mod.WebFetchError):
                validate()


def test_owl_local_use_translation_stays_blocked():
    with pytest.raises(web_mod.WebFetchError):
        web_mod._validate_fetch_target(
            "https://vite.dev/", resolver=lambda *_: ["64:ff9b:1::808:808"]
        )


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "[::ffff:127.0.0.1]", "[64:ff9b::a9fe:a9fe]", "100.100.100.200", "100.64.0.1"],
)
def test_web_fetch_checks_a_redirect_like_the_first_address(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if len(asked) > 1:
            return httpx.Response(200, text="not for the web")
        return httpx.Response(302, headers={"Location": f"http://{address}/latest/"})

    monkeypatch.setattr(
        web_mod,
        "_resolve_host_addresses",
        lambda host, _port: ["93.184.216.34"] if host == "docs.example.com" else [host],
    )
    with pytest.raises(web_mod.WebFetchError, match="Blocked URL host") as excinfo:
        web_mod.web_fetch(url="http://docs.example.com/", transport=httpx.MockTransport(handler))
    assert excinfo.value.recoverable is True
    assert asked == ["docs.example.com"]


def test_web_fetch_html_extracts_title_and_readable_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://docs.example.com/spec"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=(
                "<html><head><title>Spec Title</title></head><body>"
                "<h1>API</h1><p>Important details.</p>"
                "<script>ignored()</script></body></html>"
            ),
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://docs.example.com/spec",
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == "https://docs.example.com/spec"
    assert out["final_url"] == "https://docs.example.com/spec"
    assert out["status_code"] == 200
    assert out["content_type"] == "text/html"
    assert out["title"] == "Spec Title"
    assert "API" in out["content"]
    assert "Important details." in out["content"]
    assert "ignored()" not in out["content"]
    assert out["truncated"] is False
    assert out["backend"] == "httpx"


@pytest.mark.parametrize(
    ("target", "fragment"),
    [
        ('<h2 id="東京">', "%E6%9D%B1%E4%BA%AC"),
        ("<a name='τιμές'></a>", "τιμές"),
        ('<div title="x > y" id="a&amp;b">', "a%26b"),
    ],
)
def test_fetch_starts_at_a_linked_section_before_clipping(monkeypatch, target, fragment):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    url = "https://docs.example.com/guide?q=1"

    def handler(request):
        assert str(request.url) == url
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=f"<head><title>Guide</title></head><script>{target}wrong</script>\n"
            f"<p>{'intro ' * 60}</p>\n<section>{target}Διαδρομές</section>",
        )

    transport = httpx.MockTransport(handler)
    result = web_mod.web_fetch(url=url + "#" + fragment, max_chars=32, transport=transport)
    assert result["title"] == "Guide"
    assert result["content"] == "Διαδρομές"
    assert result["fragment_found"] and result["truncated"]
    missing = web_mod.web_fetch(url=url + "#absent", max_chars=32, transport=transport)
    assert missing["content"].startswith("intro")
    assert not missing["fragment_found"]


def test_link_to_first_section_does_not_report_truncation(monkeypatch):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/html"}, text='<h2 id="start">Intro</h2>'
        )
    )
    result = web_mod.web_fetch(url="https://docs.example.com/#start", transport=transport)
    assert result["content"] == "Intro"
    assert result["fragment_found"] and not result["truncated"]


def test_web_fetch_preserves_valid_parenthesized_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://docs.example.com/Function_(mathematics)"
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="balanced path content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://docs.example.com/Function_(mathematics)",
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == "https://docs.example.com/Function_(mathematics)"
    assert out["final_url"] == "https://docs.example.com/Function_(mathematics)"
    assert out["content"] == "balanced path content"
    assert "raw_input_url" not in out


def test_web_fetch_preserves_legal_trailing_parenthesis_in_structured_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_url = "https://docs.example.com/path?x=a)"

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == clean_url
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="trailing parenthesis content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url=clean_url,
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == clean_url
    assert out["final_url"] == clean_url
    assert out["content"] == "trailing parenthesis content"
    assert "raw_input_url" not in out


def test_web_fetch_preserves_bracket_query_params_in_structured_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_url = "https://docs.example.com/path?foo[bar]=1"

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == clean_url
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="bracket query content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url=clean_url,
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == clean_url
    assert out["final_url"] == clean_url
    assert out["content"] == "bracket query content"
    assert "raw_input_url" not in out


@pytest.mark.parametrize("suffix", [":", ";", ".", ","])
def test_web_fetch_preserves_structured_trailing_punctuation_in_network_request(
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    clean_url = f"https://docs.example.com/path{suffix}"

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == clean_url
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="structured punctuation content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url=clean_url,
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == clean_url
    assert out["final_url"] == clean_url
    assert out["content"] == "structured punctuation content"
    assert "raw_input_url" not in out


def test_web_fetch_preserves_legal_trailing_exclamation_in_structured_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_url = "https://docs.example.com/Yahoo!"

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == clean_url
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="exclamation content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url=clean_url,
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == clean_url
    assert out["final_url"] == clean_url
    assert out["content"] == "exclamation content"
    assert "raw_input_url" not in out


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("(https://docs.example.com/spec)", "https://docs.example.com/spec"),
        ('https://docs.example.com/spec"', "https://docs.example.com/spec"),
        ("`https://docs.example.com/spec`", "https://docs.example.com/spec"),
        ("*https://docs.example.com/spec*", "https://docs.example.com/spec"),
        ("**https://docs.example.com/spec**", "https://docs.example.com/spec"),
        ("_https://docs.example.com/spec_", "https://docs.example.com/spec"),
        ("__https://docs.example.com/spec__", "https://docs.example.com/spec"),
    ],
)
def test_web_fetch_canonicalizes_wrappers_and_trailing_punctuation_before_network_request(
    monkeypatch: pytest.MonkeyPatch,
    raw_url: str,
    expected_url: str,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == expected_url
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="canonical content",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url=raw_url,
        transport=httpx.MockTransport(handler),
    )

    assert out["url"] == expected_url
    assert out["final_url"] == expected_url
    assert out["content"] == "canonical content"
    assert out["raw_input_url"] == raw_url


def test_web_fetch_sends_browser_like_text_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert "Mozilla/5.0" in request.headers["user-agent"]
        assert "text/html" in request.headers["accept"]
        assert "application/json" in request.headers["accept"]
        assert request.headers["accept-language"].startswith("en-US")
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="ok",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://docs.example.com/spec",
        transport=httpx.MockTransport(handler),
    )

    assert out["content"] == "ok"


def test_web_fetch_json_returns_readable_decoded_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json; charset=utf-8"},
            content=b'{"ok":true,"items":[1,2]}',
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://api.example.com/data",
        transport=httpx.MockTransport(handler),
    )

    assert out["status_code"] == 200
    assert out["content_type"] == "application/json"
    assert out["title"] == ""
    assert '"ok": true' in out["content"]
    assert '"items": [' in out["content"]
    assert out["backend"] == "httpx"


def test_web_fetch_follows_redirects_and_reports_final_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://example.com/start":
            return httpx.Response(302, headers={"location": "/next"})
        if url == "https://example.com/next":
            return httpx.Response(301, headers={"location": "https://docs.example.com/final"})
        if url == "https://docs.example.com/final":
            return httpx.Response(
                200,
                headers={"content-type": "text/plain; charset=utf-8"},
                text="final content",
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://example.com/start",
        transport=httpx.MockTransport(handler),
    )

    assert out["status_code"] == 200
    assert out["final_url"] == "https://docs.example.com/final"
    assert out["content_type"] == "text/plain"
    assert "final content" in out["content"]


def test_web_fetch_revalidates_redirect_target(monkeypatch: pytest.MonkeyPatch) -> None:
    call_count = 0

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert str(request.url) == "https://example.com/start"
        return httpx.Response(302, headers={"location": "http://127.0.0.1/internal"})

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="Blocked URL host"):
        web_mod.web_fetch(
            url="https://example.com/start",
            transport=httpx.MockTransport(handler),
        )

    assert call_count == 1


def test_web_fetch_max_chars_truncation_sets_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            text="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    out = web_mod.web_fetch(
        url="https://docs.example.com/long",
        max_chars=12,
        transport=httpx.MockTransport(handler),
    )

    assert len(out["content"]) == 12
    assert out["truncated"] is True


def test_web_fetch_rejects_non_http_scheme() -> None:
    with pytest.raises(web_mod.WebFetchError, match="Unsupported URL scheme"):
        web_mod.web_fetch(url="ftp://example.com/spec")


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.7/",
        "http://169.254.1.2/",
        "http://224.0.0.1/",
        "http://0.0.0.0/",
        "http://240.0.0.1/",
        "http://169.254.169.254/",
        "http://100.100.100.200/",
    ],
)
def test_web_fetch_rejects_local_and_special_hosts(url: str) -> None:
    with pytest.raises(web_mod.WebFetchError, match="Blocked URL host"):
        web_mod.web_fetch(url=url)


def test_web_fetch_rejects_hostname_resolving_only_to_blocked_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1", "10.0.0.5"]

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="resolved to blocked/local address"):
        web_mod.web_fetch(
            url="https://internal.example/spec",
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, text="ok")),
        )


def test_web_fetch_rejects_unsupported_binary_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/octet-stream"},
            content=b"\x00\x01\x02\x03",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="Unsupported content type"):
        web_mod.web_fetch(
            url="https://example.com/blob.bin",
            transport=httpx.MockTransport(handler),
        )


def test_web_fetch_http_error_status_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            headers={"content-type": "text/plain"},
            text="not found",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="HTTP error 404") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/missing",
            transport=httpx.MockTransport(handler),
        )
    # The site answered, so the failure is URL-specific: the model must be able
    # to recover by picking a different source instead of losing web tools for
    # the rest of the turn.
    assert excinfo.value.recoverable is True


def test_web_fetch_read_timeout_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(
        web_mod.WebFetchError,
        match=r"timed out during response read .*overall=10s",
    ) as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/slow",
            transport=httpx.MockTransport(handler),
        )
    # The connection was up (a stalled connect raises ConnectTimeout), so this
    # host is slow or stalling bots: one such site must not cost web tools for
    # the rest of the turn.
    assert excinfo.value.recoverable is True
    assert excinfo.value.remote_site_reason == "site didn't respond"
    assert excinfo.value.blocked_by_remote_site is False
    assert "do not retry this host" in str(excinfo.value)


def test_web_fetch_connect_timeout_stays_unrecoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="connection setup") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/slow",
            transport=httpx.MockTransport(handler),
        )
    # A connect that never completes looks the same as a network outage.
    assert excinfo.value.recoverable is False
    assert excinfo.value.site_unreached is True
    assert excinfo.value.remote_site_reason == ""


def _raise_chained(outer: type[httpx.TransportError], message: str, cause: BaseException):
    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise cause
        except BaseException as exc:
            raise outer(message, request=request) from exc

    return handler


@pytest.mark.parametrize(
    ("handler", "expected_reason"),
    [
        pytest.param(
            _raise_chained(
                httpx.ConnectError,
                "certificate verify failed: unable to get local issuer certificate",
                ssl.SSLCertVerificationError(1, "certificate verify failed"),
            ),
            "site's certificate couldn't be verified",
            id="untrusted-certificate",
        ),
        pytest.param(
            _raise_chained(
                httpx.ConnectError,
                "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure",
                ssl.SSLError(1, "sslv3 alert handshake failure"),
            ),
            "secure connection to the site failed",
            id="tls-handshake-failure",
        ),
        pytest.param(
            _raise_chained(
                httpx.ReadError,
                "[Errno 104] Connection reset by peer",
                ConnectionResetError(104, "Connection reset by peer"),
            ),
            "site closed the connection",
            id="connection-reset",
        ),
        pytest.param(
            _raise_chained(
                httpx.RemoteProtocolError,
                "Server disconnected without sending a response.",
                EOFError(),
            ),
            "site closed the connection",
            id="server-disconnected",
        ),
        pytest.param(
            _raise_chained(
                httpx.RemoteProtocolError,
                "illegal status line: bytearray(b'garbage')",
                ValueError("bad status line"),
            ),
            "site sent an invalid response",
            id="invalid-response",
        ),
    ],
)
def test_web_fetch_transport_failures_after_reaching_the_host_are_the_sites(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    expected_reason: str,
) -> None:
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match="HTTP request failed") as excinfo:
        web_mod.web_fetch(
            url="https://legacy.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    # The host was reached and then failed on its own side: recoverable (web
    # tools stay available), named for the trace, and not a refusal.
    assert excinfo.value.recoverable is True
    assert excinfo.value.remote_site_reason == expected_reason
    assert excinfo.value.blocked_by_remote_site is False
    assert "use a different source" in str(excinfo.value)


def test_web_fetch_connect_failure_stays_unrecoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 101] Network is unreachable", request=request)

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match="Network is unreachable") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is False
    assert excinfo.value.remote_site_reason == ""


def test_web_fetch_nonexistent_host_is_recoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_such_host(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(web_mod.socket, "getaddrinfo", no_such_host)
    with pytest.raises(web_mod.WebFetchError, match="does not exist") as excinfo:
        web_mod.web_fetch(url="https://no-such-host.example.com/page")
    # A bad URL, not a DNS outage: the model can pick another source.
    assert excinfo.value.recoverable is True
    assert excinfo.value.remote_site_reason == ""


def test_web_fetch_resolver_outage_stays_unrecoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolver_down(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(web_mod.socket, "getaddrinfo", resolver_down)
    with pytest.raises(web_mod.WebFetchError, match="Failed to resolve host") as excinfo:
        web_mod.web_fetch(url="https://docs.example.com/page")
    assert excinfo.value.recoverable is False


@pytest.mark.parametrize(
    "opening",
    [
        "Η Αθήνα είναι η πρωτεύουσα της Ελλάδας.",
        "Lyon est une commune française située au confluent du Rhône.",
        "東京は日本の首都です。",
    ],
)
def test_a_page_longer_than_the_reading_limit_is_read_from_its_start(
    monkeypatch: pytest.MonkeyPatch, opening: str
) -> None:
    # A long article (a big encyclopedia page) was refused outright for being over the byte
    # limit, so nothing of it could be read. Its start is read now, marked truncated.
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    filler = "".join(f"<p>{opening} {number}</p>" for number in range(40_000))
    page = (
        f"<html><head><title>{opening[:12]}</title></head><body><main><p>{opening}</p>"
        f"{filler}</main></body></html>"
    ).encode()
    assert len(page) > 1_000_000

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"}, content=page
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    result = web_mod.web_fetch(
        url="https://docs.example.com/huge",
        max_chars=2000,
        transport=httpx.MockTransport(handler),
    )
    assert result["status_code"] == 200
    assert result["content"].startswith(opening)
    assert result["truncated"] is True


def test_a_pdf_longer_than_the_reading_limit_says_its_text_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cut PDF can't be read from its start: that stays a plain, recoverable refusal.
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.7" + b"x" * 1_100_000
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="larger than the reading limit") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/huge.pdf",
            transport=httpx.MockTransport(handler),
            read_pdf=True,
        )
    # The site responded; an oversized file is URL-specific and must not
    # disable web tools for the rest of the turn.
    assert excinfo.value.recoverable is True


def test_a_pdf_that_arrives_too_slowly_is_not_called_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"%PDF-1.7\n"
            await asyncio.Event().wait()

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _host, _port: ["93.184.216.34"])
    monkeypatch.setattr(web_mod, "_TOTAL_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(web_mod.WebFetchError, match="too slowly") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/έκθεση.pdf",
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200, headers={"content-type": "application/pdf"}, stream=SlowBody()
                )
            ),
            read_pdf=True,
        )
    assert excinfo.value.recoverable is True


def test_web_fetch_cloudflare_challenge_status_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["104.18.32.47"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={
                "content-type": "text/html; charset=utf-8",
                "cf-mitigated": "challenge",
                "server": "cloudflare",
            },
            text="<html><title>Just a moment...</title><body>Cloudflare challenge</body></html>",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="anti-bot/challenge protection") as excinfo:
        web_mod.web_fetch(
            url="https://chatgpt.com/",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is True
    assert excinfo.value.remote_site_reason == "site doesn't allow automated access"


def test_web_fetch_plain_403_marks_remote_site_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bare 403 without challenge markers still means the server itself refused
    # the client: surfaces soften it, and the model is told to change source.
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><body>Forbidden</body></html>",
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="declined automated access") as excinfo:
        web_mod.web_fetch(
            url="https://blocked.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is True
    assert excinfo.value.remote_site_reason == "site doesn't allow automated access"
    assert "do not retry this host" in str(excinfo.value)


@pytest.mark.parametrize(
    ("status_code", "message_clause", "expected_reason"),
    [
        (401, "remote site requires sign-in", "site requires sign-in"),
        (429, "remote site is rate-limiting requests", "site is rate-limiting requests"),
        (
            451,
            "remote site is unavailable for legal reasons",
            "site is unavailable for legal reasons",
        ),
        (999, "remote site declined automated access", "site doesn't allow automated access"),
    ],
)
def test_web_fetch_refusal_statuses_mark_remote_site_block(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    message_clause: str,
    expected_reason: str,
) -> None:
    # Sign-in walls, rate limits, legal blocks, and LinkedIn's 999 are the
    # server refusing this client, exactly like a 403.
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers={"content-type": "text/html"}, text="<p>no</p>")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match=message_clause) as excinfo:
        web_mod.web_fetch(
            url="https://refusing.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is True
    assert excinfo.value.remote_site_reason == expected_reason
    assert "do not retry this host" in str(excinfo.value)


@pytest.mark.parametrize(
    ("status_code", "headers", "body"),
    [
        pytest.param(
            401,
            {"server": "CloudFront", "x-datadome": "protected"},
            "<html><title>wsj.com</title><p id='cmsg'>Please enable JS and disable any ad "
            "blocker</p><script>var dd={'host':'geo.captcha-delivery.com'}</script></html>",
            id="datadome-401",
        ),
        pytest.param(
            503,
            {"server": "Server"},
            "<html><h4>Enter the characters you see below</h4><p>Sorry, we just need to make "
            "sure you're not a robot.</p><form action='/errors/validateCaptcha'></form></html>",
            id="amazon-captcha-503",
        ),
        pytest.param(
            405,
            {"x-amzn-waf-action": "captcha"},
            "<html><body><div id='captcha-container'></div></body></html>",
            id="aws-waf-405",
        ),
        pytest.param(
            503,
            {"server": "cloudflare"},
            "<html><title>Just a moment...</title><body>Checking your browser</body></html>",
            id="cloudflare-challenge-503",
        ),
    ],
)
def test_web_fetch_bot_wall_on_other_statuses_marks_remote_site_block(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    headers: dict[str, str],
    body: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code, headers={"content-type": "text/html", **headers}, text=body
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match="anti-bot/challenge protection") as excinfo:
        web_mod.web_fetch(
            url="https://walled.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is True
    assert excinfo.value.remote_site_reason == "site doesn't allow automated access"


@pytest.mark.parametrize(
    ("status_code", "headers", "body"),
    [
        pytest.param(500, {}, "<h1>Internal Server Error</h1>", id="plain-500"),
        pytest.param(
            503,
            {"server": "nginx"},
            "<h1>Down for maintenance</h1><p>We'll be back in just a moment.</p>",
            id="maintenance-503",
        ),
        pytest.param(
            522,
            {"server": "cloudflare"},
            "<title>Connection timed out | Cloudflare</title><h1>Error 522</h1>",
            id="cloudflare-origin-down-522",
        ),
        pytest.param(
            404,
            {},
            "<h1>Page not found</h1><form class='g-recaptcha'>Search</form><p>Access denied?</p>",
            id="not-found-page-mentioning-captcha",
        ),
    ],
)
def test_web_fetch_server_errors_and_missing_pages_are_not_remote_site_blocks(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    headers: dict[str, str],
    body: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code, headers={"content-type": "text/html", **headers}, text=body
        )

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match=f"HTTP error {status_code}") as excinfo:
        web_mod.web_fetch(
            url="https://broken.example.com/page",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is False
    assert excinfo.value.remote_site_reason == ""


def test_web_fetch_error_block_flag_implies_a_trace_reason() -> None:
    error = web_mod.WebFetchError("blocked", recoverable=True, blocked_by_remote_site=True)
    assert error.remote_site_reason == "site doesn't allow automated access"
    assert web_mod.WebFetchError("plain failure").remote_site_reason == ""


def test_web_fetch_http_404_is_not_a_remote_site_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers={"content-type": "text/html"}, text="nope")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="HTTP error 404") as excinfo:
        web_mod.web_fetch(
            url="https://docs.example.com/missing",
            transport=httpx.MockTransport(handler),
        )
    assert excinfo.value.recoverable is True
    assert excinfo.value.blocked_by_remote_site is False
    assert excinfo.value.remote_site_reason == ""


def test_web_fetch_rejects_hostname_with_mixed_safe_and_blocked_dns_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_count = 0

    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "127.0.0.1"]

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="resolved to blocked/local address"):
        web_mod.web_fetch(
            url="https://mixed.example/spec",
            transport=httpx.MockTransport(handler),
        )

    assert request_count == 0


def test_web_fetch_rejects_too_many_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/start"})

    monkeypatch.setattr(web_mod, "_resolve_host_addresses", fake_resolver)
    with pytest.raises(web_mod.WebFetchError, match="Too many redirects"):
        web_mod.web_fetch(
            url="https://example.com/start",
            transport=httpx.MockTransport(handler),
        )


def test_web_fetch_rejects_embedded_credentials() -> None:
    with pytest.raises(web_mod.WebFetchError, match="Embedded URL credentials"):
        web_mod.web_fetch(url="https://user:pass@example.com/spec")


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:70000/",
        "https://example.com:abc/",
    ],
)
def test_web_fetch_rejects_invalid_port_values(url: str) -> None:
    with pytest.raises(web_mod.WebFetchError, match="invalid port value"):
        web_mod.web_fetch(url=url)


def test_web_fetch_rejects_max_chars_above_cap() -> None:
    with pytest.raises(web_mod.WebFetchError, match="between 1 and 50000"):
        web_mod.web_fetch(url="https://docs.example.com/spec", max_chars=50_001)


@pytest.mark.parametrize(
    "url",
    [
        "/go/v1/abc",
        "//example.org/path",
        "https://[oops",
        "https://bad host.example",
        "https://bad..example",
    ],
)
def test_bad_addresses_are_recoverable_before_network(url, monkeypatch):
    monkeypatch.setattr(
        web_mod, "_resolve_host_addresses", lambda *_: pytest.fail("unexpected DNS")
    )
    with pytest.raises(web_mod.WebFetchError) as caught:
        web_mod.web_fetch(url=url)
    assert caught.value.recoverable
    assert "(missing)" not in str(caught.value)
    if url.startswith("/"):
        assert "https://" in str(caught.value)


def test_fetch_an_international_search_result(monkeypatch):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])

    def read(request):
        assert request.headers["host"].encode() == request.url.raw_host
        return httpx.Response(200, text="記事")

    result = web_mod.web_fetch(url="https://例子.测试/新闻", transport=httpx.MockTransport(read))
    assert result["content"] == "記事"


def _fetch_body(monkeypatch: pytest.MonkeyPatch, body: bytes, content_type: str | None, **kwargs):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    headers = {} if content_type is None else {"content-type": content_type}
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers=headers, content=body)
    )
    return web_mod.web_fetch(url="https://docs.example.com/page", transport=transport, **kwargs)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # An apostrophe in a comment used to swallow the page up to the next apostrophe.
        (
            "<!-- don't cache --><p>Το εισιτήριο κοστίζει 12 €</p><p>it's open</p><p>τέλος</p>",
            "Το εισιτήριο κοστίζει 12 €\nit's open\nτέλος",
        ),
        ("<!-- <p>Old price 99</p> --><p>New price 5</p>", "New price 5"),
        ("<p>Stop if t < 5 and p > 3, 温度 < 5 度</p>", "Stop if t < 5 and p > 3, 温度 < 5 度"),
        ("<p title=it's>Hello</p><p>World's best</p>", "Hello\nWorld's best"),
        # A script cut off by the reading limit is not page text.
        ("<p>Hi</p><script>var a = 'secret", "Hi"),
        (
            "<pre><span>def</span> f<span>(</span>x<span>)</span>:\n    if x:\n"
            "        return np<span>.</span>array\n</pre><p>a\n   b</p>",
            "def f(x):\n    if x:\n        return np.array\na\nb",
        ),
    ],
)
def test_web_fetch_reads_all_of_a_page_and_only_its_text(monkeypatch, body, expected):
    page = f"<html><head><title>T</title></head><body>{body}"
    out = _fetch_body(monkeypatch, page.encode(), "text/html; charset=utf-8")
    assert out["title"] == "T"
    assert out["content"] == expected


@pytest.mark.parametrize("piece", ["<script ", "<a '", "<nav>x", "<main>x", "<title>x"])
def test_web_fetch_reads_malformed_markup_without_stalling(monkeypatch, piece):
    started = time.monotonic()
    body = (piece * 12_000).encode()
    _fetch_body(monkeypatch, body, "text/html", main_content=True, include_links=True)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize(
    ("content_type", "encoding", "before", "text"),
    [
        ("text/html", "cp1253", '<meta charset="windows-1253">', "Ώρες λειτουργίας"),
        (
            "text/html",
            "cp932",
            '<!-- charset=utf-8 --><meta http-equiv="Content-Type" '
            'content="text/html; charset=Shift_JIS">',
            "営業時間①",
        ),
        ("text/xml", "cp1251", '<?xml version="1.0" encoding="windows-1251"?>', "Время работы"),
        (None, "cp1253", '<html><meta charset="windows-1253">', "Ώρες"),
        # The older label means the wider encoding that contains it.
        ("text/html; charset=gb2312", "gb18030", "", "朱镕基"),
        ("text/html; charset=iso-8859-1", "cp1252", "", "“5 €”"),
        # What the server says wins over what the page says.
        ("text/html; charset='utf-8'", "utf-8", '<meta charset="shift_jis">', "Ώρες"),
        ("text/html", "utf-16", "", "Ώρες"),
        ("text/html; charset=idna", "utf-8", "", "Ώρες"),
        ("text/html; charset=no-such-charset", "utf-8", "", "Ώρες"),
    ],
)
def test_web_fetch_reads_a_page_in_its_own_encoding(
    monkeypatch, content_type, encoding, before, text
):
    out = _fetch_body(monkeypatch, f"{before}<p>{text}</p>".encode(encoding), content_type)
    assert text in out["content"]


@pytest.mark.parametrize("text", ["Ώρες λειτουργίας", "営業時間のお知らせ", "Часы работы"])
def test_web_fetch_reads_text_without_a_content_type_in_any_language(monkeypatch, text):
    assert _fetch_body(monkeypatch, text.encode(), None)["content"] == text


def test_web_fetch_json_with_a_byte_order_mark_is_json(monkeypatch):
    out = _fetch_body(monkeypatch, b'\xef\xbb\xbf{"a":"\xce\xb1"}', "application/json")
    assert json.loads(out["content"]) == {"a": "α"}


@pytest.mark.parametrize("body", [b"\x89PNG\r\n\x1a\n" + b"a" * 90, b"%PDF-1.7\n" + b"text " * 9])
def test_web_fetch_without_a_content_type_still_refuses_binary(monkeypatch, body):
    with pytest.raises(web_mod.WebFetchError, match="(?i)unsupported") as error:
        _fetch_body(monkeypatch, body, None)
    assert error.value.recoverable


class _SlowBody(httpx.AsyncByteStream):
    """A server that never stops sending, a little at a time."""

    def __init__(self, piece: bytes) -> None:
        self.piece = piece

    async def __aiter__(self):
        while True:
            yield self.piece
            await asyncio.sleep(0.02)


def test_web_fetch_keeps_what_an_endless_page_sent_in_time(monkeypatch):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    monkeypatch.setattr(web_mod, "_TOTAL_TIMEOUT_SECONDS", 0.3)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/plain"}, stream=_SlowBody("Ώρα ".encode())
        )
    )
    out = web_mod.web_fetch(url="https://docs.example.com/live", transport=transport)
    assert out["content"].startswith("Ώρα Ώρα") and out["truncated"]


def test_web_fetch_gives_up_on_a_page_that_never_begins(monkeypatch):
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    monkeypatch.setattr(web_mod, "_TOTAL_TIMEOUT_SECONDS", 0.2)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError("not reached")

    with pytest.raises(web_mod.WebFetchError, match="without finishing") as error:
        web_mod.web_fetch(
            url="https://docs.example.com/live", transport=httpx.MockTransport(handler)
        )
    assert error.value.recoverable
    assert error.value.remote_site_reason == "site didn't respond"


_COMPRESSED = bytes.fromhex("28b52ffd") + bytes(range(256)) * 8


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (_COMPRESSED, {"content-type": "text/html", "content-encoding": "zstd"}),
        (_COMPRESSED, {"content-type": "text/plain; charset=utf-8"}),
        (b"\x89PNG\r\n\x1a\n" + _COMPRESSED, {"content-type": "text/html"}),
        ("Ώρες λειτουργίας της βιβλιοθήκης".encode("cp1253"), {"content-type": "text/plain"}),
        ("図書館の開館時間".encode("euc_jp"), {"content-type": "text/plain"}),
    ],
)
def test_web_fetch_says_so_when_a_response_is_not_readable(
    monkeypatch: pytest.MonkeyPatch, body: bytes, headers: dict[str, str]
) -> None:
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    with pytest.raises(web_mod.WebFetchError, match="not readable text") as caught:
        web_mod.web_fetch(
            url="https://example.com/a",
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, headers=headers, content=body)
            ),
        )
    assert caught.value.recoverable


@pytest.mark.parametrize(
    ("body", "status", "empty"),
    [
        (b"", 200, True),
        (b"", 204, True),
        (b"<title>App</title><div id=root></div><script src=a.js></script>", 200, True),
        ("<p>Καλημέρα\x00 \x0b\ufffd</p>".encode(), 200, False),
    ],
)
def test_web_fetch_says_when_a_page_shows_no_text(
    monkeypatch: pytest.MonkeyPatch, body: bytes, status: int, empty: bool
) -> None:
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    page = web_mod.web_fetch(
        url="https://example.com/a",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                status, headers={"content-type": "text/html"}, content=body
            )
        ),
    )
    assert ("no readable text" in page.get("note", "")) is empty
    assert bool(page["content"]) is not empty


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ("<p>東<b>京</b>は<a href=x>日本</a>の首都</p>", "東京は日本の首都"),
        ("<p>Η <a href=x>Αθήνα</a>, <em>πρωτεύουσα</em>.</p>", "Η Αθήνα, πρωτεύουσα."),
        ("<p>un<strong>believ</strong>able</p>", "unbelievable"),
        ("<a href=a>Αρχική</a><a href=b>Επικοινωνία</a>", "Αρχική Επικοινωνία"),
        ("<p>10<sup>6</sup></p>", "10 6"),
        ("<ul><li>Ένα<li>Δύο<li>Τρία</ul>", "Ένα\nΔύο\nΤρία"),
        ("<p>First<p>Second", "First\nSecond"),
        ("<dl><dt>Δευτέρα<dd>9-5<dt>Τρίτη<dd>9-2</dl>", "Δευτέρα\n9-5\nΤρίτη\n9-2"),
        ("before<hr>after", "before\nafter"),
    ],
)
def test_web_fetch_keeps_words_whole_and_items_apart(
    monkeypatch: pytest.MonkeyPatch, body: str, text: str
) -> None:
    monkeypatch.setattr(web_mod, "_resolve_host_addresses", lambda *_: ["93.184.216.34"])
    page = web_mod.web_fetch(
        url="https://example.com/a",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=f"<body>{body}</body>".encode(),
            )
        ),
    )
    assert page["content"] == text


@pytest.mark.parametrize(
    "url",
    ["https://example.com/my report.txt", "https://example.com/?q=ώρες λειτουργίας"],
)
def test_web_fetch_names_the_space_in_an_address(url: str) -> None:
    with pytest.raises(web_mod.WebFetchError, match="%20") as caught:
        web_mod.web_fetch(url=url)
    assert caught.value.recoverable
