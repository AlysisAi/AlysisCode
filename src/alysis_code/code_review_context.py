"""What a code review knows about a change beside its code: what it is for, and the team's rules.

The rules are read from the state before the change, so a change can't set the rules it is judged by.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from .code_review_sources import GitOutput
from .skills.conventions import CONVENTION_FILENAMES

# Rules only for reviews come first, because the room can run out.
RULE_FILENAMES = ("REVIEW.md", *CONVENTION_FILENAMES)
MAX_PURPOSE_CHARS = 4_000
_MAX_RULES_BYTES = 24 * 1024
_MAX_BYTES_PER_FILE = 12 * 1024
_MAX_RULE_FOLDERS = 60  # Their names go into one command, and Windows takes only so many.
_MAX_COMMITS = 30
_MAX_MESSAGES_BYTES = 64 * 1024
_CUT = "[…]"
# Lines such as "Reviewed-by: Name <address>" name people, and say nothing about the change.
_PERSON_LINE = re.compile(r"^[A-Za-z][A-Za-z-]*-by:.*$\n?", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class TeamRules:
    path: str
    text: str

    def covers(self, paths: Iterable[str]) -> bool:
        """Whether one of ``paths`` lies in the folder that these rules are for."""
        folder = PurePosixPath(self.path).parent
        return any(folder in PurePosixPath(path).parents for path in paths)


def shortened(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else f"{text[:limit].rstrip()} {_CUT}"


def commit_messages(run_git: Callable[..., GitOutput], revisions: Sequence[str]) -> str:
    """What the commits say about themselves, the oldest first."""
    output = run_git(
        [
            "log",
            "--no-merges",
            "--reverse",
            f"--max-count={_MAX_COMMITS}",
            "--format=%B%x00",
            *revisions,
            "--",
        ],
        stdout_limit=_MAX_MESSAGES_BYTES,
    )
    if output.returncode != 0 and not output.stdout_truncated:
        return ""
    messages = output.stdout.decode("utf-8", errors="replace").split("\0")
    said = (_PERSON_LINE.sub("", message).strip() for message in messages)
    return "\n\n".join(dict.fromkeys(message for message in said if message))


def team_rules(
    run_git: Callable[..., GitOutput],
    revision: str,
    changed_files: Sequence[str],
    *,
    looks_binary: Callable[[bytes], bool],
) -> tuple[TeamRules, ...]:
    """The rules for these files, as they stood in ``revision``."""
    folders = dict.fromkeys(
        folder for path in changed_files for folder in reversed(PurePosixPath(path).parents)
    )
    nearest_root = sorted(folders, key=lambda folder: len(folder.parts))[:_MAX_RULE_FOLDERS]
    wanted = [(folder / name).as_posix() for name in RULE_FILENAMES for folder in nearest_root]
    there = _files(run_git, revision, wanted) if wanted else set()
    rules: list[TeamRules] = []
    room = _MAX_RULES_BYTES
    for path in wanted:
        if path not in there or room <= 0:
            continue
        output = run_git(
            ["cat-file", "blob", f"{revision}:{path}"], stdout_limit=min(room, _MAX_BYTES_PER_FILE)
        )
        if looks_binary(output.stdout) or (output.returncode and not output.stdout_truncated):
            continue
        text = output.stdout.decode("utf-8", errors="ignore").replace("\r\n", "\n").strip()
        text = f"{text}\n{_CUT}" if text and output.stdout_truncated else text
        same = [rule for rule in rules if rule.text == text]
        if not text or any(rule.covers([path]) for rule in same):
            continue
        # The same rules for another folder are said once, with both names.
        room -= 0 if same else len(output.stdout)
        rules.append(TeamRules(path, text))
    return tuple(rules)


def _files(run_git: Callable[..., GitOutput], revision: str, paths: Sequence[str]) -> set[str]:
    """Which of ``paths`` are files there. A link isn't one: what it leads to is read by its name."""
    output = run_git(
        ["ls-tree", "-z", "--full-tree", revision, "--", *paths], stdout_limit=1024 * 1024
    )
    entries = (entry.partition("\t") for entry in os.fsdecode(output.stdout).split("\0"))
    return {path for kind, _, path in entries if kind.startswith("100")}
