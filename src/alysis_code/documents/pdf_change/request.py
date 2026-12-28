"""What may be asked for in one change of a PDF, checked before the file is opened."""

from __future__ import annotations

import json
import re

MAX_EDITS = 200
_PAGES = re.compile(r"\s*\d{1,6}\s*(-\s*\d{1,6}\s*)?(,\s*\d{1,6}\s*(-\s*\d{1,6}\s*)?)*")
_ANCHORS = ("after", "before", "above", "below", "at")
# What each edit takes beside its own key.
_ALSO = {
    "black_out": {"pages"},
    "black_out_area": {"page"},
    "fill": set(),
    "write": {"page", "nth", "size", "color", "bold", *_ANCHORS},
    "picture": {"page", "nth", "width", *_ANCHORS},
    "tick": {"page", "nth"},
    "stamp": {"pages", "place", "color", "size"},
    "page_numbers": {"pages", "place", "first", "size"},
    "turn": {"pages"},
    "keep": set(),
    "remove": set(),
    "set_password": set(),
    "remove_password": set(),
    "compress": set(),
}
_PAGE_SHAPE = 'pages are given as "2", "1-3" or "5,1-2"'

GUIDE = {
    "spec": 'Give spec as JSON text: {"password": only when the PDF needs one to open, "edits": '
    "[...]}. Each entry of edits is one change; they are made in order, all in one call. Pages "
    "count from 1. The rest of the file stays as it is: links, bookmarks, fields, attachments.",
    "edits": {
        "black_out": 'Remove words for good: {"black_out": ["Anna Berg", "a.berg@x.org"], "pages"?}. '
        "They go from the text, links, notes, fields, bookmarks, properties and attached texts, not "
        "only from sight. Case and accents don't matter; other forms of a word (genitive, initials, "
        "a user name) must be listed too. Leave pages out to clean the whole file.",
        "black_out_area": 'For words in a scan or picture: {"black_out_area": [left, top, right, '
        'bottom], "page": 1}, as shares of the page from 0 to 1. Look at the page before and after.',
        "fill": 'Form fields: {"fill": {"name": "Anna", "newsletter": true, "pay": "yearly"}}. inspect '
        "lists form_fields with their options.",
        "write": 'Text on a printed form: {"write": "Anna Berg", "page": 1, "after": "Name:"} (or '
        '"before", "above", "below", or "at": [x, y] as shares of the page), "nth", "size", "color", '
        '"bold"?. "picture" with the path of an image instead of "write" places a signature or logo, '
        'with "width" as a share of the page.',
        "tick": 'Cross a printed box: {"tick": "words beside the box", "page": 1, "nth"?}.',
        "stamp": '{"stamp": "DRAFT", "pages"?, "place"?: "top right", "color"?, "size"?}. Without place '
        "it stands large and light across the page.",
        "page_numbers": '{"page_numbers": "{page} / {pages}", "pages"?, "place"?: "bottom center", '
        '"first"?: 1}.',
        "turn": '{"turn": 90, "pages"?}: 90, 180 or 270, clockwise.',
        "keep": '{"keep": "3,1-2"}: only these pages, in this order; for splitting, one call per part. '
        '{"remove": "2"}: all others.',
        "set_password": '{"set_password": "..."} or {"remove_password": true}. A protected file '
        "otherwise keeps its password.",
        "compress": '{"compress": true}: smaller pictures.',
    },
    "join": "To put files together use create with sources.",
}
EXAMPLE = {
    "action": "edit",
    "source": "contract.pdf",
    "spec": '{"edits": [{"black_out": ["Anna Berg"]}]}',
    "output": "contract-blacked-out.pdf",
}


def checked(spec: str) -> dict:
    """The request as the worker takes it; raises with what is wrong and how it goes."""
    try:
        request = json.loads(spec)
    except ValueError as exc:
        raise ValueError(f"spec is not JSON: {exc}") from exc
    if isinstance(request, list):
        request = {"edits": request}
    if not isinstance(request, dict) or set(request) - {"edits", "password"}:
        raise ValueError(
            'spec takes "edits", a list, and "password" for a protected PDF: '
            f"{EXAMPLE['spec']}. describe with this PDF as source lists all edits."
        )
    edits = request.get("edits")
    if not isinstance(edits, list) or not 0 < len(edits) <= MAX_EDITS:
        raise ValueError(f"edits must be a list of 1 to {MAX_EDITS} changes.")
    if not isinstance(request.get("password", ""), str):
        raise ValueError("password must be text.")
    for edit in edits:
        _check(edit)
    return request


