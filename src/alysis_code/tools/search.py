from __future__ import annotations

import base64
import codecs
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from typing import Any, TextIO

from ..command_text import command_text
from ..file_worker_confinement import worker_is_confined
from ..host_programs import host_program
from ..linked_folders import has_second_name, walk_without_links
from ..patient_wait import PatientLimit, ProgressWatch, WorkDone, process_tree_work
from ..process_reaping import run_patiently
from ..project_folders import containing_root
from ..sensitive_paths import in_key_folder
from ..unicode_text import ALIKE_CHARACTERS
from .errors import SearchError
from .path_globs import clean_globs, glob_matches, matches_globs

# Whether a ripgrep file runs with these options. Asking starts it, which takes longer than
# most searches.
_RG_RUNS_WITH: dict[tuple[tuple[Any, ...], tuple[str, ...]], bool] = {}
_SEARCH_RG_MAX_MATCHES_PER_FILE = 8
_SEARCH_RG_MAX_MATCH_TEXT_CHARS = 240
_SEARCH_RG_MAX_OUTPUT_CHARS = 12_000
_SEARCH_RG_MAX_CONTEXT_LINES = 5
_SEARCH_RG_MAX_RESULTS = 500
_RG_PROBE_LIMIT = PatientLimit(quiet_s=5, longest_s=60)
# The time one search gets to work. On a busy computer that takes longer on the clock.
_SEARCH_RG_TIMEOUT_S = 15.0
# On a line of a few megabytes, such as a JSON file without line breaks, ``re`` can take minutes
# or hours, and nothing can stop it. Longer lines go to ``regex``, which takes a time limit.
_LONG_LINE_CHARS = 10_000
# A pattern that names the carriage return itself, as a character or as an escape. "[^\r\n]" only
# keeps it out, and "\\r" is a backslash and a letter: both are passed over.
_CARRIAGE_RETURN_RE = re.compile(
    r"\[\^\]?(?:\\.|\[:\^?\w+:\]|[^\]\\])*\]|\\\\|(\r|\\r|\\x0[dD]|\\u000[dD]|\\[xuU]\{0*[dD]\})",
    re.DOTALL,
)
_SEARCH_RG_LONGEST_S = 45.0
_ENCODING_CHECK_LIMIT = PatientLimit(quiet_s=5, longest_s=30, busy_s=15)
_SEARCH_RG_MAX_NOT_UTF8 = 10
# A line that isn't UTF-8: a continuation byte with no letter before it, or a letter that stops
# after its first byte. Text in the older encodings of every script has one of them.
_NOT_UTF8 = r"(?-u:(?:^|[\x00-\x7F])[\x80-\xBF]|[\xC0-\xFF](?:[\x00-\x7F\xC0-\xFF]|$))"


def _rg_file() -> tuple[Any, ...] | None:
    """The ripgrep that would run and what tells it from another one put in its place."""
    path = shutil.which("rg")
    if path is None:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    return path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _rg_runs_with(*options: str) -> bool:
    file = _rg_file()
    known = _RG_RUNS_WITH.get((file, options)) if file is not None else None
    if known is not None:
        return known
    try:
        done = run_patiently([host_program("rg"), *options, "--version"], limit=_RG_PROBE_LIMIT)
    except (OSError, subprocess.TimeoutExpired):
        return False  # Not kept: the next search may find a ripgrep that answers.
    if file is not None:
        _RG_RUNS_WITH[(file, options)] = done.returncode == 0
    return done.returncode == 0


def _rg_available() -> bool:
    return _rg_supports_no_config() or _rg_runs_with()


def _rg_supports_no_config() -> bool:
    return _rg_runs_with("--no-config")


