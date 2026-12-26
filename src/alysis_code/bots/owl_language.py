"""Check Owl prompts, copy and recorded replies for exposed diagnostic records."""

from __future__ import annotations

import argparse
import json
import subprocess
import unicodedata
from pathlib import Path

from .owl_rules import SECTIONS
from .owl_system import ROUTINE_PROTOCOL


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().replace("’", "'")


def language_violations(text: str, *, reply: bool = False) -> list[str]:
    """Check record boundaries only. Authored wording and formatting are unrestricted. A reply may
    quote a record; a prompt and the app's copy never do."""
    from ..owls_failures import diagnostic_record, quotes_record

    exposed = diagnostic_record(text, authored=True) if reply else quotes_record(text)
    return ["diagnostic record"] if exposed else []


def prompt_violations(label: str, text: str) -> list[str]:
    return language_violations(text)


def _strings(value, path: str):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, entry in value.items():
            yield from _strings(entry, f"{path}.{key}")
    elif isinstance(value, list):
        for index, entry in enumerate(value):
            yield from _strings(entry, f"{path}[{index}]")


def _app_copy(path: Path):
    # The copy module contains only literal tables and formatters. Read all four raw
    # tables so a locale fallback or replacement parameter can't mask a bad value.
    script = """
        import { readFileSync } from 'node:fs';
        import { stripTypeScriptTypes } from 'node:module';
        const source = stripTypeScriptTypes(readFileSync(process.argv[1], 'utf8'));
        const suffix = '\\nexport { decisions, connectWords, secretWords, copy, artifactCopy };';
        const module = await import('data:text/javascript;base64,' + Buffer.from(source + suffix).toString('base64'));
        console.log(JSON.stringify(Object.fromEntries(Object.entries(module).filter(([, value]) => typeof value === 'object'))));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, str(path)],
        check=True,
        stdout=subprocess.PIPE,
    )
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-copy", type=Path)
    parser.add_argument("--cassette", type=Path)
    args = parser.parse_args()
    errors = [
        f"prompt.{label}: {issue}"
        for label, text in (*SECTIONS, ("ROUTINE PROTOCOL", ROUTINE_PROTOCOL))
        for issue in prompt_violations(label, text)
    ]
    engine_copy = Path(__file__).parents[1] / "owls_failure_copy.json"
    sources = {"engine copy": json.loads(engine_copy.read_text(encoding="utf-8"))}
    if args.app_copy:
        sources["app copy"] = _app_copy(args.app_copy)
        sources["app copy literals"] = args.app_copy.read_text(encoding="utf-8")
    for source, value in sources.items():
        errors.extend(
            f"{path}: {issue}"
            for path, text in _strings(value, source)
            for issue in language_violations(text)
        )
    if args.cassette:
        cases = json.loads(args.cassette.read_text(encoding="utf-8"))
        for case in cases:
            for entry in case["recorded"]:
                if entry[0] in {"reply", "ack", "milestone", "card"}:
                    errors.extend(
                        f"{case['id']}: {issue}"
                        for issue in language_violations(entry[1], reply=entry[0] == "reply")
                    )
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