def pictures(request: dict) -> list[str]:
    return [edit["picture"] for edit in request["edits"] if "picture" in edit]


def _check(edit: object) -> None:
    kinds = [key for key in edit if key in _ALSO] if isinstance(edit, dict) else []
    if len(kinds) != 1:
        raise ValueError(
            f"Each edit takes one of {', '.join(_ALSO)}, as in {EXAMPLE['spec']}. Not clear: "
            f"{edit!r:.200}. describe with this PDF as source explains them."
        )
    kind = kinds[0]
    value = edit[kind]
    if unknown := set(edit) - {kind} - _ALSO[kind]:
        also = ", ".join(sorted(_ALSO[kind])) or "nothing else"
        raise ValueError(f"{', '.join(sorted(unknown))}: not known for {kind}, which takes {also}.")
    if kind == "black_out" and isinstance(value, str):
        value = edit[kind] = [value]
    right = {
        "black_out": lambda: _texts(value),
        "black_out_area": lambda: _shares(value, 4) and value[0] < value[2] and value[1] < value[3],
        "fill": lambda: isinstance(value, dict) and value,
        "turn": lambda: value in (90, 180, 270, -90),
        "keep": lambda: _page_list(value),
        "remove": lambda: _page_list(value),
        "remove_password": lambda: value is True,
        "compress": lambda: value is True,
    }.get(kind, lambda: isinstance(value, str) and value.strip())()
    if not right:
        raise ValueError(f"{kind} is not right: {value!r:.200}. {GUIDE['edits'].get(kind, '')}")
    if "pages" in edit and not _page_list(edit["pages"]):
        raise ValueError(f"{edit['pages']!r:.100}: {_PAGE_SHAPE}.")
    if "page" in _ALSO[kind] and not _whole(edit.get("page")):
        raise ValueError(f"{kind} needs page, a number from 1.")
    if kind in ("write", "picture"):
        if sum(anchor in edit for anchor in _ANCHORS) != 1:
            raise ValueError(f"{kind} needs one of {', '.join(_ANCHORS)} for its place.")
        if "at" in edit and not _shares(edit["at"], 2):
            raise ValueError(
                "at is [x, y], shares of the page from 0 to 1 from its top left corner."
            )
        if not all(isinstance(edit.get(key, ""), str) for key in _ANCHORS[:-1]):
            raise ValueError("after, before, above and below take words that stand on the page.")
    for key in ("nth", "first"):
        if key in edit and not _whole(edit[key]):
            raise ValueError(f"{key} must be a whole number from 1.")
    if "size" in edit and not (_number(edit["size"]) and 1 <= edit["size"] <= 400):
        raise ValueError("size is the size of the letters in points, for example 11.")
    if "width" in edit and not (_number(edit["width"]) and 0 < edit["width"] <= 1):
        raise ValueError("width is a share of the page's width, for example 0.25.")
    for key in ("color", "place"):
        if key in edit and not isinstance(edit[key], str):
            raise ValueError(f"{key} must be text.")


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 1_000_000


def _texts(value: object) -> bool:
    return isinstance(value, list) and 0 < len(value) <= 500 and all(isinstance(item, str) and item.strip() for item in value)  # fmt: skip


def _shares(value: object, count: int) -> bool:
    return isinstance(value, list) and len(value) == count and all(_number(n) and 0 <= n <= 1 for n in value)  # fmt: skip


def _page_list(value: object) -> bool:
    return isinstance(value, str) and _PAGES.fullmatch(value) is not None


def page_numbers(pages: str | None, count: int) -> list[int]:
    """The chosen pages in their order; all of them without a choice."""
    if pages is None:
        return list(range(1, count + 1))
    chosen: list[int] = []
    for part in pages.split(","):
        first, _, last = part.partition("-")
        low, high = int(first), int(last or first)
        if not 1 <= min(low, high) or max(low, high) > count:
            raise ValueError(f"Page {part.strip()} is not there: the PDF has {count} pages.")
        chosen += range(low, high + 1) if low <= high else range(low, high - 1, -1)
    if len(set(chosen)) != len(chosen):
        raise ValueError(f"{pages!r} names a page more than once.")
    return chosen