def _clip_match_text(
    text: str, *, max_chars: int = _SEARCH_RG_MAX_MATCH_TEXT_CHARS, match_start: int = 0
) -> tuple[str, bool]:
    """A line within the limit: its start, or the part around a match further along it."""
    normalized = text.rstrip("\r\n")
    if len(normalized) <= max_chars:
        return normalized, False
    start = 0
    if match_start > max_chars // 2:
        start = max(0, min(match_start - max_chars // 4, len(normalized) - max_chars))
    clipped = ("..." if start else "") + normalized[start : start + max_chars].rstrip()
    if start + max_chars < len(normalized):
        clipped += "...(truncated)"
    return clipped, True


def _rg_bytes(value: Any) -> bytes:
    """A ripgrep JSON value: text, or base64 for what isn't UTF-8 (a file saved in an older
    encoding, a file name from another system)."""
    if not isinstance(value, dict):
        return b""
    text = value.get("text")
    if isinstance(text, str):
        return text.encode("utf-8", errors="surrogatepass")
    try:
        return base64.b64decode(value.get("bytes") or "")
    except (TypeError, ValueError):
        return b""


def _rg_match_start(data: dict[str, Any], line: bytes) -> int:
    """Where the first match starts in the decoded line."""
    submatches = data.get("submatches")
    first = submatches[0] if isinstance(submatches, list) and submatches else None
    start = first.get("start") if isinstance(first, dict) else None
    if not isinstance(start, int) or start <= 0:
        return 0
    return len(line[:start].decode("utf-8", errors="replace"))


def _rel_path(root: Path, path: Path) -> str:
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return os.fspath(path).replace("\\", "/")
    return os.fspath(rel).replace("\\", "/")


def _shown_path(rel_path: str) -> str:
    """A path as it can be written in a message: a name that isn't valid Unicode shows a mark."""
    return rel_path.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def _iter_candidate_files(
    *,
    root: Path,
    base: Path,
    globs: list[str],
    include_hidden: bool,
):
    if base.is_file():
        # ripgrep does not apply --glob filtering to an explicitly targeted file path
        yield base
        return

    # As in a shell, "*" leaves a name with a leading dot out and ".eslintrc*" asks for it.
    names_hidden = [
        glob for glob in globs if not glob.startswith("!") and glob.rpartition("/")[2][:1] == "."
    ]
    # Each folder's ignore rules with its ancestors', from the outermost in: (folder, patterns).
    rules_by_folder: dict[str, list[tuple[str, list[str]]]] = {}
    for current_root, dirnames, filenames in walk_without_links(base):
        folder = "" if Path(current_root) == base else _rel_path(base, Path(current_root)) + "/"
        rules = rules_by_folder.pop(current_root, [])
        if patterns := _ignore_patterns(Path(current_root)):
            rules = [*rules, (folder, patterns)]
        kept = []
        for dirname in sorted(dirnames):
            if dirname == ".git" or (not include_hidden and dirname.startswith(".")):
                continue
            if _is_ignored(f"{folder}{dirname}", rules, is_dir=True):
                continue
            kept.append(dirname)
            rules_by_folder[os.path.join(current_root, dirname)] = rules
        dirnames[:] = kept
        for filename in sorted(filenames):
            path = Path(current_root) / filename
            if path.is_symlink() or not path.is_file():
                continue
            base_rel = f"{folder}{filename}"
            # Hidden folders are out already, except the searched one, which was asked for.
            if (
                not include_hidden
                and filename.startswith(".")
                and not any(glob_matches(glob, base_rel) for glob in names_hidden)
            ):
                continue
            if not matches_globs(base_rel, globs):
                continue
            # As in ripgrep, a pattern that asks for a file wins over one that ignores it.
            if all(glob.startswith("!") for glob in globs) and _is_ignored(base_rel, rules):
                continue
            yield path


def _ignore_patterns(folder: Path) -> list[str]:
    patterns: list[str] = []
    for name in (".gitignore", ".ignore", ".rgignore"):
        try:
            text = (folder / name).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            pattern = line.strip()
            if pattern and not pattern.startswith("#"):
                patterns.append(pattern)
    return patterns


def _is_ignored(rel_path: str, rules: list[tuple[str, list[str]]], *, is_dir: bool = False) -> bool:
    """Whether ignore files leave a path out: the innermost folder's last match decides."""
    for folder, patterns in reversed(rules):
        inner = rel_path[len(folder) :]
        for pattern in reversed(patterns):
            if glob_matches(pattern.removeprefix("!"), inner, is_dir=is_dir):
                return not pattern.startswith("!")
    return False


def _context_entries_from_lines(
    lines: dict[int, str],
    *,
    line_number: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    text_truncated = False
    for number, line in lines.items():
        if number == line_number:
            continue
        clipped_text, clipped = _clip_match_text(line)
        (before if number < line_number else after).append({"line": number, "text": clipped_text})
        text_truncated = text_truncated or clipped
    return before, after, text_truncated


def _safe_bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _open_text(path: Path) -> TextIO:
    """A file's text as ripgrep reads it: UTF-8, or UTF-16 when a byte order mark says so, and
    lines that end only at a line feed, so that the numbers are those of the file tools."""
    with path.open("rb") as handle:
        mark = handle.read(2)
    encoding = "utf-16" if mark in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else "utf-8-sig"
    return path.open(encoding=encoding, errors="replace", newline="\n")


def _looks_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        head = handle.read(8192)
    return b"\0" in head and not head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))


def _read_context_lines(
    *, root: Path, path: Path, line_number: int, before: int, after: int
) -> dict[int, str]:
    """The lines around a match, by their numbers. Empty when the file can't be read."""
    first = max(1, line_number - before)
    try:
        resolved = path.resolve()
        containing_root(root, resolved)
        with _open_text(resolved) as handle:
            return dict(enumerate(islice(handle, first - 1, line_number + after), start=first))
    except (OSError, ValueError):
        return {}


def _names_a_carriage_return(pattern: str) -> bool:
    """Whether a pattern looks for the "\\r" itself. For all others, "$" is the end of a line in
    files from Windows too, which end their lines with it."""
    return any(found[1] for found in _CARRIAGE_RETURN_RE.finditer(pattern))


#: For a plain space, quote or dash: what finds it and the special ones that texts have there.
_ALIKE = {
    plain: f"[{alike}{re.escape(plain) if plain == '-' else plain}]"
    for plain, alike in ALIKE_CHARACTERS.items()
}
_REGEX_SIGNS = frozenset(r"\.+*?()|[]{}^$")


def _with_alike_characters(pattern: str, *, literal: bool) -> tuple[str, bool]:
    """The pattern, and whether it still is literal text, so that "3 €" also finds a price with a
    no-break space and "l'été" one with a curly apostrophe. Models write the plain ones."""
    if not any(plain in pattern for plain in _ALIKE):
        return pattern, literal
    if literal:
        return "".join(
            _ALIKE.get(char) or (f"\\{char}" if char in _REGEX_SIGNS else char) for char in pattern
        ), False
    if "[" in pattern or "(?" in pattern:  # there the same signs can mean something else
        return pattern, literal
    return re.sub(
        r"\\.|.", lambda m: _ALIKE.get(m.group()[-1], m.group()), pattern, flags=re.DOTALL
    ), False


def _pattern_spellings(pattern: str, *, literal: bool) -> list[str]:
    """The pattern as given and, for accented letters, in the other Unicode form: the same word
    can be saved with one character per letter or with its accents apart (names from macOS,
    text copied from PDFs), and looks the same either way."""
    spellings = [pattern]
    if literal or "[" not in pattern:  # apart, a letter is no longer one member of a set
        for form in ("NFC", "NFD"):
            other = unicodedata.normalize(form, pattern)
            if other not in spellings:
                spellings.append(other)
    return spellings


def _compile_python_matchers(
    *, pattern: str, literal: bool, case_sensitive: bool
) -> Callable[[str, float], int | None]:
    matchers = [
        _compile_python_matcher(pattern=wider, literal=as_is, case_sensitive=case_sensitive)
        for spelling in _pattern_spellings(pattern, literal=literal)
        for wider, as_is in [_with_alike_characters(spelling, literal=literal)]
    ]
    if len(matchers) == 1:
        return matchers[0]

    def _first_match(line: str, time_left: float) -> int | None:
        return min((at for m in matchers if (at := m(line, time_left)) is not None), default=None)

    return _first_match


def _compile_python_matcher(
    *, pattern: str, literal: bool, case_sensitive: bool
) -> Callable[[str, float], int | None]:
    """Where the first match starts in a line, or None. TimeoutError after ``time_left`` seconds."""
    if literal:
        needle = pattern if case_sensitive else pattern.casefold()

        def _literal_match(line: str, _time_left: float) -> int | None:
            start = (line if case_sensitive else line.casefold()).find(needle)
            return start if start >= 0 else None

        return _literal_match

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        rx = re.compile(pattern, flags=flags)
    except re.error as e:
        raise SearchError(f"Invalid regex: {e}") from e

    # A brace that is no repeat count is plain text to ``re``, and has a meaning of its own there.
    limited = re.sub(
        r"(?s)(\\(?:N\{[^}]*\}|.))|\{(?!\d+\}|\d*,\d*\})", lambda m: m[1] or r"\{", pattern
    )

    def _regex_match(line: str, time_left: float) -> int | None:
        if len(line) <= _LONG_LINE_CHARS:
            found = rx.search(line)
        else:
            import regex  # only here: each search starts a process that would have to load it

            found = regex.search(
                limited, line, flags=int(flags), timeout=time_left, concurrent=True
            )
        return found.start() if found is not None else None

    return _regex_match


def _rg_output_path_to_context_path(*, raw_path: str, root: Path) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return (root / path).resolve()


def _rg_rel_path(*, raw_path: str, root: Path) -> str:
    path = Path(raw_path)
    target = path if path.is_absolute() else root / path
    try:
        return os.fspath(target.resolve().relative_to(root)).replace("\\", "/")
    except (OSError, ValueError):
        return raw_path.replace("\\", "/")


def _queue_text_stream_lines(
    stream: Any,
    output_queue: queue.Queue[str | object],
    done_sentinel: object,
) -> None:
    try:
        for line in iter(stream.readline, ""):
            output_queue.put(line)
    finally:
        try:
            stream.close()
        except Exception:
            pass
        output_queue.put(done_sentinel)


def _collect_text_stream(stream: Any, collector: list[str]) -> None:
    try:
        for line in iter(stream.readline, ""):
            collector.append(line)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _stop_process(process: Any) -> int:
    try:
        process.terminate()
    except OSError:
        pass
    try:
        return int(process.wait(timeout=0.5))
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        return int(process.wait())


def _rg_error_path(line: str) -> Path | None:
    """The absolute path a ripgrep error line names, if it names one."""
    if not line.startswith("rg: "):
        return None
    # "rg: <path>: <reason>"; the reason itself has no ": ".
    path, separator, _reason = line[len("rg: ") :].rpartition(": ")
    if not separator or not path or not os.path.isabs(path):
        return None
    return Path(path)


def _is_outside(path: Path, base: Path) -> bool:
    for candidate in {Path(os.path.abspath(path)), Path(os.path.realpath(path))}:
        try:
            candidate.relative_to(base)
        except ValueError:
            continue
        return False
    return True


def _only_errors_outside(stderr_text: str, *, base: Path) -> bool:
    """Whether every ripgrep error is about a path outside the searched folder.

    Even with --no-ignore-parent, ripgrep opens ignore and Git files in the folders
    above the search (to learn where a repository starts) and reports those it can't
    read; a sandbox that grants only the searched folder refuses them. None of their
    rules apply to this search, so its results are complete. An error inside the
    folder, or one that names no path, still fails the search.
    """
    lines = [line.strip() for line in stderr_text.splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        path = _rg_error_path(line)
        if path is None or not _is_outside(path, base):
            return False
    return True


def _in_another_encoding(command: list[str], *, base: Path) -> list[Path] | None:
    """The text files that ``command``, ripgrep with the search's own scope, finds not to be UTF-8.

    None when it did not get to an answer.
    """
    try:
        done = run_patiently(
            [*command, "--files-with-matches", "--null", "-e", _NOT_UTF8, os.fspath(base)],
            limit=_ENCODING_CHECK_LIMIT,
            cwd=os.fspath(base if base.is_dir() else base.parent),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [Path(os.fsdecode(name)) for name in done.stdout.split(b"\0") if name]


def _other_encodings_note(paths: list[str] | None) -> dict[str, Any]:
    if paths is None:
        return {
            "encoding_not_checked": (
                "There was no time to look for text files that are not saved as UTF-8. The letters "
                "of this pattern can't be recognised in such a file, so it may still contain it."
            )
        }
    if not paths:
        return {}
    return {
        "not_utf8": {
            "files": sorted(paths)[:_SEARCH_RG_MAX_NOT_UTF8],
            "count": len(paths),
            "note": (
                "These text files are not saved as UTF-8, so the letters of this pattern could not "
                "be recognised in them. They may still contain it: read them with their own "
                "encoding before you say that it is not there."
            ),
        }
    }


def search_rg(
    *,
    root: Path,
    pattern: str,
    root_path: str = ".",
    globs: list[str] | None = None,
    max_results: int = 200,
    before_context: int = 0,
    after_context: int = 0,
    literal: bool = False,
    case_sensitive: bool = True,
    include_hidden: bool = False,
    without_links: bool = False,
    without_keys: bool = False,
) -> dict[str, Any]:
    root_abs = root.resolve()
    base = (root_abs / root_path).resolve()
    try:
        containing_root(root_abs, base)
    except ValueError as e:
        raise SearchError(f"root_path escapes root: {root_path}") from e
    if not base.exists():
        raise SearchError(f"Not found: {root_path}")
    if pattern == "":
        raise SearchError("pattern must be a non-empty string")

    safe_max_results = _safe_bounded_int(
        max_results,
        default=200,
        minimum=1,
        maximum=_SEARCH_RG_MAX_RESULTS,
    )
    safe_before_context = _safe_bounded_int(
        before_context,
        default=0,
        minimum=0,
        maximum=_SEARCH_RG_MAX_CONTEXT_LINES,
    )
    safe_after_context = _safe_bounded_int(
        after_context,
        default=0,
        minimum=0,
        maximum=_SEARCH_RG_MAX_CONTEXT_LINES,
    )
    cleaned_globs = clean_globs(globs, base=_rel_path(root_abs, base))
    matches: list[dict[str, Any]] = []
    per_file_match_counts: dict[str, int] = defaultdict(int)
    output_chars = 0
    truncated = False
    per_file_truncated = False
    match_text_truncated = False
    context_text_truncated = False
    timed_out = False

    elsewhere: dict[Path, bool] = {}

    def _belongs_elsewhere(path: Path) -> bool:
        """Whether ripgrep's match is in a hard-linked file, or in one that can't be asked."""
        if path not in elsewhere:
            try:
                elsewhere[path] = has_second_name(path)
            except OSError:
                elsewhere[path] = True
        return elsewhere[path]

    def _left_out(path: Path) -> bool:
        if without_links and _belongs_elsewhere(path):
            return True
        return without_keys and in_key_folder(_rel_path(root_abs, path))

    started = time.monotonic()
    limit = PatientLimit(quiet_s=_SEARCH_RG_TIMEOUT_S, longest_s=_SEARCH_RG_LONGEST_S)

    def _out_of_time(watch: ProgressWatch) -> bool:
        return time.monotonic() - started >= limit.longest_s or watch.verdict() is not None

    def _timeout_message(*, backend: str) -> str:
        return (
            f"{backend} search timed out after {time.monotonic() - started:.0f}s: no match yet, "
            "but not everything was searched; "
            "try a narrower root_path, globs, or pattern"
        )

    def _append_match(
        *,
        path: str,
        line_number: int,
        line_text: str,
        match_start: int = 0,
        source: Path,
    ) -> str:
        nonlocal output_chars, truncated, per_file_truncated, match_text_truncated
        nonlocal context_text_truncated
        if per_file_match_counts[path] >= _SEARCH_RG_MAX_MATCHES_PER_FILE:
            truncated = True
            per_file_truncated = True
            return "per_file_limit"
        clipped_text, clipped = _clip_match_text(line_text, match_start=match_start)
        entry = {
            "path": path,
            "line": int(line_number),
            "text": clipped_text,
        }
        if clipped:
            entry["text_truncated"] = True
            match_text_truncated = True
        if safe_before_context or safe_after_context:
            before, after, context_clipped = _context_entries_from_lines(
                _read_context_lines(
                    root=root_abs,
                    path=source,
                    line_number=int(line_number),
                    before=safe_before_context,
                    after=safe_after_context,
                ),
                line_number=int(line_number),
            )
            if before:
                entry["before_context"] = before
            if after:
                entry["after_context"] = after
            context_text_truncated = context_text_truncated or context_clipped
        entry_chars = len(json.dumps(entry, ensure_ascii=True, separators=(",", ":")))
        if len(matches) >= safe_max_results:
            truncated = True
            return "max_results"
        if matches and (output_chars + entry_chars) > _SEARCH_RG_MAX_OUTPUT_CHARS:
            truncated = True
            return "output_cap"
        matches.append(entry)
        per_file_match_counts[path] += 1
        output_chars += entry_chars
        return "appended"

    if _rg_available():
        # A bounded search must not open ignore/Git files above its search scope.
        # Those parents may be outside the OS sandbox's approved workspace.
        scope = [host_program("rg"), "--no-ignore-parent", "--no-require-git"]
        if _rg_supports_no_config():
            scope.append("--no-config")
        if worker_is_confined():
            # An ignore file can be a link to any file, whose lines would then shape the result.
            scope.append("--no-ignore")
        if include_hidden:
            scope.append("--hidden")
        for g in cleaned_globs:
            scope.extend(["--glob", g])
        if include_hidden:
            # Last, so that no pattern of the call brings Git's own files back.
            scope.extend(["--glob", "!.git", "--glob", "!.git/**"])
        cmd = [
            *scope,
            "--json",
            "--line-buffered",
            # One more than is shown, which tells that there are more. A log can hold
            # millions of matches, and reading them all leaves no time for other files.
            "--max-count",
            str(_SEARCH_RG_MAX_MATCHES_PER_FILE + 1),
        ]
        if _with_alike_characters(pattern, literal=bool(literal))[1]:
            cmd.append("--fixed-strings")
        if not case_sensitive:
            cmd.append("--ignore-case")
        # Without it, "$" never matches in a file with Windows line endings. With it, ripgrep
        # refuses a pattern that looks for those endings.
        if not _names_a_carriage_return(pattern) and _rg_runs_with("--crlf"):
            cmd.append("--crlf")
        for spelling in _pattern_spellings(pattern, literal=bool(literal)):
            cmd.extend(["-e", _with_alike_characters(spelling, literal=bool(literal))[0]])
        cmd.append(os.fspath(base))
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # ripgrep reads --glob patterns from its working folder.
                cwd=os.fspath(base if base.is_dir() else base.parent),
                **command_text(),
                bufsize=1,
            )
        except OSError as e:
            raise SearchError("Failed to execute ripgrep") from e

        if proc.stdout is None or proc.stderr is None:
            raise SearchError("Failed to capture ripgrep output")

        stdout_queue: queue.Queue[str | object] = queue.Queue()
        stdout_done = object()
        stderr_lines: list[str] = []
        stdout_thread = threading.Thread(
            target=_queue_text_stream_lines,
            args=(proc.stdout, stdout_queue, stdout_done),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_collect_text_stream,
            args=(proc.stderr, stderr_lines),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        watch = ProgressWatch(limit, lambda: process_tree_work(proc.pid, descendants=False))
        stdout_finished = False
        terminated_early = False

        while not stdout_finished:
            if _out_of_time(watch):
                if matches:
                    # What was found in time is worth more than an error.
                    truncated = timed_out = terminated_early = True
                    break
                _stop_process(proc)
                stdout_thread.join(timeout=0.5)
                stderr_thread.join(timeout=0.5)
                raise SearchError(_timeout_message(backend="ripgrep"))
            try:
                line = stdout_queue.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None and not stdout_thread.is_alive():
                    stdout_finished = True
                continue
            if line is stdout_done:
                stdout_finished = True
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != "match":
                continue
            data = obj.get("data") or {}
            # As the file tools show them: UTF-8, with a mark for what can't be decoded.
            path = os.fsdecode(_rg_bytes(data.get("path")))
            line_number = data.get("line_number")
            line_bytes = _rg_bytes(data.get("lines"))
            if not path or not line_number:
                continue
            source = _rg_output_path_to_context_path(raw_path=path, root=root_abs)
            if _left_out(source):
                continue
            rel = _shown_path(_rg_rel_path(raw_path=path, root=root_abs))
            append_status = _append_match(
                path=rel,
                line_number=int(line_number),
                line_text=line_bytes.decode("utf-8", errors="replace"),
                match_start=_rg_match_start(data, line_bytes),
                source=source,
            )
            if append_status == "max_results":
                terminated_early = True
                break
            if append_status == "output_cap":
                terminated_early = True
                break

        returncode = _stop_process(proc) if terminated_early else int(proc.wait())
        stdout_thread.join(timeout=0.5)
        stderr_thread.join(timeout=0.5)
        stderr_text = "".join(stderr_lines).strip()
        if (
            not terminated_early
            and returncode not in (0, 1)  # 1 means no matches
            and not (returncode == 2 and _only_errors_outside(stderr_text, base=base))
        ):
            raise SearchError(stderr_text or f"rg failed with exit code {returncode}")

        not_utf8 = [] if pattern.isascii() else _in_another_encoding(scope, base=base)

        return {
            "pattern": pattern,
            "matches": matches,
            "backend": "rg",
            "truncated": truncated,
            "per_file_truncated": per_file_truncated,
            "match_text_truncated": match_text_truncated,
            "context_text_truncated": context_text_truncated,
            "returned_matches": len(matches),
            **({"timed_out": True} if timed_out else {}),
            "literal": bool(literal),
            "case_sensitive": bool(case_sensitive),
            "include_hidden": bool(include_hidden),
            "before_context": safe_before_context,
            "after_context": safe_after_context,
            **_other_encodings_note(
                None
                if not_utf8 is None
                else [
                    _shown_path(_rel_path(root_abs, path))
                    for path in not_utf8
                    if not _left_out(path)
                ]
            ),
        }

    matcher = _compile_python_matchers(
        pattern=pattern,
        literal=bool(literal),
        case_sensitive=bool(case_sensitive),
    )

    files_searched = 0
    cpu_before = time.thread_time()
    watch = ProgressWatch(
        limit,
        lambda: WorkDone(cpu_s=time.thread_time() - cpu_before, transferred=files_searched),
    )

    def _end_out_of_time() -> None:
        nonlocal truncated, timed_out
        if not matches:
            raise SearchError(_timeout_message(backend="python fallback"))
        truncated = timed_out = True

    def _python_timed_out() -> bool:
        if not _out_of_time(watch):
            return False
        _end_out_of_time()
        return True

    not_utf8_shown: dict[str, None] = {}

    def _search_file(p: Path) -> bool:
        """Add a file's matches. False ends the search."""
        with _open_text(p) as handle:
            for i, line in enumerate(handle, start=1):
                if _python_timed_out():
                    return False
                line = line.rstrip("\n" if _names_a_carriage_return(pattern) else "\r\n")
                if "\ufffd" in line and not pattern.isascii():
                    not_utf8_shown[_shown_path(_rel_path(root_abs, p))] = None
                # A single line shows no progress while it is searched, so it gets the quiet time.
                left = min(limit.quiet_s, started + limit.longest_s - time.monotonic())
                try:
                    match_start = matcher(line, max(0.001, left))
                except TimeoutError:
                    _end_out_of_time()
                    return False
                if match_start is None:
                    continue
                append_status = _append_match(
                    path=_shown_path(_rel_path(root_abs, p)),
                    line_number=i,
                    line_text=line,
                    match_start=match_start,
                    source=p,
                )
                if append_status in ("max_results", "output_cap"):
                    return False
                if append_status == "per_file_limit":
                    return True
        return True

    for p in _iter_candidate_files(
        root=root_abs,
        base=base,
        globs=cleaned_globs,
        include_hidden=bool(include_hidden),
    ):
        if _python_timed_out():
            break
        files_searched += 1
        try:
            if without_links and has_second_name(p):
                continue
            if without_keys and in_key_folder(_rel_path(root_abs, p)):
                continue
            if p != base and _looks_binary(p):
                continue
            if not _search_file(p):
                break
        except OSError:
            continue

    return {
        "pattern": pattern,
        "matches": matches,
        "backend": "python",
        "truncated": truncated,
        "per_file_truncated": per_file_truncated,
        "match_text_truncated": match_text_truncated,
        "context_text_truncated": context_text_truncated,
        "returned_matches": len(matches),
        **({"timed_out": True} if timed_out else {}),
        "literal": bool(literal),
        "case_sensitive": bool(case_sensitive),
        "include_hidden": bool(include_hidden),
        "before_context": safe_before_context,
        "after_context": safe_after_context,
        **_other_encodings_note(list(not_utf8_shown)),
    }
