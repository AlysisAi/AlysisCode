"""Bounded link observations; API success is not proof of a delivered outcome."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from ..web_research import extract_result_web_urls, normalize_web_url

# The automatic phase checks linked content, not arbitrary task work. Do not
# infer safety from connector annotations, tool descriptions or model arguments.
CONNECTOR_VERIFICATION_READ_TOOLS = frozenset({"web_fetch", "web_search"})


def connector_verification_blocked_result() -> dict[str, Any]:
    return {
        "error": "This tool cannot run during automatic link verification.",
        "error_code": "connector_verification_read_only",
        "dispatched": False,
        "guidance": (
            "Only the available built-in web read tools may run in this phase. "
            "Do not repeat or start a mutation. Report verification as unavailable "
            "or incomplete if these reads cannot establish the result."
        ),
    }


CONNECTOR_COMPLETION_GUIDANCE = (
    "External results: a connector's successful operation confirms only what its response "
    "actually establishes. Creation, configuration, an accepted job, a repository link or a "
    "source-file link does not establish a working published deliverable. When the user requests "
    "a working result, inspect its status and actual content with authorized read tools before "
    "claiming completion. Compare that observation with the original request. If verification "
    "fails or is unavailable, report the completed steps and the remaining unverified result. "
    "Do not repeat a mutation merely because its downstream result is not ready. "
    "When a connected plugin's tools cover the service a request is about, use those tools "
    "rather than that service's website; use the browser only for what no connected plugin offers."
)


def _urls(value: Any) -> set[str]:
    return {item["normalized_url"] for item in extract_result_web_urls(value)}


def _ends_here(raw: str, index: int) -> bool:
    """Whether an address written in running text may end before ``raw[index]``: at a closing
    bracket, or at a punctuation mark or symbol outside ASCII. Scripts written without spaces run
    straight on after an address ("…/announce.html)。摘要…"), so no space marks its end."""
    char = raw[index]
    return char in ")]" or (ord(char) > 127 and unicodedata.category(char)[0] in "PS")


def _delivered_address(entry: dict[str, str], known: set[str]) -> str:
    """The address a reply gives: as found, or, when the text after it ran into it, the longest
    address the step opened or was given that it begins with, ending where an address may end."""
    found = entry["normalized_url"]
    if found in known:
        return found
    raw = entry["url"]
    for index in range(len(raw) - 1, 0, -1):
        if _ends_here(raw, index):
            shorter = normalize_web_url(raw[:index])
            if shorter in known:
                return shorter
    return found


# The browser step that opens an address, by the name browser servers give it: the engine's own
# and the owl's computer (bots/browser_tools.py) alike.
BROWSER_OPEN_TOOL = "browser_navigate"
_FENCE_BEGIN = "\n--- BEGIN UNTRUSTED MCP TEXT ---\n"
_FENCE_END = "\n--- END UNTRUSTED MCP TEXT ---\n[/MCP_UNTRUSTED_TEXT]"


def _navigated_elsewhere(result: dict[str, Any]) -> bool:
    """A server's browser reports that it opened an address: its own receipt, as the engine
    wraps every MCP result (server_id, tool_name), and not an error."""
    return (
        isinstance(result.get("server_id"), str)
        and result.get("tool_name") == BROWSER_OPEN_TOOL
        and not (result.get("is_error") or result.get("error") or result.get("error_code"))
    )


def shown_page(result: dict[str, Any]) -> str | None:
    """The address of the page the browser says it shows (a page observation's ``url``)."""
    structured = result.get("structured_content")
    candidates: list[Any] = [structured] if isinstance(structured, dict) else []
    content = result.get("content")
    for item in content if isinstance(content, list) else ():
        text = item.get("text") if isinstance(item, dict) else None
        if not isinstance(text, str):
            continue
        _, marker, body = text.partition(_FENCE_BEGIN)
        if marker and body.endswith(_FENCE_END):
            text = body[: -len(_FENCE_END)]
        # A step's caption, when it has one, is the line before its receipt.
        for part in (text, text.partition("\n")[2]):
            try:
                candidates.append(json.loads(part))
                break
            except ValueError:
                continue
    for value in candidates:
        if isinstance(value, dict) and value.get("source_kind") == "page_observation":
            url = value.get("url")
            if isinstance(url, str):
                return url
    return None


def shows_screen(result: dict[str, Any]) -> bool:
    """Whether the computer says that this step's result shows its screen after the step."""
    structured = result.get("structured_content")
    return isinstance(structured, dict) and structured.get("source_kind") == "screen_observation"


def observed_page(result: dict[str, Any], *, stays_inside: bool) -> bool:
    """Whether a step only looked: it stays inside the owl's own computer, as the host declares
    (its browser's reading and moving about, never input to a website), and it reports the page
    that browser now shows. Such a step is an observation, as a page read with web_fetch is."""
    return (
        stays_inside
        and not (result.get("is_error") or result.get("error") or result.get("error_code"))
        and shown_page(result) is not None
    )


@dataclass
class ConnectorLinkEvidence:
    """Track exact, current-turn references and later successful content fetches.

    A fetch observes availability only. Neither a URL nor HTTP 2xx certifies that
    an arbitrary user goal was fulfilled. Model assessment remains separate.
    """

    references: set[str] = field(default_factory=set)
    checked: set[str] = field(default_factory=set)
    require_opened: bool = False
    search_links: set[str] = field(default_factory=set)

    def is_search_listing(self, text: str) -> bool:
        """A verbatim search listing asserts discovery only. It never proves a page opened."""
        parts = text.split()
        return bool(parts) and all(part in self.search_links for part in parts)

    def observe(
        self,
        name: str,
        result: dict[str, Any],
        arguments: dict[str, Any] | None = None,
        *,
        own_browser: bool = False,
    ) -> None:
        """Take one step's result into account. ``own_browser``: the step is one of the owl's
        own computer's, as the turn's host vouches (person_request.py), so a page it reports
        showing was opened there."""
        if self.require_opened and name == "web_search":
            sources = result.get("sources")
            if isinstance(sources, list) and not any(
                result.get(key) for key in ("error", "error_code", "is_error", "server_id")
            ):
                for source in sources:
                    if len(self.search_links) >= 128:
                        break
                    raw = source.get("url") if isinstance(source, dict) else None
                    if isinstance(raw, str) and len(raw) <= 4096 and normalize_web_url(raw):
                        self.search_links.add(raw)
            return
        if self.require_opened and _navigated_elsewhere(result):
            # The browser a host's server runs (an owl's Chrome on its own computer) opened it:
            # the address it was sent to, and the page it reports showing after any redirect.
            urls = {
                url
                for raw in ((arguments or {}).get("url"), shown_page(result))
                if (url := normalize_web_url(raw)) is not None
            }
            self.checked.update(urls)
            return
        if self.require_opened and name == "browser_navigate":
            receipt = result.get("result")
            url = normalize_web_url(result.get("url"))
            if (
                url
                and isinstance(receipt, dict)
                and isinstance(receipt.get("frameId"), str)
                and not (result.get("error") or receipt.get("errorText"))
            ):
                self.checked.add(url)
            return
        if name == "web_fetch":
            urls = {
                url
                for key in ("url", "final_url")
                if (url := normalize_web_url(result.get(key))) is not None
            }
            self.checked.difference_update(urls)
            # An attempted read supersedes discovery, including a failed read.
            self.search_links = {
                link for link in self.search_links if normalize_web_url(link) not in urls
            }
            status = result.get("status_code")
            if (
                not result.get("error")
                and not result.get("error_code")
                and type(status) is int
                and 200 <= status < 300
                and isinstance(result.get("content"), str)
                and result["content"].strip()
            ):
                self.checked.update(urls if self.require_opened else urls & self.references)
            return
        # These are host wrappers from registered MCP tools, not model assertions.
        if not result.get("server_id"):
            return
        texts = [result.get("text")]
        content = result.get("content")
        if isinstance(content, list):
            texts.extend(item.get("text") for item in content if isinstance(item, dict))
        if not any(
            isinstance(text, str) and text.startswith("[MCP_UNTRUSTED_TEXT]\n") for text in texts
        ):
            return
        if result.get("is_error") or result.get("error") or result.get("error_code"):
            return
        urls = _urls(result)
        if not self.require_opened:
            self.checked.difference_update(urls)
        elif own_browser and (shown := normalize_web_url(shown_page(result))) is not None:
            # The page the owl's own browser reports showing after a step (a click, a key, a
            # look) was opened there, however it got there: by typing a search and pressing
            # Enter as much as by going to its address. Another server's word is not the host's.
            self.checked.add(shown)
        for url in sorted(urls):
            if len(self.references) >= 128:
                break
            self.references.add(url)

    def assess(self, final_text: str) -> dict[str, Any]:
        known = self.references | self.checked
        delivered = {
            _delivered_address(entry, known) for entry in extract_result_web_urls(final_text)
        }
        if not self.require_opened:
            delivered &= self.references
        return {
            "unchecked_links": sorted(delivered - self.checked)[:20],
            "fetched_links": sorted(delivered & self.checked)[:20],
            "proves_requested_outcome": False,
        }

    @staticmethod
    def nudge(evidence: dict[str, Any]) -> str:
        return (
            CONNECTOR_COMPLETION_GUIDANCE
            + "\nThe proposed reply includes connector-returned links without a subsequent "
            "successful content fetch. Verify the requested deliverable if possible; otherwise "
            "give an honest partial/unverified result. Merely fetching a repository or source "
            "viewer is not evidence that a requested hosted site works. Do not invent a URL "
            "or retry a write. This automatic phase permits only the available built-in "
            "web read tools; other tools will not dispatch. Links: "
            + json.dumps(evidence["unchecked_links"], ensure_ascii=True)
        )
