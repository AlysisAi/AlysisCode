"""Looking things up for owls without a computer: web search and reading public pages.

Looking things up needs neither a desktop nor a browser: a search, then the pages it
points to, read as text. Both reuse the engine's own hardened pieces: the keyless search
adapter, and web_fetch with its address checks (public http(s) hosts only, no private,
loopback or link-local addresses, bounded size and time, redirects re-checked). Failures
come back as plain reasons the owl can act on (try another source), never as raw errors.
"""

from __future__ import annotations

from typing import Any

from .store import Conflict

_SNIPPET = 400


def web_fetch_available() -> bool:
    from ..config import resolve_web_tools_enabled

    return resolve_web_tools_enabled(None)


def web_tools_available() -> bool:
    """Full research needs search. Reading a known page only needs web access."""
    from ..config import resolve_web_search_policy
    from ..tools.web_search_ddgs import ddgs_package_available, keyless_web_search_enabled

    return (
        web_fetch_available()
        and resolve_web_search_policy(None) != "off"
        and keyless_web_search_enabled()
        and ddgs_package_available()
    )


def web_tool_names() -> list[str]:
    if web_tools_available():
        return ["web_search", "web_fetch"]
    return ["web_fetch"] if web_fetch_available() else []


def web_search(query: str, max_results: int) -> dict[str, Any]:
    from ..config import AppConfig
    from ..tools.web_search import WebSearchError
    from ..tools.web_search import web_search as search

    try:
        found = search(query=query, max_sources=max_results, cfg=AppConfig().for_owl())
    except WebSearchError as exc:
        raise Conflict(str(exc)) from exc
    results = []
    for item in found["sources"]:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        result = {"title": str(item.get("title") or "")[:300], "url": str(item["url"])}
        snippet = str(item.get("snippet") or "").strip()
        if snippet:
            result["snippet"] = snippet[:_SNIPPET]
        results.append(result)
    return {
        "query": query,
        "results": results,
        "note": "Snippets are leads. Read pages before relying on them."
        if results
        else found["answer"],
    }


def web_fetch(url: str, max_chars: int) -> dict[str, Any]:
    from ..tools.web import WebFetchError
    from ..tools.web import web_fetch as fetch

    try:
        page = fetch(
            url=url,
            max_chars=max_chars,
            main_content=True,
            include_links=True,
            # Room for a long page or an official PDF (opening hours, price lists, forms).
            max_bytes=6_000_000,
            read_pdf=True,
        )
    except WebFetchError as exc:
        reason = getattr(exc, "remote_site_reason", None)
        raise Conflict(
            f"This page could not be read ({reason}). Use another source."
            if reason
            else f"This page could not be read: {str(exc)[:300]}"
        ) from exc
    content = str(page.get("content") or "")
    return {
        "url": page.get("final_url") or page.get("url") or url,
        "title": page.get("title") or "",
        "status_code": page.get("status_code"),
        "content_type": page.get("content_type"),
        "text": content,
        "truncated": bool(page.get("truncated")),
        "links": page.get("links") or [],
        **(
            {}
            if content.strip()
            else {
                "note": "The page showed no readable text without its scripts; try another source."
            }
        ),
    }


def public_page_address(url: str) -> str:
    """``url`` when web_fetch may read it, by its form: http(s), a host, no credentials, and not
    this computer or a private network. A name is resolved, and its addresses checked, at every
    read (check_backs.py watches pages this way)."""
    from ..tools.web import WebFetchError, _validate_fetch_target

    try:
        # No resolver: the form alone now; the address is checked when the page is read.
        _validate_fetch_target(url, resolver=lambda _host, _port: [])
    except WebFetchError as exc:
        raise Conflict(f"Only a public web page can be watched: {str(exc)[:300]}") from exc
    return url


def page_text(url: str, max_chars: int) -> tuple[str, bool]:
    """A public page's whole readable text (its title, then every part of the page, not only its
    main content) and whether it was read whole, for checks made without a model. The same
    address rules, limits and plain reasons as web_fetch."""
    from ..tools.web import WebFetchError
    from ..tools.web import web_fetch as fetch

    try:
        page = fetch(
            url=url,
            max_chars=max_chars,
            max_bytes=6_000_000,
            read_pdf=True,
        )
    except WebFetchError as exc:
        reason = getattr(exc, "remote_site_reason", None)
        raise Conflict(
            f"The page could not be read ({reason})."
            if reason
            else f"The page could not be read: {str(exc)[:300]}"
        ) from exc
    text = f"{page.get('title') or ''}\n{page.get('content') or ''}"
    return text, not page.get("truncated")
