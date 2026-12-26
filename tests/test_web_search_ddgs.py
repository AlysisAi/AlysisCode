from __future__ import annotations

from typing import Any

import pytest

from alysis_code.tools.web_search_ddgs import (
    DdgsSearchError,
    _default_text_search,
    ddgs_package_available,
    ddgs_search,
    keyless_web_search_enabled,
)


def _fake_rows(*urls: str) -> list[dict[str, Any]]:
    return [
        {"title": f"Result {index}", "href": url, "body": f"Snippet for {url}"}
        for index, url in enumerate(urls)
    ]


def test_ddgs_search_returns_stable_result_contract() -> None:
    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        assert query == "python release notes"
        assert max_results == 2
        assert timeout_s == 30.0
        return _fake_rows(
            "https://python.org/downloads",
            "https://docs.python.org/3/whatsnew/",
        )

    result = ddgs_search(
        query="python release notes",
        max_results=2,
        timeout_s=30.0,
        text_search_fn=_search,
    )

    assert result == {
        "query": "python release notes",
        "answer": "",
        "citations": [
            {
                "title": "Result 0",
                "url": "https://python.org/downloads",
                "start_index": None,
                "end_index": None,
            },
            {
                "title": "Result 1",
                "url": "https://docs.python.org/3/whatsnew/",
                "start_index": None,
                "end_index": None,
            },
        ],
        "sources": [
            {
                "url": "https://python.org/downloads",
                "title": "Result 0",
                "snippet": "Snippet for https://python.org/downloads",
            },
            {
                "url": "https://docs.python.org/3/whatsnew/",
                "title": "Result 1",
                "snippet": "Snippet for https://docs.python.org/3/whatsnew/",
            },
        ],
        "queries": ["python release notes"],
        "model": None,
        "backend": "ddgs",
        "allowed_domains": [],
        "external_web_access": True,
        "response_id": None,
        "sources_truncated": False,
    }


def test_ddgs_search_filters_to_allowed_domains_and_overfetches() -> None:
    seen: dict[str, Any] = {}

    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        seen["max_results"] = max_results
        return _fake_rows(
            "https://spam.example.net/one",
            "https://docs.python.org/3/library/",
            "https://sub.python.org/nested",
            "https://python.org.evil.com/phish",
        )

    result = ddgs_search(
        query="python docs",
        max_results=5,
        include_domains=["python.org"],
        text_search_fn=_search,
    )

    assert seen["max_results"] == 25
    urls = [source["url"] for source in result["sources"]]
    assert urls == [
        "https://docs.python.org/3/library/",
        "https://sub.python.org/nested",
    ]
    assert result["allowed_domains"] == ["python.org"]


def test_ddgs_search_dedupes_and_truncates_sources() -> None:
    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        return _fake_rows(
            "https://a.example.com/",
            "https://a.example.com/",
            "https://b.example.com/",
            "https://c.example.com/",
        )

    result = ddgs_search(query="dupes", max_results=2, text_search_fn=_search)

    urls = [source["url"] for source in result["sources"]]
    assert urls == ["https://a.example.com/", "https://b.example.com/"]
    assert result["sources_truncated"] is True


def test_ddgs_search_rejects_invalid_inputs() -> None:
    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        raise AssertionError("search must not run on invalid input")

    with pytest.raises(DdgsSearchError, match="query must be a non-empty string"):
        ddgs_search(query="   ", text_search_fn=_search)
    with pytest.raises(DdgsSearchError, match="max_results must be an integer between 1 and 20"):
        ddgs_search(query="ok", max_results=0, text_search_fn=_search)
    with pytest.raises(DdgsSearchError, match="max_results must be an integer between 1 and 20"):
        ddgs_search(query="ok", max_results=21, text_search_fn=_search)


def test_ddgs_search_returns_empty_result_when_no_sources_survive() -> None:
    """Zero hits is a model-fixable outcome, not a backend failure (Tavily parity)."""

    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        return []

    result = ddgs_search(query="nothing", text_search_fn=_search)

    assert result["recoverable"] is True and "Try" in result["answer"]
    assert result["sources"] == []
    assert result["citations"] == []
    assert result["sources_truncated"] is False
    assert result["backend"] == "ddgs"


