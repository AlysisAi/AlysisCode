from __future__ import annotations

import hashlib
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

from ..command_text import command_text
from ..diff_paths import iter_patch_paths, parse_diff_git_line
from ..file_worker_confinement import empty_repository, worker_is_confined
from ..git_safe import (
    GitSettingsError,
    build_git_cmd,
    build_git_process_env,
    with_git_config,
)
from ..sensitive_paths import secret_files_note, sensitive_path_category
from .errors import GitDirectoryAccessError, GitError, GitTimeoutError
from .fs import (
    FilePrecondition,
    FsError,
    StaleFileError,
    assert_file_precondition,
    capture_file_precondition,
    patch_work_prefix,
)


class GitStaleFileError(GitError, StaleFileError):
    """A patch precondition conflict recognizable by both tool error contracts."""

    def __init__(self, path: str) -> None:
        StaleFileError.__init__(self, path)


_GIT_HISTORY_DEFAULT_LOG_LIMIT = 10
_GIT_COMMAND_TIMEOUT_S = 30
_GIT_HISTORY_MAX_LOG_LIMIT = 50
_GIT_HISTORY_LOG_BODY_MAX_CHARS = 240
_GIT_HISTORY_SHOW_BODY_MAX_CHARS = 1200
_GIT_HISTORY_SHOW_PATCH_MAX_CHARS = 6000
_GIT_HISTORY_BLAME_MAX_LINES = 200
_GIT_HISTORY_BLAME_LINE_MAX_CHARS = 240
_VALID_UNIFIED_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: .*)?$")
_BLAME_ENTRY_RE = re.compile(r"([0-9a-f]{40,64}) \d+ (\d+)(?: \d+)?$")
_PATCH_LOCKS_GUARD = threading.Lock()
_PATCH_LOCKS: dict[str, threading.RLock] = {}


def _raise_if_directory_denied(stderr: str) -> None:
    error = stderr.strip().lower()
    if error.endswith(": permission denied") and (
        error.startswith("fatal: cannot change to ")
        or error.startswith("fatal: unable to read current working directory:")
    ):
        # Preserve this before filter/config inspection replaces it with a
        # generic error. In particular, native Windows MXC can deny valid
        # directory opens in a read-only workspace. Do not retry with broader
        # grants here: shell_run has its own permission/approval boundary.
        raise GitDirectoryAccessError(
            "git_directory_access_denied: Git could not enter or resolve the project "
            "directory under the current permissions. For a workspace already approved "
            "for writes, retry the Git command through shell_run using the configured "
            "approval policy. Read-only sessions need a compatible sandbox backend. "
            f"Original Git error: {stderr.strip()}"
        )


