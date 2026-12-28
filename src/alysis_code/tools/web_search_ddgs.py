from __future__ import annotations

import importlib.util
import ipaddress
import os
import random
import re
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

from ..branding import env_get
from ..web_research import normalize_web_url, url_in_domains, valid_web_host


class DdgsSearchError(RuntimeError):
    pass


class DdgsUnreachableError(DdgsSearchError):
    """No search site answered, which says nothing about what can be found."""


class SearchSiteRefusedError(RuntimeError):
    """A search site answered that it doesn't take this search."""


class _SaysWhenRefused:
    """Laid over a ddgs engine, which reads a refusal (403, 429, the 202 of a robot check) as a
    page without hits."""

    def request(self, *args: Any, **kwargs: Any) -> str:
        response = self.http_client.request(*args, **kwargs)  # type: ignore[attr-defined]
        if response.status_code != 200:
            raise SearchSiteRefusedError(f"HTTP {response.status_code}")
        return response.text


# Alysis Owls use only explicitly selected ddgs text engines. Automatic
# selection can fill the result limit with opaque redirect paths.
_BACKENDS = ("yahoo", "duckduckgo", "yandex", "mojeek")
_ATTEMPT_SECONDS = 4
_TOTAL_SECONDS = 16.0
# web_fetch opens only addresses the person gave or a search returned, so this never sends it to others.
DDGS_RETRY_GUIDANCE = (
    "No results right now. Try other wording, or open a known public page in your browser if you "
    "have one. Otherwise go on with what you know and say it wasn't looked up."
)
DDGS_UNREACHABLE_GUIDANCE = (
    "The search did not run: no search site could be reached. This is a connection problem, "
    "not a search without results. Do not report that nothing was found. Try once more, or "
    "open a known public page in your browser if you have one. If that fails too, tell the person "
    "that web search can't be reached from this computer right now."
)
DDGS_REFUSED_GUIDANCE = (
    "The search did not run: the search sites refused it, as they do after many searches from "
    "one connection. This is not a search without results. Do not report that nothing was found. "
    "Read a known public page, or tell the person that web search is being refused right now and "
    "may work again later."
)
KEYLESS_WEB_SEARCH_ENV = "ALYSIS_WEB_SEARCH_KEYLESS"
_KEYLESS_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "disabled"})
_MAX_SNIPPET_CHARS = 500
_MAX_OVERFETCH_RESULTS = 50


def keyless_web_search_enabled() -> bool:
    raw = str(env_get(KEYLESS_WEB_SEARCH_ENV) or "").strip().lower()
    return raw not in _KEYLESS_DISABLED_VALUES


def ddgs_package_available() -> bool:
    try:
        return importlib.util.find_spec("ddgs") is not None
    except Exception:  # noqa: BLE001
        return False


def _truncate_snippet(raw_value: Any) -> str | None:
    text = str(raw_value or "").strip()
    if not text:
        return None
    if len(text) <= _MAX_SNIPPET_CHARS:
        return text
    return text[: _MAX_SNIPPET_CHARS - 3].rstrip() + "..."


def _result_url(url: str) -> str:
    # Only decode unambiguous redirect forms. A normal page can have a
    # query parameter named "url" without being a redirect.
    for _ in range(3):
        try:
            parts = urlsplit(url)
            path = parts.path.rstrip("/").lower()
            # Some engines unwrap their own redirect only after checking
            # for ads, exposing an opaque click tracker as the destination.
            if (path in {"/aclick", "/aclk"} and parts.query) or re.match(r"^/go/v\d+/", path):
                return ""
            if path not in {"/l", "/url", "/redirect", "/out", "/link"}:
                break
            params = parse_qs(parts.query, max_num_fields=64)
        except ValueError:
            return ""
        keys = {
            "/l": ("uddg",),
            "/url": ("url", "q"),
        }.get(path, ("url", "target", "dest", "destination", "u"))
        targets = [target for key in keys for target in params.get(key, ())]
        if not targets:
            break
        if len(targets) != 1:
            return ""
        url = targets[0]
    else:
        return ""
    normalized = normalize_web_url(url)
    if not normalized or any(ord(c) < 32 or ord(c) == 127 for c in url):
        return ""
    parts = urlsplit(normalized)
    host = parts.hostname or ""
    if not valid_web_host(host) or parts.port == 0:
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith(".localhost"):
            return ""
    else:
        if not ip.is_global or ip.is_multicast:
            return ""
    return normalized


