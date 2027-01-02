"""Adapt literal Git inspection commands to the fixed read-only worker.

This is not a shell interpreter. Only a single literal Git invocation is parsed;
write commands, shell syntax and executable overrides never enter this adapter.
The result explicitly identifies the inspection backend instead of claiming a
Git executable was launched.
"""

from __future__ import annotations

import fnmatch
import io
import os
import re
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from unicodedata import combining, east_asian_width

from .sensitive_paths import git_names_secret_file, secret_files_note, sensitive_path_category
from .shell_command_lexer import split_simple_commands
from .tools.git import SECRET_CHANGES_NOTE, GitError

VERBS = frozenset({"status", "diff", "log", "show", "blame", "rev-parse", "ls-files", "branch"})


class AskGit(GitError):
    """The reader cannot answer this as Git does. Git itself is asked, if that is allowed."""


def _show(reader, directory, revision, path, literal):
    from dulwich.patch import write_object_diff

    with reader._open(directory) as repo:
        target = reader._revision(repo, revision)
        parent = repo[target.parents[0]].tree if target.parents else None
        output = io.BytesIO()
        statistics, summaries, changed_names, name_status = [], [], [], []
        insertions = deletions = 0
        matched = path is None
        if path is not None:
            prefix = directory.relative_to(Path(repo.path)).as_posix()
            pattern = path if prefix == "." else prefix + "/" + path
            if pattern.startswith(":"):
                raise GitError("Unsupported pathspec magic; use --literal-pathspecs")
        for (old, new), (oldmode, newmode), (oldsha, newsha) in repo.object_store.tree_changes(
            parent, target.tree
        ):
            names = [name.decode("utf-8", "replace") for name in (old, new) if name is not None]
            if path is not None and not any(
                name == pattern
                or name.startswith(pattern.rstrip("/") + "/")
                or (not literal and fnmatch.fnmatchcase(name, pattern))
                for name in names
            ):
                continue
            matched = True
            start = output.tell()
            write_object_diff(
                output, repo.object_store, (old, oldmode, oldsha), (new, newmode, newsha)
            )
            patch_lines = output.getvalue()[start:].splitlines()
            added = sum(
                line.startswith(b"+") and not line.startswith(b"+++") for line in patch_lines
            )
            removed = sum(
                line.startswith(b"-") and not line.startswith(b"---") for line in patch_lines
            )
            insertions += added
            deletions += removed
            name = reader._quoted(new or old)
            changed_names.append(name + "\n")
            name_status.append(
                ("A" if old is None else "D" if new is None else "M") + "\t" + name + "\n"
            )
            binary = any(line.startswith(b"Binary files ") for line in patch_lines)
            statistics.append(
                f" {name} | "
                + (
                    "Bin"
                    if binary
                    else f"{added + removed} " + "+" * min(added, 30) + "-" * min(removed, 30)
                )
                + "\n"
            )
            if old is None or new is None:
                summaries.append(
                    f" {'create' if old is None else 'delete'} mode {(newmode or oldmode):06o} {name}\n"
                )
            elif oldmode != newmode:
                summaries.append(f" mode change {oldmode:06o} => {newmode:06o} {name}\n")
        if not matched:
            return None  # Like git show -- <unmatched-pathspec>: success, no output.
        excerpt, truncated = reader._clip_text(
            output.getvalue().decode("utf-8", "replace"), max_chars=6000
        )
        return {
            "commit": reader._metadata(target, 1200),
            "patch_excerpt": excerpt,
            "patch_truncated": truncated,
            "stat": "".join(statistics)
            + (
                f" {len(statistics)} file(s) changed, {insertions} insertion(s), {deletions} deletion(s)\n"
                if statistics
                else ""
            ),
            "summary": "".join(summaries),
            "name-only": "".join(changed_names),
            "name-status": "".join(name_status),
        }