def test_ddgs_search_enforces_overall_deadline() -> None:
    import time

    def _slow_search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        time.sleep(5.0)
        return _fake_rows("https://late.example.com/")

    with pytest.raises(DdgsSearchError, match="timed out after 1s"):
        ddgs_search(query="slow", timeout_s=1.0, text_search_fn=_slow_search)


def test_ddgs_search_accepts_alternate_row_keys() -> None:
    def _search(query: str, *, max_results: int, timeout_s: float) -> list[dict[str, Any]]:
        return [
            {"title": "Alt", "url": "https://alt.example.com/", "snippet": "alt snippet"},
            {"title": "Link", "link": "https://link.example.com/", "description": "desc"},
        ]

    result = ddgs_search(query="alt keys", max_results=5, text_search_fn=_search)

    assert [source["url"] for source in result["sources"]] == [
        "https://alt.example.com/",
        "https://link.example.com/",
    ]
    assert result["sources"][0]["snippet"] == "alt snippet"
    assert result["sources"][1]["snippet"] == "desc"


def test_keyless_toggle_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALYSIS_WEB_SEARCH_KEYLESS", raising=False)
    assert keyless_web_search_enabled() is True
    for disabled in ("0", "false", "off", "no", "disabled"):
        monkeypatch.setenv("ALYSIS_WEB_SEARCH_KEYLESS", disabled)
        assert keyless_web_search_enabled() is False
    monkeypatch.setenv("ALYSIS_WEB_SEARCH_KEYLESS", "1")
    assert keyless_web_search_enabled() is True


def test_ddgs_package_is_installed() -> None:
    assert ddgs_package_available() is True


def test_only_absolute_sources_survive_and_wrappers_are_decoded_before_filtering():
    rows = _fake_rows(
        "/go/v1/opaque",
        "https://search.example/go/v2/opaque",
        "https://search.example/aclick?ld=tracking&u=opaque",
        "https://search.example/aclk?click=opaque",
        "//example.org/path",
        "not a URL",
        "javascript:void(0)",
        "https://",
        "https://[broken",
        "https://bad host.example/",
        "https://bad..example/",
        "https://host.example:99999/",
        "http://127.0.0.1/",
        "http://localhost/",
        "https://user@host.example/",
        "https://-invalid.example/",
        "https://./",
        "/l/?uddg=https%3A%2F%2FEXAMPLE.org%3A443%2Fa%3Fx%3D1%26y%3D2&rut=z",
        "https://example.org/a?x=1&y=2",
        "//duckduckgo.com/l/?uddg=http%3A%2F%2Fexample.org%2Fb",
        "https://search.example/url?q=https%3A%2F%2Fexample.org%2Fc",
        "/redirect?target=https%3A%2F%2Fexample.org%2Fd",
        "https://example.org/out?url=https%3A%2F%2Fother.example%2F",
        "https://example.org/link?url=%2Fgo%2Fv1%2Fbad",
        "https://example.org/page?url=kept",
    )
    rows.append({"href": "/go/v1/bad", "link": "https://例子.测试/新闻"})
    result = ddgs_search(query="πηγές", max_results=20, text_search_fn=lambda *a, **k: rows)
    urls = [item["url"] for item in result["sources"]]
    assert urls == [
        "https://example.org/a?x=1&y=2",
        "http://example.org/b",
        "https://example.org/c",
        "https://example.org/d",
        "https://other.example/",
        "https://example.org/page?url=kept",
        "https://例子.测试/新闻",
    ]
    assert [item["url"] for item in result["citations"]] == urls
    filtered = ddgs_search(
        query="πηγές", include_domains=["example.org"], text_search_fn=lambda *a, **k: rows
    )
    assert [item["url"] for item in filtered["sources"]] == urls[:4] + urls[5:6]


def _scripted_backends(monkeypatch, responses):
    from unittest.mock import MagicMock

    import ddgs

    from alysis_code.tools import web_search_ddgs as adapter

    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "SSL_CERT_FILE"):
        monkeypatch.delenv(key, raising=False)
    factory = MagicMock()
    client = factory.return_value.__enter__.return_value
    client.text.side_effect = responses
    monkeypatch.setattr(ddgs, "DDGS", factory)
    monkeypatch.setattr(adapter, "_default_text_search", _default_text_search)
    return factory, client