def _source_url(row: dict[str, Any]) -> str:
    for key in ("href", "url", "link"):
        if url := _result_url(str(row.get(key) or "").strip()):
            return url
    return ""


def _source_snippet(row: dict[str, Any]) -> str | None:
    for key in ("body", "snippet", "description", "content"):
        snippet = _truncate_snippet(row.get(key))
        if snippet is not None:
            return snippet
    return None


def _dedupe_sources(raw_sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in raw_sources:
        url = str(source.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        deduped.append(source)
    return deduped


def _transient(error: Exception) -> bool:
    return isinstance(error, TimeoutError) or bool(
        re.search(
            r"\b(?:202|429)\b|rate[\s_-]*limit|timed?\s*out",
            f"{type(error).__name__} {error}",
            re.IGNORECASE,
        )
    )


def _went_unanswered(error: Exception) -> bool:
    # ddgs raises for a search without hits too, but then with only its own text.
    # A failed or refused request is passed along as the exception that caused it.
    return isinstance(error, TimeoutError) or any(isinstance(arg, Exception) for arg in error.args)


def _default_text_search(
    query: str,
    *,
    max_results: int,
    timeout_s: float,
    include_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    from ddgs import DDGS
    from ddgs.engines import ENGINES

    from ..llm.managed_gateway_tls import managed_search_verify

    deadline = time.monotonic() + timeout_s
    attempt = max(1, min(_ATTEMPT_SECONDS, int(timeout_s)))
    # Engine instances cache mutable request state. Reuse them only within
    # one search, never between concurrent requests or different accounts.
    proxies = getproxies_environment()
    verify = managed_search_verify()
    if verify is True and (bundle := os.environ.get("SSL_CERT_FILE")):
        verify = bundle
    with ExitStack() as stack:
        clients = {}
        retry_left = True
        answered = False
        unanswered: Exception | None = None
        refused = False
        for backend in _BACKENDS:
            # ddgs silently switches unknown engines to automatic selection.
            engine = ENGINES["text"].get(backend)
            if engine is None:
                continue
            if not issubclass(engine, _SaysWhenRefused):
                engine = type(engine.__name__, (_SaysWhenRefused, engine), {})
                ENGINES["text"][backend] = engine
            # The isolated Alysis Owls server has no local DNS. Pass its HTTPS
            # proxy explicitly to ddgs, including engines with native HTTP clients.
            host = urlsplit(engine.search_url).hostname
            proxy = None
            if host and not proxy_bypass_environment(host, proxies):
                proxy = proxies.get("https") or proxies.get("all")
            if proxy not in clients:
                clients[proxy] = stack.enter_context(
                    DDGS(timeout=attempt, verify=verify, proxy=proxy)
                )
            client = clients[proxy]
            while time.monotonic() < deadline:
                try:
                    rows = client.text(
                        query,
                        backend=backend,
                        region="wt-wt",
                        safesearch="moderate",
                        max_results=min(max(10, max_results + 3), _MAX_OVERFETCH_RESULTS),
                    )
                except Exception as exc:
                    # ddgs also raises for a no-hit response. Rotate immediately
                    # unless a transient failure merits the one shared retry.
                    if retry_left and _transient(exc):
                        retry_left = False
                        delay = random.uniform(0.25, 0.6)
                        if time.monotonic() + delay + attempt < deadline:
                            time.sleep(delay)
                            continue
                    if _went_unanswered(exc):
                        unanswered = exc
                        refused |= any(isinstance(arg, SearchSiteRefusedError) for arg in exc.args)
                    else:
                        answered = True
                    break
                answered = True
                batch = [row for row in rows or () if isinstance(row, dict)]
                if any(
                    (url := _source_url(row)) and url_in_domains(url, include_domains or [])
                    for row in batch
                ):
                    return batch
                break
    if unanswered is not None and not answered:
        raise DdgsUnreachableError(
            DDGS_REFUSED_GUIDANCE if refused else DDGS_UNREACHABLE_GUIDANCE
        ) from unanswered
    return []


def _run_with_deadline(
    fn: Callable[[], list[dict[str, Any]]],
    *,
    timeout_s: float,
) -> list[dict[str, Any]]:
    # The ddgs client's timeout bounds each engine HTTP request, not the whole
    # metasearch fan-out, so enforce the overall web_search budget here.
    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as e:  # noqa: BLE001
            outcome["error"] = e

    worker = threading.Thread(target=_target, daemon=True, name="alysis-ddgs-search")
    worker.start()
    worker.join(timeout=max(0.0, float(timeout_s)))
    if worker.is_alive():
        raise DdgsSearchError(f"keyless (ddgs) search timed out after {timeout_s:.0f}s")
    if "error" in outcome:
        error = outcome["error"]
        if isinstance(error, DdgsSearchError):
            raise error
        raise DdgsSearchError(f"keyless (ddgs) search failed: {error}") from error
    value = outcome.get("value")
    return value if isinstance(value, list) else []


def ddgs_search(
    *,
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    timeout_s: float = 45.0,
    text_search_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    validated_query = str(query or "").strip()
    if not validated_query:
        raise DdgsSearchError("query must be a non-empty string.")

    try:
        validated_max_results = int(max_results)
    except (TypeError, ValueError) as e:
        raise DdgsSearchError("max_results must be an integer between 1 and 20.") from e
    if validated_max_results < 1 or validated_max_results > 20:
        raise DdgsSearchError("max_results must be an integer between 1 and 20.")

    validated_domains = [str(item or "").strip().lower() for item in include_domains or []]
    validated_domains = [item for item in validated_domains if item]

    # Domain filtering happens client-side, so over-fetch when a filter is set to
    # keep enough matching results after the cut.
    requested_results = validated_max_results
    if validated_domains:
        requested_results = min(max(validated_max_results * 5, 20), _MAX_OVERFETCH_RESULTS)

    budget = min(timeout_s, _TOTAL_SECONDS) if text_search_fn is None else timeout_s

    def search() -> list[dict[str, Any]]:
        if text_search_fn is not None:
            return text_search_fn(validated_query, max_results=requested_results, timeout_s=budget)
        return _default_text_search(
            validated_query,
            max_results=requested_results,
            timeout_s=budget,
            include_domains=validated_domains,
        )

    rows = _run_with_deadline(search, timeout_s=budget)

    raw_sources: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = _source_url(row)
        if not url or not url_in_domains(url, validated_domains):
            continue
        source: dict[str, Any] = {
            "url": url,
            "title": str(row.get("title") or "").strip(),
        }
        snippet = _source_snippet(row)
        if snippet is not None:
            source["snippet"] = snippet
        raw_sources.append(source)

    deduped_sources = _dedupe_sources(raw_sources)
    sources_truncated = len(deduped_sources) > validated_max_results
    final_sources = deduped_sources[:validated_max_results]

    citations = [
        {
            "title": str(source.get("title") or "").strip(),
            "url": str(source.get("url") or "").strip(),
            "start_index": None,
            "end_index": None,
        }
        for source in final_sources
        if str(source.get("url") or "").strip()
    ]

    return {
        "query": validated_query,
        "answer": "" if final_sources else DDGS_RETRY_GUIDANCE,
        **({} if final_sources else {"recoverable": True}),
        "citations": citations,
        "sources": final_sources,
        "queries": [validated_query],
        "model": None,
        "backend": "ddgs",
        "allowed_domains": validated_domains,
        "external_web_access": True,
        "response_id": None,
        "sources_truncated": sources_truncated,
    }