def literal_git_argv(command: str) -> list[str] | None:
    if len(command) > 8000:
        return None
    # Preserve literal quoted argv before the conservative approval lexer
    # rejects opaque-looking text even inside quotes. Double-quoted expansion
    # is not literal; unquoted expressions remain rejected. No shell executes
    # the restored strings in the native Git path.
    selectors = {}
    unsafe = False

    def token(value):
        key = "ALYSIS_GIT_LITERAL_" + uuid.uuid4().hex
        while key in command or key in selectors:
            key = "ALYSIS_GIT_LITERAL_" + uuid.uuid4().hex
        selectors[key] = value
        return key

    def quoted(match):
        nonlocal unsafe
        if match["here"] is not None:
            quote, content = match["here"], match["text"]
        else:
            quote, content = match[0][0], match[0][1:-1]
            # What is left of a text block that is not one: its marks would end up in the text.
            unsafe |= match.string[: match.start()].endswith("@") and content[:1] in "\r\n"
            content = content.replace(quote * 2, quote)
        if quote == '"' and any(c in content for c in "$`"):
            unsafe = True
        return quote + token(content) + quote

    # PowerShell's text block (@' to '@ on lines of their own) comes before plain quotes.
    text = re.sub(
        r"(?<!\S)@(?P<here>['\"])[ \t]*\r?\n(?P<text>.*?)\r?\n(?P=here)@(?!\S)"
        r"|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"",
        quoted,
        command.strip(),
        flags=re.DOTALL,
    )
    # A line break inside quotes belongs to a commit message; elsewhere it ends the command.
    if unsafe or any(c in text for c in "$`#\n\r"):
        return None
    # Unquoted numeric reflog selectors are also unambiguous Git literals.
    text = re.sub(r"[A-Za-z0-9_./-]*@\{[0-9]+\}", lambda match: token(match[0]), text)
    parsed = split_simple_commands(text, dialect="powershell", strict=True)
    if not parsed or len(parsed) != 1 or parsed[0].separator_before or parsed[0].redirects:
        return None
    if command.rstrip().endswith((";", "&", "|", ">", "<")):
        return None
    words = list(parsed[0].words)
    for key, selector in selectors.items():
        words = [word.replace(key, selector) for word in words]
    if not words or words.pop(0).lower() not in {"git", "git.exe"}:
        return None
    prefix = []
    while words and words[0] in {"--no-pager", "--no-optional-locks", "--literal-pathspecs"}:
        prefix.append(words.pop(0))
    return prefix + words if words else None


_DIFF_VIEWS = ("--numstat", "--stat", "--shortstat", "--summary")
_DIFF_NAMES = ("--name-only", "--name-status")
# What the reader does anyway: no colour, no program of the repository, no pager.
_DIFF_AS_IT_IS = frozenset({"--no-ext-diff", "--no-textconv", "--no-color", "--color=never"})
_MOST_DIFF_CHARS = 20_000


def _diff_request(words: list[str], paths: list[str] | None, *, literal: bool = False):
    """The options and the other words of a ``git diff`` that the reader can answer as Git does.

    ``None`` for any other, which real Git answers in the sandbox of ordinary commands.
    """
    options = {word for word in words if word.startswith("-")}
    others = [word for word in words if not word.startswith("-")]
    known = {"--cached", "--staged", "--patch", "-p", "-u", *_DIFF_VIEWS, *_DIFF_NAMES}
    if options - known - _DIFF_AS_IT_IS:
        return None
    names = options.intersection(_DIFF_NAMES)
    if names and (len(names) > 1 or options.intersection({"--patch", "-p", "-u", *_DIFF_VIEWS})):
        return None
    for word in others:
        # A file inside a commit, a pattern, a common ancestor or a place in the reflog.
        if any(sign in word for sign in (":", "*", "?", "[", "...", "@{", "\\")):
            return None
        if word.startswith(("..", "/")):
            return None
    for path in paths or []:
        name = path.removeprefix(":(literal)")
        exact = literal or name != path
        if name.startswith(("..", "/", ":")) or (not exact and any(c in name for c in "*?[:")):
            return None
    return options, others


def _compared(reader, repo, word: str) -> list:
    """What a word of ``git diff`` compares, the older one first."""
    if ".." in word:
        return [reader._tree_or_revision(repo, end or "HEAD") for end in word.split("..", 1)]
    if word.endswith("^!"):  # what this commit changed
        commit = reader._revision(repo, word[:-2])
        if len(commit.parents) == 1:
            return [repo[commit.parents[0]], commit]
        raise GitError("Several commits before this one")
    return [reader._tree_or_revision(repo, word)]