def test_rotate_past_empty_relative_and_filtered_batches(monkeypatch):
    factory, client = _scripted_backends(
        monkeypatch,
        [
            [],
            _fake_rows("/go/v1/opaque"),
            _fake_rows("https://other.example/"),
            _fake_rows("https://news.example.org/item"),
        ],
    )
    result = ddgs_search(query="速報", include_domains=["example.org"])
    assert result["sources"][0]["url"] == "https://news.example.org/item"
    factory.assert_called_once_with(timeout=4, verify=True, proxy=None)
    factory.return_value.__exit__.assert_called_once()
    calls = [call.kwargs for call in client.text.call_args_list]
    assert len({call["backend"] for call in calls}) == len(calls) == 4
    assert all(
        call["backend"] != "auto" and call["safesearch"] == "moderate" and call["region"] == "wt-wt"
        for call in calls
    )


@pytest.mark.parametrize("reason", ["HTTP 202", "429", "Ratelimit", "timed out", "timeout"])
def test_one_transient_retry_then_rotate(monkeypatch, reason):
    delays = []
    monkeypatch.setattr("alysis_code.tools.web_search_ddgs.time.sleep", delays.append)
    _, client = _scripted_backends(
        monkeypatch,
        [
            RuntimeError(reason),
            RuntimeError(reason),
            RuntimeError("no results"),
            _fake_rows("https://source.example/"),
        ],
    )
    result = ddgs_search(query="news")
    assert result["sources"][0]["url"] == "https://source.example/"
    engines = [call.kwargs["backend"] for call in client.text.call_args_list]
    assert engines[0] == engines[1] and len(set(engines)) == 3
    assert len(delays) == 1 and 0 < delays[0] < 1


def test_exhaustion_is_bounded_and_recoverable(monkeypatch):
    _, client = _scripted_backends(monkeypatch, RuntimeError("No results found."))
    result = ddgs_search(query="news")
    assert result["sources"] == [] and result["recoverable"]
    assert client.text.call_count == 4


@pytest.mark.parametrize("query", ["news", "τελευταία νέα", "速報"])
def test_a_search_that_reached_no_site_is_not_reported_as_no_results(monkeypatch, query):
    from ddgs.exceptions import DDGSException

    from alysis_code.tools.web_search_ddgs import DdgsUnreachableError

    unreachable = DDGSException(ConnectionError("tunnel error"))
    _scripted_backends(monkeypatch, [unreachable] * 4)
    with pytest.raises(DdgsUnreachableError, match="did not run"):
        ddgs_search(query=query)

    # One site that answered without hits makes it a real search again.
    _scripted_backends(
        monkeypatch, [unreachable, DDGSException("No results found."), unreachable, unreachable]
    )
    assert ddgs_search(query=query)["sources"] == []


@pytest.mark.parametrize("status", [202, 403, 429, 503])
def test_a_search_that_every_site_refused_is_not_reported_as_no_results(monkeypatch, status):
    from types import SimpleNamespace

    from ddgs.http_client import HttpClient
    from ddgs.http_client2 import HttpClient2

    from alysis_code.tools import web_search_ddgs as adapter

    statuses: list[int] = []

    def answer(_client, *_args, **_kwargs):
        statuses.append(status if refusing or len(statuses) % 2 else 200)
        return SimpleNamespace(status_code=statuses[-1], text="<html><body>-</body></html>")

    # ddgs asks one of the sites through a client of its own.
    monkeypatch.setattr(HttpClient, "request", answer)
    monkeypatch.setattr(HttpClient2, "request", answer)
    monkeypatch.setattr(adapter, "_default_text_search", _default_text_search)
    monkeypatch.setattr(adapter.time, "sleep", lambda _seconds: None)

    refusing = True
    with pytest.raises(adapter.DdgsUnreachableError, match="refused it") as excinfo:
        ddgs_search(query="ώρες λειτουργίας")
    assert "not a search without results" in str(excinfo.value)
    assert set(statuses) == {status} and len(statuses) >= len(adapter._BACKENDS)

    # One site that took the search and had no hits makes it a real search again.
    refusing = False
    statuses.clear()
    assert ddgs_search(query="ώρες λειτουργίας")["sources"] == []
    assert {200, status} <= set(statuses)
