"""The ignore files of a folder, read without Git and ripgrep."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from .path_globs import ignore_patterns, is_ignored


def as_git_reads(folder: Path) -> list[str]:
    """The rules of the .gitignore in ``folder``."""
    # Alternatives in braces are ripgrep's; to Git a brace is a letter.
    return [
        re.sub(r"(?<!\\)\{", "[{]", pattern) for pattern in ignore_patterns(folder, (".gitignore",))
    ]


class IgnoreRules:
    """What the ignore files of a project leave out in ``base`` and below, each read once at most.

    Those between ``root``, the project's own folder, and ``base`` count too; nothing above
    ``root`` is opened. A ``base`` that is itself left out whole was asked for by its name, and
    only its own files count then. ``read`` gives the rules of one folder; by default those that
    ripgrep knows.
    """

    def __init__(
        self,
        base: Path,
        read: Callable[[Path], list[str]] = ignore_patterns,
        *,
        root: Path | None = None,
    ) -> None:
        self._root = root or base
        self._base = base.relative_to(self._root).parts
        self._read = read
        self._by_folder: dict[tuple[str, ...], list[tuple[str, list[str]]] | None] = {}
        self.found_any = False

    def _rules_in(self, folder: tuple[str, ...]) -> list[tuple[str, list[str]]] | None:
        """The rules that count in ``folder``, from the outermost in. None: it is left out whole."""
        if folder in self._by_folder:
            return self._by_folder[folder]
        rules = self._rules_in(folder[:-1]) if folder else []
        rel = "/".join(folder)
        if rules is not None and folder and is_ignored(rel, rules, is_dir=True):
            rules = None
        if folder == self._base and (
            # No file has this name, so a rule that takes it takes all ("ausgabe/*").
            rules is None or is_ignored(f"{rel}/\0", rules)
        ):
            rules = []
        if rules is not None and (patterns := self._read(self._root.joinpath(*folder))):
            self.found_any = True
            rules = [*rules, (f"{rel}/" if folder else "", patterns)]
        self._by_folder[folder] = rules
        return rules

    def leave_out(self, parts: tuple[str, ...], *, is_dir: bool = False) -> bool:
        """Whether they leave out the file, or the folder, at ``parts`` below ``base``."""
        parts = (*self._base, *parts)
        rules = self._rules_in(parts[:-1])
        return rules is None or is_ignored("/".join(parts), rules, is_dir=is_dir)

    def leave_out_folder_of(self, parts: tuple[str, ...]) -> bool:
        """Whether they leave out a folder between ``base`` and the file at ``parts``."""
        return self._rules_in((*self._base, *parts[:-1])) is None