def _diff_operands(reader, repo, directory: Path, others: list[str], paths: list[str] | None):
    """The commits and the paths among the words, told apart as Git does."""
    commits = []
    found = []
    for word in others:
        there = os.path.lexists(directory / word)
        named = None
        if not found:  # after the first path, all the others are paths
            with suppress(GitError):
                named = _compared(reader, repo, word)
        if named is not None and (paths is not None or not there):
            commits.extend(named)
        elif named is None and paths is None and there:
            found.append(word)
        else:
            what = "both revision and filename" if named else "unknown revision or path"
            raise (GitError if named else AskGit)(
                f"ambiguous argument '{word}': {what}. "
                "Use '--' to separate paths from revisions: git diff [<revision>...] -- [<file>...]"
            )
    if len(commits) > 2:
        raise AskGit("Two revisions at most can be compared")
    return commits, [*found, *(paths or [])]


def _counted(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _totals(changes) -> str:
    changes = [change for change in changes if change.status != "U"]
    if not changes:
        return " 0 files changed\n"
    counts = [change.line_counts() or (0, 0) for change in changes]
    added, removed = (sum(numbers) for numbers in zip(*counts, strict=True))
    parts = [f" {_counted(len(changes), 'file')} changed"]
    if added or not removed:
        parts.append(_counted(added, "insertion") + "(+)")
    if removed or not added:
        parts.append(_counted(removed, "deletion") + "(-)")
    return ", ".join(parts) + "\n"


def _columns(name: str) -> int:
    """How wide a name is on a screen, where Chinese or Japanese signs take two places."""
    return sum(
        0 if combining(sign) else 2 if east_asian_width(sign) in "WF" else 1 for sign in name
    )


def _stat(reader, changes) -> str:
    """A line for each file, as wide as Git makes it where no terminal says otherwise."""
    rows = [
        (reader._quoted(change.path), change.line_counts(), change.status) for change in changes
    ]
    width = max(_columns(name) for name, _, _ in rows)
    digits = max(len(str(sum(counts))) if counts else 3 for _, counts, _ in rows)
    room = max(10, 80 - width - digits - 6)
    most = max((sum(counts) for _, counts, _ in rows if counts), default=0)

    def signs(number: int) -> int:
        if most <= room or not number:
            return number
        return 1 + number * (room - 1) // most

    lines = []
    for name, counts, status in rows:
        name += " " * (width - _columns(name))
        if status == "U":
            lines.append(f" {name} | Unmerged\n")
            continue
        if counts is None:
            lines.append(f" {name} | {'Bin':>{digits}}\n")
            continue
        fewer = signs(min(counts))
        more = max(signs(sum(counts)), 2 if fewer else 0) - fewer
        added, removed = (fewer, more) if counts[0] < counts[1] else (more, fewer)
        graph = "+" * added + "-" * removed
        lines.append(f" {name} | {sum(counts):>{digits}} {graph}".rstrip() + "\n")
    return "".join(lines) + _totals(changes)


def _numstat(reader, changes) -> str:
    counted = [(change.line_counts() or ("-", "-"), change.path) for change in changes]
    return "".join(f"{a}\t{r}\t{reader._quoted(path)}\n" for (a, r), path in counted)


def _summary(reader, changes) -> str:
    lines = []
    for change in changes:
        name = reader._quoted(change.path)
        if change.status == "A":
            lines.append(f" create mode {change.new_mode:06o} {name}\n")
        elif change.status == "D":
            lines.append(f" delete mode {change.old_mode:06o} {name}\n")
        elif change.old_mode != change.new_mode:
            lines.append(f" mode change {change.old_mode:06o} => {change.new_mode:06o} {name}\n")
    return "".join(lines)


def _not_shown(secret_files) -> str:
    if not secret_files:
        return ""
    said = secret_files_note(secret_files, instead=SECRET_CHANGES_NOTE)["secret_files_left_out"]
    more = said["count"] - len(said["files"])
    listed = ", ".join(said["files"]) + (f" and {more} more" if more else "")
    return f"Not shown: {listed}. {said['note']}\n"


def _warning(answer):
    note = answer.get("settings_note")
    return f"warning: {note}\n" if note else ""


def _diff(
    reader, directory: Path, words: list[str], paths: list[str] | None, *, literal: bool
) -> dict:
    request = _diff_request(words, paths, literal=literal)
    if request is None:
        raise GitError("Unsupported diff option; use git_diff")
    options, others = request
    views = [view for view in _DIFF_VIEWS if view in options]
    names = next((view for view in _DIFF_NAMES if view in options), None)
    with_patch = not (views or names) or bool(options & {"--patch", "-p", "-u"})
    secret_files: set[str] = set()
    with reader._open(directory) as repo:
        commits, found = _diff_operands(reader, repo, directory, others, paths)
        staged = bool(options & {"--cached", "--staged"})
        if staged and len(commits) > 1:
            raise GitError("The index can be compared with one revision only")
        compared = {
            "staged": staged,
            "since": commits[0] if commits else None,
            "until": commits[1] if len(commits) > 1 else None,
        }
        selected = [
            reader._path(repo, directory, path.removeprefix(":(literal)")) for path in found
        ]
        # A file that the command names itself was decided on with the command. Any other that
        # may hold secrets is left out, like its lines in a search. Its name tells nothing.
        asked = [
            path
            for word, path in zip(found, selected, strict=True)
            if git_names_secret_file(word) and sensitive_path_category(os.fsdecode(path))
        ]
        changes = list(
            reader.file_changes(
                repo,
                **compared,
                selected=selected or None,
                secret_files=secret_files if with_patch else None,
            )
        )
        if with_patch and asked:
            changes += reader.file_changes(repo, **compared, selected=asked)
            secret_files = {
                name for name in secret_files if not reader._matches(name.encode("utf-8"), asked)
            }
        if (
            staged
            and {"A", "D"} <= {change.status for change in changes}
            and reader.finds_renames(repo)
        ):
            raise AskGit("Git may show a deleted and a new file as one that was renamed")
        changes = sorted(dict.fromkeys(changes), key=lambda change: change.path)
    output = ""
    if names:
        for path, statuses in groupby(changes, key=lambda change: change.path):
            status = next(statuses).status + "\t" if names == "--name-status" else ""
            output += f"{status}{reader._quoted(path)}\n"
    if changes:
        write = {
            "--numstat": lambda: _numstat(reader, changes),
            "--stat": lambda: _stat(reader, changes),
            "--shortstat": lambda: _totals(changes),
            "--summary": lambda: _summary(reader, changes),
        }
        output += "".join(write[view]() for view in views)
    if with_patch:
        patch = b"".join(change.patch for change in changes).decode("utf-8", "replace")
        output += ("\n" if output and patch else "") + patch
    by_line_ends = not (compared["staged"] or compared["until"])
    note = _warning(reader.unread_settings_note()) if by_line_ends else ""
    note += _not_shown(secret_files)
    return {
        "stdout": output[:_MOST_DIFF_CHARS],
        "stderr": note,
        "exit_code": 0,
        "truncated": len(output) > _MOST_DIFF_CHARS,
    }


_STATUS_OPTIONS = frozenset(
    {
        "--porcelain",
        "--porcelain=v1",
        "--porcelain=v2",
        "--porcelain=2",
        "--short",
        "-s",
        "--branch",
        "-b",
        "-sb",
        "-bs",
        "--untracked-files=all",
        "--untracked-files=normal",
        "--untracked-files=no",
        "-uno",
    }
)


def _reader_answers(verb: str, words: list[str], paths: list[str] | None, *, literal: bool) -> bool:
    """Whether the reader can do what these words ask. Real Git in the sandbox does the rest."""
    if verb == "status":
        return not paths and _STATUS_OPTIONS.issuperset(words)
    if verb == "ls-files":
        others = "--others" in words and {"--others", "--exclude-standard"}.issuperset(words)
        patterns = [] if literal else [p for p in paths or [] if not p.startswith(":(literal)")]
        if any(sign in path for path in patterns for sign in "*?[:"):
            return False
        return (others or words in ([], ["--cached"])) and len(paths or []) < 2
    if verb == "diff":
        return _diff_request(words, paths, literal=literal) is not None
    return verb != "blame"


def inspection_argv(command: str) -> list[str] | None:
    argv = literal_git_argv(command)
    if not argv:
        return None
    words = [*argv]
    while words and words[0].startswith("--"):
        words.pop(0)
    if not words or words[0] not in VERBS:
        return None
    if (
        words[0] == "branch"
        and len(words) > 1
        and words[1] not in {"--list", "--show-current", "-a", "--all", "-r", "--remotes"}
    ):
        return None
    literal, verb, words, paths = _parts(argv)
    return argv if _reader_answers(verb, words, paths, literal=literal) else None


def _parts(argv: list[str]) -> tuple[bool, str, list[str], list[str] | None]:
    """Whether paths are no patterns, the verb, the words after it and the paths after ``--``."""
    start = next(index for index, word in enumerate(argv) if not word.startswith("--"))
    words, paths = argv[start + 1 :], None
    if "--" in words:
        paths = words[words.index("--") + 1 :]
        words = words[: words.index("--")]
    return "--literal-pathspecs" in argv[:start], argv[start], words, paths


def shows_text(argv: list[str]) -> bool:
    """Whether the answer to these words, which the reader took, holds the text of files."""
    _literal, verb, words, _paths = _parts(argv)
    if verb != "diff":
        return verb not in {"status", "ls-files", "branch", "rev-parse"}
    return bool({"-p", "-u", "--patch"} & {*words}) or not {*_DIFF_VIEWS, *_DIFF_NAMES} & {*words}


def diff_without_secrets(run, directory: Path, argv: list[str]):
    """What Git itself prints for a ``git diff`` that the reader took and then couldn't answer.

    As in the reader, a file that may hold secrets is left out and named unless the person was
    asked about the command because of it. ``run`` starts Git with some words.
    """
    from .tools.git import NOT_LEFT_OUT, names_of_changes, paths_without, secret_names

    literal, _verb, words, paths = _parts(argv)
    options, others = _diff_request(words, paths, literal=literal)
    if paths is None:
        # The reader saw that each word is either a revision or a file that is there.
        paths = [word for word in others if os.path.lexists(directory / word)]
        others = [word for word in others if word not in paths]

    def exactly(path):
        return ":(literal)" + path.removeprefix(":(literal)")

    listing = ["diff", "--no-relative", "--name-status", "-z", "-M"]
    listing += [word for word in options if word in {"--cached", "--staged"}]

    def listed(chosen, commits=others):
        return run([*listing, *commits, "--", *chosen])

    scope = [exactly(path) for path in paths] or [":(top)"]
    first = listed(scope)
    if first.returncode:
        return first
    decided = set()
    asked = [exactly(path) for path in paths if git_names_secret_file(path)]
    if asked:
        decided = {name for names in names_of_changes(listed(asked).stdout) for name in names}
    # Git knows a renamed file only where it looks at both names, and what got another name since
    # the last commit may hold the secret text, whatever it is compared with.
    renamed = set()
    for commits in ([], others) if paths or others else ():
        everywhere = listed([":(top)"], commits)
        if everywhere.returncode:
            return everywhere
        renamed |= secret_names(everywhere.stdout)
    left_out = secret_names(first.stdout, renamed) - decided
    scope = paths_without(scope, left_out)
    programs = ["--no-ext-diff", "--no-textconv"]
    completed = run(["diff", "--no-relative", *programs, *sorted(options), *others, "--", *scope])
    # Git can read a name in its command another way than it stores it, and files can change
    # between two looks.
    if secret_names(listed(scope).stdout, renamed) - decided:
        raise GitError(NOT_LEFT_OUT)
    completed.stderr = _not_shown(left_out) + (completed.stderr or "")
    return completed


def git_shell_inspect(*, root: Path, argv: list[str], cwd: str = "."):
    from .tools import git_readonly as reader

    try:
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(a, str) or "\0" in a for a in argv)
        ):
            raise GitError("Invalid Git inspection arguments")
        directory = (root / cwd).resolve()
        directory.relative_to(root.resolve())
        words = list(argv)
        literal = False
        while words and words[0] in {"--no-pager", "--no-optional-locks", "--literal-pathspecs"}:
            literal |= words.pop(0) == "--literal-pathspecs"
        verb = words.pop(0)
        if verb not in VERBS:
            raise GitError("Not a Git inspection command")
        paths = []
        if "--" in words:
            index = words.index("--")
            paths, words = words[index + 1 :], words[:index]
        if len(paths) > 1 and verb != "diff":
            raise GitError("Use the dedicated Git tool to inspect one literal path at a time")
        path = paths[0] if paths else None
        if path is not None and verb != "diff":
            if path.startswith(":(literal)"):
                path, literal = path[len(":(literal)") :], True
            if verb != "show" and not literal and any(c in path for c in "*?[:"):
                raise GitError("Use --literal-pathspecs for an exact inspection path")
        output, warning, truncated = "", "", False
        if verb == "branch":
            with reader._open(directory) as repo:
                refs, _ = repo.refs.follow(b"HEAD")
                current = refs[-1].decode("utf-8")
                if words == ["--show-current"]:
                    output = (
                        current.removeprefix("refs/heads/") + "\n"
                        if current.startswith("refs/heads/")
                        else ""
                    )
                else:
                    remote = any(w in {"-a", "--all", "-r", "--remotes"} for w in words)
                    local = not any(w in {"-r", "--remotes"} for w in words)
                    patterns = [
                        w for w in words if w not in {"--list", "-a", "--all", "-r", "--remotes"}
                    ]
                    if paths or any(p.startswith("-") for p in patterns):
                        raise GitError("Unsupported branch inspection option")
                    for ref in sorted(repo.refs.keys()):
                        name = ref.decode("utf-8")
                        if local and name.startswith("refs/heads/"):
                            short = name.removeprefix("refs/heads/")
                        elif remote and name.startswith("refs/remotes/"):
                            short = name.removeprefix("refs/")
                        else:
                            continue
                        if not patterns or any(fnmatch.fnmatchcase(short, p) for p in patterns):
                            output += ("* " if name == current else "  ") + short + "\n"
        elif verb == "status":
            if paths or any(w not in _STATUS_OPTIONS for w in words):
                raise GitError("Unsupported status option; use git_status")
            version2 = any(w in {"--porcelain=v2", "--porcelain=2"} for w in words)
            untracked = (
                "all"
                if "--untracked-files=all" in words
                else "no"
                if any(w in {"--untracked-files=no", "-uno"} for w in words)
                else "normal"
            )
            branch = not words or any(w in {"--branch", "-b", "-sb", "-bs"} for w in words)
            answer = reader.git_status(
                root=directory,
                porcelain_v2=version2,
                untracked_files=untracked,
                branch_header=branch,
            )
            output, warning = answer["status"], _warning(answer)
            if version2:
                return {"stdout": output, "stderr": warning, "exit_code": 0, "truncated": False}
        elif verb == "diff":
            return _diff(reader, directory, words, paths if "--" in argv else None, literal=literal)
        elif verb in {"show", "log"}:
            revision, limit, format_value = "HEAD", 10, None
            no_patch = verb == "log"
            extra_views = []
            i = 0
            while i < len(words):
                value = words[i]
                if value in {
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--color=never",
                    "--end-of-options",
                }:
                    pass
                elif value in {"--no-patch", "-s"}:
                    no_patch = True
                elif value in {"--patch", "-p"}:
                    no_patch = False
                elif value in {"--stat", "--summary", "--name-only", "--name-status"}:
                    extra_views.append(value[2:])
                    no_patch = True
                elif value == "--oneline":
                    format_value = "%h %s"
                elif value.startswith(("--format=", "--pretty=")):
                    format_value = value.split("=", 1)[1]
                elif value in {"-n", "--max-count"}:
                    i += 1
                    limit = int(words[i])
                elif re.fullmatch(r"-\d+|-n\d+|--max-count=\d+", value):
                    limit = int(re.search(r"\d+", value)[0])
                elif value.startswith("-"):
                    raise GitError("Unsupported history option; use git_history")
                elif revision != "HEAD":
                    raise GitError("Only one revision is supported by this inspection command")
                else:
                    revision = value
                i += 1
            result = (
                _show(reader, directory, revision, path, literal)
                if verb == "show"
                else reader.git_history(
                    root=directory, mode=verb, ref=revision, path=path, limit=limit
                )
            )
            if result is None:
                return {"stdout": "", "stderr": "", "exit_code": 0, "truncated": False}
            commits = result["commits"] if verb == "log" else [result["commit"]]
            for item in commits:
                if format_value not in {None, "fuller", "full", "medium", "short", ""}:
                    format_value = format_value.removeprefix("format:")
                    if re.search(r"%(?!an|ae|aI|[Hhsbn%])", format_value):
                        raise GitError("Unsupported history format; use git_history")
                    fields = {
                        "%H": item["commit"],
                        "%h": item["short_commit"],
                        "%s": item["subject"],
                        "%an": item["author_name"],
                        "%ae": item["author_email"],
                        "%aI": item["authored_at"],
                        "%b": item["body_excerpt"],
                        "%n": "\n",
                        "%%": "%",
                    }
                    rendered = re.sub(
                        r"%an|%ae|%aI|%[Hhsbn%]",
                        lambda m, fields=fields: fields[m[0]],
                        format_value,
                    )
                    output += rendered + "\n"
                elif format_value != "":
                    output += f"commit {item['commit']}\nAuthor: {item['author_name']} <{item['author_email']}>\nAuthorDate: {item['authored_at']}\n"
                    if format_value in {"fuller", "full"}:
                        with reader._open(directory) as repo:
                            raw = reader._revision(repo, item["commit"])
                            date = datetime.fromtimestamp(
                                raw.commit_time, timezone(timedelta(seconds=raw.commit_timezone))
                            ).isoformat()
                            output += f"Commit: {raw.committer.decode('utf-8', 'replace')}\nCommitDate: {date}\n"
                    output += f"\n    {item['subject']}\n"
                    if item["body_excerpt"]:
                        output += "\n    " + item["body_excerpt"].replace("\n", "\n    ") + "\n"
                truncated |= item["body_truncated"]
                if extra_views:
                    shown = (
                        result
                        if verb == "show"
                        else _show(reader, directory, item["commit"], path, literal)
                    )
                    if shown:
                        for view in extra_views:
                            output += shown[view]
                if not no_patch:
                    shown = (
                        result
                        if verb == "show"
                        else reader.git_history(
                            root=directory, mode="show", ref=item["commit"], path=path
                        )
                    )
                    output += "\n" + shown["patch_excerpt"] + "\n"
                    truncated |= shown["patch_truncated"]
            truncated |= result.get("truncated", False)
        elif verb == "rev-parse":
            with reader._open(directory) as repo:
                if words == ["--show-toplevel"]:
                    output = str(Path(repo.path).resolve()) + "\n"
                elif words == ["--abbrev-ref", "HEAD"]:
                    output = (
                        repo.refs.follow(b"HEAD")[0][-1].removeprefix(b"refs/heads/").decode()
                        + "\n"
                    )
                elif len(words) == 1 and not words[0].startswith("-"):
                    output = reader._revision(repo, words[0]).id.decode() + "\n"
                else:
                    raise GitError("Unsupported revision inspection; use git_history")
        elif verb == "ls-files":
            with reader._open(directory) as repo:
                index = repo.open_index()
                if set(words) <= {"--others", "--exclude-standard"} and "--others" in words:
                    from dulwich.porcelain import get_untracked_paths

                    names = list(
                        get_untracked_paths(
                            repo.path,
                            repo.path,
                            index,
                            exclude_ignored="--exclude-standard" in words,
                            untracked_files="all",
                        )
                    )
                elif not words or words == ["--cached"]:
                    names = [p.decode("utf-8", "replace") for p in index.paths()]
                else:
                    raise GitError("Unsupported file-list option; use git_status")
                output = "".join(
                    name + "\n"
                    for name in sorted(names)
                    if path is None or name == path or name.startswith(path + "/")
                )
        else:
            raise GitError("Use git_history mode=blame for bounded line inspection")
        return {"stdout": output, "stderr": warning, "exit_code": 0, "truncated": truncated}
    except GitError as exc:
        return _failed(exc, ask_git=isinstance(exc, AskGit))
    except Exception as exc:  # noqa: BLE001 - what the library can't read, Git often can
        return _failed(exc, ask_git=True)


def _failed(error: Exception, *, ask_git: bool) -> dict:
    said = str(error) or type(error).__name__
    answer = {"stdout": "", "stderr": said + "\n", "exit_code": 2, "truncated": False}
    return {**answer, "ask_git": True} if ask_git else answer
