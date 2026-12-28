#!/usr/bin/env python3
"""Summarize saved model requests: what each one holds and how much could be cached.

Reads the JSON Lines files written when ALYSIS_CAPTURE_REQUESTS is set (see
docs/agent_prompts.md). For every request it prints the size of the
instructions, tools and conversation, and how much of it repeats the previous
request of the same process and model in provider order (tools, instructions,
then conversation items). Providers cache only an unchanged beginning, so the
repeated part is the most a provider cache could reuse; the rest is new input.

Sizes are characters of compact JSON. Tokens are estimated as characters / 4.

    python scripts/prompts/inspect_requests.py FOLDER_OR_FILE [...]
    python scripts/prompts/inspect_requests.py FILE --show 3     # items of request 3
    python scripts/prompts/inspect_requests.py FILE --text 3     # full text of request 3
    python scripts/prompts/inspect_requests.py FILE --json       # machine-readable rows
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Where each protocol keeps the parts a provider cache reads in order.
_LAYOUT: dict[str, tuple[str | None, str]] = {
    "openai_compat": (None, "messages"),
    "openai_responses": ("instructions", "input"),
    "anthropic_messages": ("system", "messages"),
    "gemini_generate_content": ("systemInstruction", "contents"),
    "gemini_interactions": ("system_instruction", "input"),
}


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _tokens(chars: int) -> int:
    return round(chars / 4)


@dataclass
class Request:
    number: int
    source: str
    time: str
    protocol: str
    model: str
    tools: str
    instructions: str
    items: list[Any]
    item_text: list[str]
    body_chars: int
    shared_chars: int = 0
    previous: bool = False
    roles: list[str] = field(default_factory=list)

    @property
    def parts(self) -> list[str]:
        return [self.tools, self.instructions, *self.item_text]

    @property
    def total_chars(self) -> int:
        return sum(len(part) for part in self.parts)

    @property
    def new_chars(self) -> int:
        return self.total_chars - self.shared_chars


def _body(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    # Some Gemini routes wrap the request; read the inner request when present.
    inner = payload.get("generateContentRequest")
    return inner if isinstance(inner, Mapping) else payload


def _role(item: Any) -> str:
    if isinstance(item, Mapping):
        for key in ("role", "type"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
    return "item"


def _read_records(paths: Iterable[Path]) -> Iterator[tuple[str, dict[str, Any]]]:
    files: list[Path] = []
    for path in paths:
        files.extend(sorted(path.glob("requests-*.jsonl")) if path.is_dir() else [path])
    for file in files:
        with file.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as error:
                    print(f"{file}:{line_number}: skipped, not JSON ({error})", file=sys.stderr)
                    continue
                if isinstance(record, dict) and isinstance(record.get("payload"), dict):
                    yield file.name, record


def load_requests(paths: Iterable[Path]) -> list[Request]:
    requests: list[Request] = []
    last: dict[tuple[str, str, str], Request] = {}
    for source, record in _read_records(paths):
        protocol = str(record.get("protocol") or "unknown")
        payload = _body(record["payload"])
        instructions_key, history_key = _LAYOUT.get(protocol, (None, "messages"))
        history = payload.get(history_key)
        items = history if isinstance(history, list) else []
        instructions = payload.get(instructions_key) if instructions_key else None
        model = str(record.get("model") or payload.get("model") or "")
        request = Request(
            number=len(requests) + 1,
            source=source,
            time=str(record.get("time") or ""),
            protocol=protocol,
            model=model,
            tools=_compact(payload.get("tools")) if payload.get("tools") else "",
            instructions=_compact(instructions) if instructions else "",
            items=items,
            item_text=[_compact(item) for item in items],
            body_chars=len(_compact(payload)),
            roles=[_role(item) for item in items],
        )
        key = (source, protocol, model)
        previous = last.get(key)
        if previous is not None:
            request.previous = True
            shared = 0
            for old, new in zip(previous.parts, request.parts, strict=False):
                if old != new:
                    break
                shared += len(new)
            request.shared_chars = shared
        last[key] = request
        requests.append(request)
    return requests


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


def print_table(requests: list[Request]) -> None:
    print(
        f"{'#':>4} {'model':<22} {'items':>5} {'tools':>8} {'instr':>8} "
        f"{'convers.':>9} {'~tokens':>8} {'repeated':>9} {'new ~tok':>9}"
    )
    for request in requests:
        conversation = sum(len(text) for text in request.item_text)
        repeated = (
            _percent(request.shared_chars, request.total_chars) if request.previous else "first"
        )
        print(
            f"{request.number:>4} {request.model[:22]:<22} {len(request.items):>5} "
            f"{len(request.tools):>8} {len(request.instructions):>8} {conversation:>9} "
            f"{_tokens(request.total_chars):>8} {repeated:>9} {_tokens(request.new_chars):>9}"
        )
    groups: dict[tuple[str, str], list[Request]] = {}
    for request in requests:
        groups.setdefault((request.protocol, request.model), []).append(request)
    print()
    for (protocol, model), rows in sorted(groups.items()):
        total = sum(row.total_chars for row in rows)
        new = sum(row.new_chars for row in rows)
        print(
            f"{model or '(no model)'} via {protocol}: {len(rows)} requests, "
            f"~{_tokens(total // len(rows))} tokens each, "
            f"~{_tokens(new // len(rows))} new tokens each ({_percent(new, total)} of all input)"
        )


def print_items(request: Request, *, full: bool) -> None:
    print(f"Request {request.number}: {request.model} via {request.protocol}, {request.time}")
    rows = [("tools", request.tools), ("instructions", request.instructions)]
    rows += [
        (f"{i} {role}", text)
        for i, (role, text) in enumerate(zip(request.roles, request.item_text, strict=True))
    ]
    for label, text in rows:
        if not text:
            continue
        print(f"\n--- {label}: {len(text)} chars, ~{_tokens(len(text))} tokens")
        if full:
            print(_readable(text))
        else:
            preview = _readable(text).replace("\n", " ")
            print(preview[:240] + ("..." if len(preview) > 240 else ""))


def _readable(text: str) -> str:
    """Show the strings inside a JSON part as plain text, one per line."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    strings: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            strings.append(node)
        elif isinstance(node, Mapping):
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return "\n".join(strings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "paths", nargs="+", type=Path, help="capture folders or requests-*.jsonl files"
    )
    parser.add_argument("--show", type=int, metavar="N", help="list the parts of request N")
    parser.add_argument("--text", type=int, metavar="N", help="print the full text of request N")
    parser.add_argument("--json", action="store_true", help="print one JSON object per request")
    args = parser.parse_args(argv)
    requests = load_requests(args.paths)
    if not requests:
        print("No saved requests found.", file=sys.stderr)
        return 1
    chosen = args.show or args.text
    if chosen:
        if not 1 <= chosen <= len(requests):
            print(f"There are {len(requests)} requests.", file=sys.stderr)
            return 2
        print_items(requests[chosen - 1], full=bool(args.text))
        return 0
    if args.json:
        for request in requests:
            print(
                json.dumps(
                    {
                        "number": request.number,
                        "source": request.source,
                        "time": request.time,
                        "protocol": request.protocol,
                        "model": request.model,
                        "items": len(request.items),
                        "tools_chars": len(request.tools),
                        "instructions_chars": len(request.instructions),
                        "total_chars": request.total_chars,
                        "repeated_chars": request.shared_chars if request.previous else None,
                        "new_chars": request.new_chars,
                    },
                    ensure_ascii=False,
                )
            )
        return 0
    print_table(requests)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