def _run_git(
    root: Path,
    args: list[str],
    *,
    input_s: str | None = None,
    env: dict[str, str] | None = None,
    errors: str = "replace",
) -> subprocess.CompletedProcess[str]:
    # Index writes (read-tree, add, apply --index) run hooks such as
    # post-index-change; the shared command turns the project's hooks off.
    # Names are shown in their own letters, by default Git writes "\316\261" for an alpha.
    try:
        completed = subprocess.run(
            build_git_cmd(root, ["--no-pager", *args], env=env),
            cwd=os.fspath(root),
            input=input_s.encode("utf-8") if input_s is not None else None,
            **({} if input_s is not None else {"stdin": subprocess.DEVNULL}),
            check=False,
            capture_output=True,
            **({} if input_s is not None else command_text()),
            # Names as they are written: Git shows "σχέδιο.md" as "\317\203..." by itself.
            env=with_git_config(build_git_process_env(env), [("core.quotepath", "false")]),
            timeout=_GIT_COMMAND_TIMEOUT_S,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        stderr = (
            completed.stderr.decode("utf-8", errors="replace")
            if isinstance(completed.stderr, bytes)
            else completed.stderr
        )
        if completed.returncode != 0:
            _raise_if_directory_denied(stderr)
        if input_s is not None:
            # Windows TextIOWrapper translates LF on stdin. Patch and NUL-delimited
            # Git protocols must retain the exact bytes chosen by this caller.
            return subprocess.CompletedProcess(
                completed.args,
                completed.returncode,
                completed.stdout.decode("utf-8", errors=errors),
                completed.stderr.decode("utf-8", errors="replace"),
            )
        return completed
    except subprocess.TimeoutExpired as e:
        detail = e.stderr or e.stdout or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        raise GitTimeoutError(
            f"git command timed out after {_GIT_COMMAND_TIMEOUT_S}s"
            + (f": {detail.strip()[-2000:]}" if detail else "")
        ) from e
    except GitSettingsError as e:
        _raise_if_directory_denied(e.stderr)
        raise GitError(str(e)) from e
    except OSError as e:
        raise GitError("git not available") from e


_NO_REPOSITORY = "not a git repository"
# Git 2.56 and later say this instead where a ``.git`` file names repository data that isn't there.
_UNREACHABLE_GITFILE = "gitfile does not point to a valid repository"


def _normalize_git_error(stderr: str, *, fallback: str) -> str:
    message = stderr.strip()
    lowered = message.lower()
    if _NO_REPOSITORY in lowered:
        return _NO_REPOSITORY
    if "unknown revision or path not in the working tree" in lowered:
        return "invalid revision or path"
    if "bad revision" in lowered or "bad object" in lowered:
        return "invalid revision"
    if "no such path" in lowered or "no such file" in lowered:
        return "invalid path"
    return message or fallback


def _run_git_checked(
    *,
    root: Path,
    args: list[str],
    input_s: str | None = None,
    env: dict[str, str] | None = None,
    errors: str = "replace",
    fallback: str,
) -> subprocess.CompletedProcess[str]:
    cp = _run_git(root, args, input_s=input_s, env=env, errors=errors)
    if cp.returncode != 0:
        raise GitError(_normalize_git_error(cp.stderr, fallback=fallback))
    return cp


def _normalize_patch_text(patch: str) -> str:
    normalized = patch.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    return normalized


def _validate_patch_shape(patch_text: str) -> None:
    if not patch_text.strip():
        raise GitError("malformed patch: patch is empty")

    patch_paths = iter_patch_paths(patch_text)
    if not patch_paths:
        raise GitError("malformed patch: no file paths found in patch headers")

    lines = patch_text.splitlines()
    has_old_header = any(line.startswith("--- ") for line in lines)
    has_new_header = any(line.startswith("+++ ") for line in lines)
    if has_old_header != has_new_header:
        raise GitError("malformed patch: missing paired ---/+++ file headers")

    invalid_hunk_header = next(
        (
            line
            for line in lines
            if line.startswith("@@") and not _VALID_UNIFIED_HUNK_RE.match(line)
        ),
        None,
    )
    if invalid_hunk_header is None:
        return
    if invalid_hunk_header.startswith("@@ ..."):
        raise GitError("malformed patch: placeholder hunk header '@@ ...' is not allowed")
    raise GitError(f"malformed patch: invalid hunk header: {invalid_hunk_header}")


def _patch_lock(root: Path) -> threading.RLock:
    key = os.path.normcase(os.fspath(root.resolve()))
    with _PATCH_LOCKS_GUARD:
        lock = _PATCH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATCH_LOCKS[key] = lock
        return lock


def _leads_through_a_link(root: Path, name: str) -> bool:
    place = root.resolve()
    for part in Path(name).parts:
        place = place / part
        if place.is_symlink() or place.is_junction():
            return True
    return False


def _capture_patch_preconditions(root: Path, patch_text: str) -> tuple[FilePrecondition, ...]:
    preconditions: list[FilePrecondition] = []
    for raw_path in iter_patch_paths(patch_text):
        normalized_path = _resolve_git_path(root, raw_path)
        if _leads_through_a_link(root, raw_path):
            # The approval, the write rules and Git would each mean another file by this name.
            raise GitError(f"A patch can't change a file through a link: {raw_path}")
        try:
            preconditions.append(capture_file_precondition(root=root, path=normalized_path))
        except StaleFileError as exc:
            raise GitStaleFileError(exc.path) from exc
        except FsError as exc:
            raise GitError(f"Cannot safely prepare patch path {normalized_path}: {exc}") from exc
    return tuple(preconditions)


def _assert_patch_preconditions(
    root: Path,
    preconditions: tuple[FilePrecondition, ...],
) -> None:
    for precondition in preconditions:
        try:
            assert_file_precondition(root=root, precondition=precondition)
        except StaleFileError as exc:
            raise GitStaleFileError(exc.path) from exc


def _assert_patch_names_every_path(root: Path, patch_text: str, env: dict[str, str]) -> None:
    """Refuse a patch that changes a file its headers did not name to the checks before it.

    Git reads more header forms than iter_patch_paths does, and the approval, the write rules and
    the preconditions go by the latter's list. Only Git can say what Git will change, asked in the
    same ``env`` as it then changes it.
    """
    listed = _run_git_checked(
        root=root,
        args=["apply", "--numstat", "-z"],
        input_s=patch_text,
        env=env,
        fallback="git apply preflight failed",
    ).stdout
    # As written: a listed link does not stand for the file it leads to.
    named = {posixpath.normpath(path) for path in iter_patch_paths(patch_text)}
    for record in listed.split("\0"):
        path = record.split("\t", 2)[-1]
        if path and posixpath.normpath(path) not in named:
            raise GitError(
                f"malformed patch: its headers do not name every file it changes: {path}"
            )


def _resolve_git_path(root: Path, user_path: str) -> str:
    root_abs = root.resolve()
    target = (root_abs / user_path).resolve()
    try:
        rel = target.relative_to(root_abs)
    except ValueError as e:
        raise GitError(
            f"Path escapes root: {user_path}", denial_code="path_escapes_workspace"
        ) from e
    return os.fspath(rel).replace("\\", "/")


def _clip_text(text: str, *, max_chars: int) -> tuple[str, bool]:
    normalized = text.strip()
    if len(normalized) <= max_chars:
        return normalized, False
    return normalized[:max_chars].rstrip() + "...(truncated)", True


def _parse_log_records(stdout: str) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    for raw_record in stdout.split("\x1e"):
        record = raw_record.strip("\x1e\r\n")
        if not record:
            continue
        fields = record.split("\x1f", 6)
        if len(fields) != 7:
            continue
        commit, short_commit, author_name, author_email, authored_at, subject, body = fields
        body_excerpt, body_truncated = _clip_text(body, max_chars=_GIT_HISTORY_LOG_BODY_MAX_CHARS)
        commits.append(
            {
                "commit": commit,
                "short_commit": short_commit,
                "author_name": author_name,
                "author_email": author_email,
                "authored_at": authored_at,
                "subject": subject,
                "body_excerpt": body_excerpt,
                "body_truncated": body_truncated,
            }
        )
    return commits


def _git_review_args(
    root: Path, args: list[str], *, staged: bool = False, path: str | None = None
) -> list[str]:
    # Native review cannot execute arbitrary repository programs. Turning off a
    # clean filter also changes Git's comparison semantics, so refuse affected
    # worktree reads instead of inventing modifications. Index-only diffs are safe.
    filters = _run_git(
        root,
        [
            "config",
            "--null",
            "--name-only",
            "--get-regexp",
            r"^filter\..*\.(clean|process|required)$",
        ],
    )
    if filters.returncode not in {0, 1}:
        raise GitError("Could not inspect Git filters before reading repository changes.")
    prefix = ["--no-optional-locks", "-c", "core.fsmonitor=false"]
    names = sorted(set(filters.stdout.split("\0")) - {""})
    tracked_paths = ""
    if not staged:
        tracked = _run_git_checked(
            root=root,
            args=[
                *prefix,
                "--literal-pathspecs",
                "ls-files",
                "--stage",
                "-z",
                *(["--", path] if path is not None else []),
            ],
            fallback="Could not inspect tracked paths before Git review.",
        )
        entries = [entry for entry in tracked.stdout.split("\0") if entry]
        if any(entry.startswith("160000 ") for entry in entries):
            raise GitError(
                "git_submodule_review_required: This review includes submodules, which can "
                "run their own Git helpers. Use shell_run with git status or git diff through "
                "the configured command runner. Staged git_diff and other scoped paths remain available."
            )
        tracked_paths = "".join(entry.split("\t", 1)[1] + "\0" for entry in entries)
    if names and not staged:
        attributes = _run_git_checked(
            root=root,
            args=[*prefix, "check-attr", "-z", "--stdin", "filter"],
            input_s=tracked_paths,
            fallback="Could not inspect Git attributes before reading repository changes.",
        ).stdout.split("\0")
        configured = {name[7:].rsplit(".", 1)[0] for name in names}
        if any(value in configured for value in attributes[2::3]):
            raise GitError(
                "git_content_filter_required: This repository uses content filters. "
                "Native review cannot compare these files accurately without running those "
                "programs. Use shell_run with git status or git diff through the configured "
                "command runner. Staged git_diff remains available."
            )
    for name in names:
        value = "false" if name.endswith(".required") else ""
        prefix.extend(["-c", f"{name}={value}"])
    return [*prefix, *args]


SECRET_CHANGES_NOTE = "Ask for the changes of one with its path if the task needs them."
# A letter for the change, or in a merge one for each parent.
_NAME_STATUS = re.compile(r"\s*([A-Z]+)\d*")
NOT_LEFT_OUT = (
    "Changed files that may hold passwords or keys could not be left out. "
    "Give the path of one ordinary file or folder."
)
# Windows takes no longer command line than about twice this.
_LONGEST_EXCLUSION_CHARS = 16_000


def _shown_commits(root: Path, revision: str) -> list[str]:
    """The commits that ``git show`` shows for ``revision``, by their own names.

    Of a tag Git shows the tag's text first, and of a file or folder what is in it. Nothing tells
    either from the changes of a commit.
    """

    def named(revisions: list[str]) -> list[str]:
        return _run_git_checked(
            root=root,
            args=["rev-parse", "--revs-only", *revisions, "--"],
            fallback="invalid revision",
        ).stdout.split()

    # A range is more than one name, so each is followed to its commit on its own.
    commits = named([f"{name}^{{commit}}" for name in named([revision])])
    if not commits:
        raise GitError("invalid revision")
    return commits


def names_of_changes(listed: str) -> Iterator[list[str]]:
    """The names of each changed file in what ``--name-status -z`` lists."""
    fields = iter(listed.split("\0"))
    for status in fields:
        if not status.strip():
            continue
        change = _NAME_STATUS.fullmatch(status)
        if change is None:
            raise GitError(NOT_LEFT_OUT)
        # A renamed or copied file has two names, a file in a merge one for each parent and
        # one for the result.
        parents = len(change[1])
        count = parents + 1 if parents > 1 or change[1] in "RC" else 1
        yield [next(fields, "") for _ in range(count)]


def secret_names(listed: str, renamed: Collection[str] = ()) -> set[str]:
    """The files in such a list whose changes may hold secrets.

    Without the one name that may hold them, Git would show the text under the other as new or
    deleted, so all names of such a change count.
    """
    return {
        name
        for names in names_of_changes(listed)
        if any(name in renamed or sensitive_path_category(name) for name in names if name)
        for name in names
    }


def paths_without(paths: list[str], secret_files: Collection[str]) -> list[str]:
    """The same paths for Git, and what to leave out of them."""
    paths = [*paths, *(f":(top,exclude,literal){name}" for name in sorted(secret_files))]
    if sum(map(len, paths)) > _LONGEST_EXCLUSION_CHARS:
        raise GitError(
            f"{len(secret_files)} of the changed files may hold passwords or keys, too many to "
            "leave out. Give the path of one ordinary file or folder."
        )
    return paths


def _changes_without_secrets(
    root: Path, args: list[str], *, path: str | None, options: list[str], fallback: str
) -> tuple[str, list[str]]:
    """The patch ``args`` gives without the files that may hold secrets, and their names.

    ``options`` are Git's own settings before the command, ``args`` the command without a path.
    """
    scope = [f":(literal){path}" if path is not None else ":(top)"]
    # Names are counted from the top here, also for a person who has them counted from a subfolder.
    options = [*options, "-c", "diff.relative=false"]
    listing = ["--name-status", "-z", "-M"]
    if args[0] == "show":
        # Git shows a merge this way by itself, and lists a file in it by its last name alone
        # unless it is asked for all. ``--cc`` takes that request back, so it comes first.
        listing += ["--cc", "--combined-all-paths"]

    renamed: set[str] = set()

    def secrets_among(paths: list[str], args: list[str] = args) -> list[str]:
        # Bytes on both ways: a name needs not be UTF-8.
        listed = _run_git_checked(
            root=root,
            args=[*options, args[0], *listing, *args[1:], "--", *paths],
            input_s="",
            errors="surrogateescape",
            fallback=fallback,
        ).stdout
        return sorted(secret_names(listed, renamed))

    if args[0] == "diff" and "--cached" not in args:
        # What got another name since the last commit may hold the secret text, whatever was
        # changed in it since.
        renamed.update(secrets_among([":(top)"], [*args, "--cached"]))
    elif path is not None:
        # Git knows a renamed file only where it looks at both names.
        renamed.update(secrets_among([":(top)"]))

    secret_files = secrets_among(scope)
    paths = paths_without(scope, secret_files)
    patch = _run_git_checked(
        root=root, args=[*options, *args, "--", *paths], fallback=fallback
    ).stdout
    # Git can read a name in its command another way than it stores it, and files can change
    # between two looks.
    if secret_files and secrets_among(paths):
        raise GitError(NOT_LEFT_OUT)
    return patch, [
        name.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
        for name in secret_files
    ]


def git_status(*, root: Path) -> dict[str, Any]:
    cp = _run_git_checked(
        root=root,
        args=_git_review_args(root, ["status", "--porcelain=v1", "-b"]),
        fallback="git status failed",
    )
    return {"status": cp.stdout}


def git_diff(
    *,
    root: Path,
    path: str | None = None,
    staged: bool = False,
    offset: int = 0,
    diff_id: str | None = None,
    without_secrets: bool = False,
) -> dict[str, Any]:
    if type(staged) is not bool:
        raise GitError("staged must be a boolean")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise GitError("offset must be a non-negative integer")
    if offset and not diff_id:
        raise GitError("Pass the previous page's diff_id when continuing a diff.")
    # Reviews must never invoke repository-configured diff programs or text filters.
    args = [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
    ]
    if staged:
        args.append("--cached")
    selected = _resolve_git_path(root, path) if path is not None else None
    options = _git_review_args(root, [], staged=staged, path=selected)
    secret_files: list[str] = []
    if without_secrets:
        diff, secret_files = _changes_without_secrets(
            root, args, path=selected, options=options, fallback="git diff failed"
        )
    else:
        only = ["--", selected] if selected is not None else []
        diff = _run_git_checked(
            root=root,
            args=[*options, "--literal-pathspecs", *args, *only],
            fallback="git diff failed",
        ).stdout
    current_id = hashlib.sha256(diff.encode("utf-8")).hexdigest()
    if diff_id is not None and diff_id != current_id:
        raise GitError("The diff changed between pages. Restart with offset=0 and no diff_id.")
    end = min(offset + 20000, len(diff))
    truncated = end < len(diff)
    return {
        "view": "staged" if staged else "unstaged",
        "diff_id": current_id,
        "offset": offset,
        "next_offset": end if truncated else None,
        "total_chars": len(diff),
        "truncated": truncated,
        **secret_files_note(secret_files, instead=SECRET_CHANGES_NOTE),
        "diff": diff[offset:end],
    }


def git_history(
    *,
    root: Path,
    mode: str,
    path: str | None = None,
    limit: int = _GIT_HISTORY_DEFAULT_LOG_LIMIT,
    ref: str | None = None,
    grep: str | None = None,
    author: str | None = None,
    commit: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    without_secrets: bool = False,
) -> dict[str, Any]:
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {"log", "show", "blame"}:
        raise GitError(f"Unsupported git_history mode: {mode!r}")

    normalized_path = None
    if path is not None and str(path).strip():
        normalized_path = _resolve_git_path(root, str(path))

    if normalized_mode == "log":
        safe_limit = max(1, min(int(limit), _GIT_HISTORY_MAX_LOG_LIMIT))
        ref_value = str(ref or "HEAD").strip() or "HEAD"
        if ref_value.startswith("-") or "\x00" in ref_value:
            raise GitError("invalid revision")
        args = [
            "--literal-pathspecs",
            "-c",
            "i18n.logOutputEncoding=utf-8",
            "log",
            f"-n{safe_limit + 1}",
            "--date=iso-strict",
            "--format=format:%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%b%x1e",
        ]
        if grep:
            args.extend(["--grep", str(grep)])
        if author:
            args.extend(["--author", str(author)])
        args.extend(["--end-of-options", ref_value, "--"])
        if normalized_path is not None:
            args.append(normalized_path)
        cp = _run_git(root, args)
        if cp.returncode != 0:
            # An unborn branch has no history yet. Missing refs in an existing
            # repository and repositories we cannot read must still fail.
            branch = _run_git(root, ["symbolic-ref", "-q", "HEAD"]) if ref_value == "HEAD" else None
            unborn = (
                branch is not None
                and branch.returncode == 0
                and _run_git(
                    root, ["show-ref", "--verify", "--quiet", branch.stdout.strip()]
                ).returncode
                == 1
            )
            if not unborn:
                raise GitError(_normalize_git_error(cp.stderr, fallback="git log failed"))
        commits = _parse_log_records(cp.stdout) if cp.returncode == 0 else []
        truncated = len(commits) > safe_limit
        return {
            "mode": "log",
            "path": normalized_path,
            "limit": safe_limit,
            "ref": ref_value,
            "grep": str(grep) if grep else None,
            "author": str(author) if author else None,
            "commits": commits[:safe_limit],
            "truncated": truncated,
        }

    if normalized_mode == "show":
        explicit_commit = str(commit or "").strip()
        explicit_ref = str(ref or "").strip()
        if explicit_commit and explicit_ref and explicit_commit != explicit_ref:
            raise GitError("show mode commit and ref must name the same revision")
        commit_value = explicit_commit or explicit_ref
        if not commit_value:
            raise GitError("show mode requires commit or ref")
        if commit_value.startswith("-") or "\x00" in commit_value:
            raise GitError("invalid revision")
        shown_commits = _shown_commits(root, commit_value)
        meta_cp = _run_git_checked(
            root=root,
            args=[
                "-c",
                "i18n.logOutputEncoding=utf-8",
                "show",
                "--quiet",
                "--no-patch",
                "--date=iso-strict",
                "--format=format:%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%b",
                "--end-of-options",
                commit_value,
                "--",
            ],
            fallback="git show failed",
        )
        fields = meta_cp.stdout.split("\x1f", 6)
        if len(fields) != 7:
            raise GitError("git show returned an unexpected format")
        body_excerpt, body_truncated = _clip_text(
            fields[6], max_chars=_GIT_HISTORY_SHOW_BODY_MAX_CHARS
        )

        patch_args = [
            "show",
            "--format=",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--end-of-options",
            *shown_commits,
        ]
        secret_files: list[str] = []
        if without_secrets:
            patch, secret_files = _changes_without_secrets(
                root, patch_args, path=normalized_path, options=[], fallback="git show failed"
            )
        else:
            only = [normalized_path] if normalized_path is not None else []
            patch = _run_git_checked(
                root=root,
                args=["--literal-pathspecs", *patch_args, "--", *only],
                fallback="git show failed",
            ).stdout
        patch_excerpt, patch_truncated = _clip_text(
            patch, max_chars=_GIT_HISTORY_SHOW_PATCH_MAX_CHARS
        )

        return {
            "mode": "show",
            "path": normalized_path,
            "commit": {
                "commit": fields[0],
                "short_commit": fields[1],
                "author_name": fields[2],
                "author_email": fields[3],
                "authored_at": fields[4],
                "subject": fields[5],
                "body_excerpt": body_excerpt,
                "body_truncated": body_truncated,
            },
            **secret_files_note(secret_files, instead=SECRET_CHANGES_NOTE),
            "patch_excerpt": patch_excerpt,
            "patch_truncated": patch_truncated,
        }

    if normalized_path is None:
        raise GitError("blame mode requires path")
    if start_line is None or end_line is None:
        raise GitError("blame mode requires start_line and end_line")
    if start_line < 1:
        raise GitError(f"Invalid start_line: {start_line} (must be >= 1)")
    if end_line < start_line:
        raise GitError(
            f"Invalid line range: end_line ({end_line}) must be >= start_line ({start_line})"
        )
    requested_lines = end_line - start_line + 1
    if requested_lines > _GIT_HISTORY_BLAME_MAX_LINES:
        raise GitError(
            "Requested blame range too large: "
            f"{requested_lines} lines (max {_GIT_HISTORY_BLAME_MAX_LINES})"
        )

    cp = _run_git_checked(
        root=root,
        args=[
            "blame",
            "--line-porcelain",
            f"-L{start_line},{end_line}",
            "--",
            normalized_path,
        ],
        fallback="git blame failed",
    )

    lines: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    # Only a line feed ends a line here: other separators are file text.
    for raw_line in cp.stdout.split("\n"):
        if raw_line.startswith("\t"):
            if current is None:
                continue
            line_text, line_truncated = _clip_text(
                raw_line[1:], max_chars=_GIT_HISTORY_BLAME_LINE_MAX_CHARS
            )
            lines.append(
                {
                    "line_number": int(current["line_number"]),
                    "commit": str(current["commit"]),
                    "short_commit": str(current["commit"])[:12],
                    "author_name": str(current.get("author") or ""),
                    "author_email": str(current.get("author-mail") or "").strip("<>"),
                    "summary": str(current.get("summary") or ""),
                    "content": line_text,
                    "content_truncated": line_truncated,
                }
            )
            current = None
            continue

        # The other lines hold names, titles and paths, which can be any words.
        if entry := _BLAME_ENTRY_RE.match(raw_line):
            current = {"commit": entry[1], "line_number": int(entry[2])}
            continue

        if current is None:
            continue
        key, _, value = raw_line.partition(" ")
        current[key] = value

    actual_end_line = end_line if not lines else int(lines[-1]["line_number"])
    return {
        "mode": "blame",
        "path": normalized_path,
        "start_line": start_line,
        "end_line": actual_end_line,
        "lines": lines,
        "truncated": False,
    }


def _patch_with_file_endings(root: Path, patch: str, env: dict[str, str]) -> str:
    """``patch`` with the line endings of each file as Git holds it in the patch's own index.

    That is what Git compares the patch with. It isn't always what stands in the folder: where
    the Git attributes ask for Windows line endings, Git holds the file without them, and gives
    it them back when it writes.
    """
    listed = _run_git_checked(
        root=root,
        args=["-c", "core.autocrlf=false", "ls-files", "--eol", "-z"],
        env=env,
        fallback="git apply preflight failed",
    ).stdout
    entries = [entry.partition("\t") for entry in listed.split("\0")]
    crlf = {path for kinds, _tab, path in entries if kinds.split()[:1] == ["i/crlf"]}
    current = None
    old = new = 0  # lines the hunk still has, so that the next file's header isn't read as one
    output: list[str] = []
    # Only a line feed ends a patch line, as git reads it: other separators are file text.
    for line in re.findall(r"[^\n]*\n|[^\n]+", patch):
        if line.startswith("\\") and output:
            # "No newline at end of file": the line above it has no ending to convert.
            if current in crlf:
                output[-1] = output[-1].removesuffix("\r\n") + "\n"
        elif old > 0 or new > 0:
            old -= not line.startswith("+")
            new -= not line.startswith("-")
            if current in crlf and line.startswith((" ", "+", "-", "\n")):
                # Git reads an empty line as one that stays; its space was left out.
                line = (line.removesuffix("\n") or " ") + "\r\n"
        elif line.startswith("diff --git "):
            current, _ = parse_diff_git_line(line)
        elif line.startswith("--- "):
            paths = iter_patch_paths(line)
            current = paths[0] if paths else None
        elif hunk := _VALID_UNIFIED_HUNK_RE.match(line.removesuffix("\n")):
            old, new = (int(count) for count in hunk.groups("1"))
        output.append(line)
    return "".join(output)


def _contents_after_patch(
    root: Path, patch: str, env: dict[str, str], work: Path
) -> dict[str, bytes | None] | None:
    """Each file as Git will write it, or ``None`` when Git can't say that beforehand.

    A path that is missing in the answer has no file afterwards.
    """
    index = work / "index-after"
    shutil.copyfile(work / "index", index)
    env = {**env, "GIT_INDEX_FILE": os.fspath(index)}
    plain = ["-c", "core.autocrlf=false"]
    fallback = "git apply preflight failed"
    try:
        _run_git_checked(
            root=root,
            args=[*plain, "apply", "--cached", "--whitespace=nowarn"],
            input_s=patch,
            env=env,
            fallback=fallback,
        )
        listed = _run_git_checked(
            root=root, args=["ls-files", "-s", "-z"], input_s="", env=env, fallback=fallback
        ).stdout
        objects = [entry.partition("\t") for entry in filter(None, listed.split("\0"))]
        if any("\n" in path for _entry, _tab, path in objects):
            return None
        # With the line endings and filters that the folder's Git attributes ask for. Those
        # change the size, so a mark that no file can hold tells one file from the next.
        mark = f"alysis-{secrets.token_hex(16)}"
        shown = _run_git_checked(
            root=root,
            args=[*plain, "cat-file", f"--batch={mark}", "--filters"],
            input_s="".join(f"{entry.split()[1]} {path}\n" for entry, _tab, path in objects),
            env=env,
            errors="surrogateescape",
            fallback=fallback,
        ).stdout.encode("utf-8", errors="surrogateescape")
        parts = shown.split(f"{mark}\n".encode())[1:]
        if len(parts) != len(objects):
            return None
        contents: dict[str, bytes | None] = {
            path: part.removesuffix(b"\n")
            for (_entry, _tab, path), part in zip(objects, parts, strict=True)
        }
    except GitError:
        return None  # then nothing that differs from the original is taken for Git's own
    return contents


def _repository_directory(root: Path) -> str | None:
    """Where the repository that holds ``root`` keeps its data, or None where Git finds none.

    A sandbox can hold the name ``.git`` with an empty folder, and it doesn't show the data that a
    linked worktree keeps outside the project.
    """
    found = _run_git(root, ["rev-parse", "--absolute-git-dir"])
    if found.returncode == 0:
        return found.stdout.removesuffix("\n")
    error = _normalize_git_error(found.stderr, fallback="git apply preflight failed")
    if error == _NO_REPOSITORY or _UNREACHABLE_GITFILE in error.lower():
        return None
    raise GitError(error)


def git_apply_patch(
    *, root: Path, patch: str, isolated_object_store: bool = False
) -> dict[str, Any]:
    normalized_patch = _normalize_patch_text(patch)
    _validate_patch_shape(normalized_patch)
    from ..interrupted_writes import (
        TouchedFile,
        keep_originals,
        patch_is_done,
        remove_tree,
        restore_patched_files,
    )

    with _patch_lock(root):
        preconditions = _capture_patch_preconditions(root, normalized_patch)
        # A native container can replace TEMP with its private profile location,
        # which our filesystem policy does not grant. Keep contained scratch
        # objects inside the already writable workspace and clean them on exit.
        temporary = tempfile.mkdtemp(
            prefix=patch_work_prefix(), dir=root if isolated_object_store else None
        )
        waiting: list[str] = []  # originals that could not be put back; then their copies stay
        try:
            patch_env = dict(os.environ)
            # Inside a repository's folder, Git counts a patch's names from the repository's top and
            # passes over any outside the folder without a word. This patch's names count from
            # ``root``, so for this patch ``root`` is the top.
            # A patch needs a repository only for its bookkeeping, so an empty one does as well.
            repository = None if worker_is_confined() else _repository_directory(root)
            if repository is None:
                repository = os.fspath(empty_repository(Path(temporary) / "repository"))
            patch_env["GIT_DIR"] = repository
            patch_env["GIT_WORK_TREE"] = os.fspath(root.resolve())
            _assert_patch_names_every_path(root, normalized_patch, patch_env)
            patch_env["GIT_INDEX_FILE"] = os.fspath(Path(temporary) / "index")
            if isolated_object_store:
                # Native containment keeps the real .git read-only. All blobs
                # used for patch preconditions belong to this temporary index.
                objects = Path(temporary) / "objects"
                objects.mkdir()
                patch_env["GIT_OBJECT_DIRECTORY"] = os.fspath(objects)
            no_filters = ["-c", "core.autocrlf=false"]
            _run_git_checked(
                root=root,
                args=[*no_filters, "read-tree", "--empty"],
                env=patch_env,
                fallback="git apply preflight failed",
            )
            existing_paths = [item.path for item in preconditions if item.exists]
            if existing_paths:
                # Only the listed files: a file's own name can read as a pattern (``*``, ``:!name``).
                # Whatever the index lacks, such as an unlisted source of a rename, Git then refuses.
                _run_git_checked(
                    root=root,
                    args=[
                        "--literal-pathspecs",
                        *no_filters,
                        "add",
                        "-f",
                        "--",
                        *existing_paths,
                    ],
                    env=patch_env,
                    fallback="git apply preflight failed",
                )
            normalized_patch = _patch_with_file_endings(root, normalized_patch, patch_env)
            _assert_patch_preconditions(root, preconditions)
            try:
                _run_git_checked(
                    root=root,
                    args=[
                        *no_filters,
                        "apply",
                        "--check",
                        "--index",
                        "--whitespace=nowarn",
                    ],
                    input_s=normalized_patch,
                    env=patch_env,
                    fallback="git apply preflight failed",
                )
            except GitError as e:
                raise GitError(f"git apply preflight failed: {e}") from e
            _assert_patch_preconditions(root, preconditions)
            after = _contents_after_patch(root, normalized_patch, patch_env, Path(temporary))
            keep_originals(root, Path(temporary), preconditions, after)
            try:
                # The private index records the exact whole-file preconditions.
                # ``--index`` rechecks those blobs inside the mutating Git process,
                # without reading or changing the developer's real index.
                _run_git_checked(
                    root=root,
                    args=[*no_filters, "apply", "--index", "--whitespace=nowarn"],
                    input_s=normalized_patch,
                    env=patch_env,
                    fallback="git apply failed",
                )
            except GitError as exc:
                # Git was ended, or stopped by a full disk, while it may have been writing files.
                waiting = [item.path for item in preconditions]  # until they are known to be back
                restored = restore_patched_files(
                    root,
                    Path(temporary),
                    [
                        TouchedFile(item.path, item.content_sha256, item.mode, None, False)
                        for item in preconditions
                    ],
                )
                waiting = [*restored.waiting, *restored.altered]
                if waiting:
                    raise GitError(
                        f"{exc}\nThese files could not be put back as they were. The copies made "
                        f"of them are in {temporary}: {', '.join(waiting)}"
                    ) from exc
                if isinstance(exc, GitTimeoutError):
                    raise
                # If another writer won after our final user-space check, surface
                # the deterministic stale-file contract rather than a generic
                # index mismatch.
                if any(
                    capture_file_precondition(root=root, path=item.path).content_sha256
                    != item.content_sha256
                    for item in preconditions
                ):
                    _assert_patch_preconditions(root, preconditions)
                raise exc
            patch_is_done(Path(temporary))
        finally:
            if not waiting:
                remove_tree(Path(temporary))
    return {"applied": True}
