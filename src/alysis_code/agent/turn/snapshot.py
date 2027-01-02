from __future__ import annotations

import logging
import os
import stat
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path
from time import monotonic
from typing import Any

from ...git_safe import build_git_cmd, build_git_process_env, git_listing_may_apply
from ...linked_folders import link_above, walk_without_links
from ...runtime_artifacts import is_runtime_artifact_path
from ...sandbox_bookkeeping import (
    capture_instruction_creations,
    command_file_signature,
    is_reservation_file,
)

_SHELL_MUTATION_SNAPSHOT_METADATA_PREFIX = "meta"


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _has_git_worktree(root: Path) -> bool:
    return (root / ".git").exists() or any(
        (p / ".git").is_file() or (p / ".git" / "HEAD").is_file() for p in root.parents
    )


def _list_git_workspace_snapshot_paths(
    root: Path, *, deadline: float | None = None
) -> set[str] | None:
    if not git_listing_may_apply(root):
        return None
    try:
        proc = subprocess.run(
            build_git_cmd(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]),
            check=False,
            capture_output=True,
            env=build_git_process_env(),
            **({"timeout": _remaining(deadline)} if deadline is not None else {}),
        )
    except TimeoutError:
        if deadline is not None:
            raise
        return None
    except OSError:
        if deadline is not None and _has_git_worktree(root):
            raise
        return None
    if proc.returncode != 0:
        if deadline is not None and _has_git_worktree(root):
            raise OSError("Cannot enumerate workspace")

        return None

    paths: set[str] = set()
    linked_folders: dict[str, str | None] = {}
    stdout = proc.stdout or b""
    raw_items: list[str | bytes]
    if isinstance(stdout, str):
        raw_items = stdout.split("\0")
    else:
        raw_items = stdout.split(b"\0")
    for raw_item in raw_items:
        _remaining(deadline)
        if not raw_item:
            continue
        raw_path = (
            raw_item
            if isinstance(raw_item, str)
            else raw_item.decode("utf-8", errors="surrogateescape")
        )
        # Git's names are exact. Read as a hint in a text, "[id]/page.tsx" would lose its bracket.
        path = raw_path.rstrip("/")
        if is_runtime_artifact_path(path, root=root):
            continue
        if link_above(root, path, linked_folders):
            continue  # Git for Windows enters a junction, and what is behind it is another place.
        paths.add(path)
    return paths


def _walk_workspace_snapshot_paths(root: Path, *, deadline: float | None = None) -> set[str]:
    root_resolved = root.resolve()
    paths: set[str] = set()

    def on_error(error: OSError) -> None:
        raise error

    for current_root, dirnames, filenames in walk_without_links(
        root_resolved, onerror=on_error if deadline is not None else None
    ):
        _remaining(deadline)
        rel_dir = Path(current_root).relative_to(root_resolved).as_posix()
        kept_dirnames: list[str] = []
        for dirname in dirnames:
            _remaining(deadline)
            rel_candidate = dirname if rel_dir == "." else f"{rel_dir}/{dirname}"
            if is_runtime_artifact_path(rel_candidate, root=root):
                continue
            kept_dirnames.append(dirname)
        dirnames[:] = kept_dirnames
        for filename in filenames:
            _remaining(deadline)
            rel_candidate = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if is_runtime_artifact_path(rel_candidate, root=root):
                continue
            paths.add(rel_candidate)
    return paths


def _workspace_snapshot_signature(path: str | Path, *, strict: bool = False) -> str | None:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        if strict:
            raise
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return command_file_signature(info)


def _snapshot_workspace_for_command_mutation_detection(
    root: Path, *, deadline: float | None = None
) -> dict[str, str]:
    options = {"deadline": deadline} if deadline is not None else {}
    candidate_paths = _list_git_workspace_snapshot_paths(root, **options)
    if candidate_paths is None:
        candidate_paths = _walk_workspace_snapshot_paths(root, **options)
    snapshot: dict[str, str] = {}
    prefix = os.path.join(root, "")  # A path object for each file costs more than the look at it.
    for rel_path in sorted(candidate_paths):
        _remaining(deadline)
        signature = _workspace_snapshot_signature(
            prefix + rel_path.replace("/", os.sep),
            **({"strict": True} if deadline is not None else {}),
        )
        if signature is None:
            continue
        snapshot[rel_path] = signature
    _remaining(deadline)
    return snapshot


def _without_ignored(snapshot: dict[str, str], ignored_paths: set[str]) -> dict[str, str]:
    if not ignored_paths:
        return dict(snapshot)
    return {
        rel_path: signature
        for rel_path, signature in snapshot.items()
        if not _path_matches_snapshot_ignore(rel_path, ignored_paths=ignored_paths)
    }


def _path_matches_snapshot_ignore(
    rel_path: str,
    *,
    ignored_paths: set[str],
) -> bool:
    return any(
        rel_path == ignored or rel_path.startswith(f"{ignored}/") for ignored in ignored_paths
    )


def _normalize_snapshot_ignore_paths(root: Path, paths: Iterable[Path]) -> set[str]:
    ignored: set[str] = set()
    resolved_root = root.resolve()
    for path in paths:
        try:
            rel_path = path.resolve().relative_to(resolved_root)
        except ValueError:
            continue
        if rel_path.parts:
            ignored.add(rel_path.as_posix())
    return ignored


def _detect_command_mutation_paths(
    *,
    before: dict[str, str],
    after: dict[str, str],
) -> list[str]:
    changed = {
        rel_path
        for rel_path in (set(before) | set(after))
        if before.get(rel_path) != after.get(rel_path)
    }
    return sorted(changed)


def _run_with_command_mutation_detection(
    *,
    root: Path,
    enabled: bool,
    ignored_paths: Iterable[Path] = (),
    operation: Callable[[], Any],
    pre_snapshot_sink: Callable[[dict[str, str]], None] | None = None,
    post_snapshot_sink: Callable[[dict[str, str]], None] | None = None,
) -> tuple[Any, list[str]]:
    if not enabled:
        return operation(), []
    ignored = _normalize_snapshot_ignore_paths(root, ignored_paths)
    before_snapshot = _without_ignored(
        _snapshot_workspace_for_command_mutation_detection(root), ignored
    )
    if pre_snapshot_sink is not None:
        pre_snapshot_sink(before_snapshot)
    with capture_instruction_creations(root) as created:
        result = operation()
    for receipt in created:
        # Existing baseline paths are never rewritten. Signatures come from the
        # retained exclusive-creation handle, before the native child runs.
        if not _path_matches_snapshot_ignore(receipt.relative_path, ignored_paths=ignored):
            before_snapshot.setdefault(receipt.relative_path, receipt.signature)
    full_after = _snapshot_workspace_for_command_mutation_detection(root)
    after_snapshot = _without_ignored(full_after, ignored)
    if post_snapshot_sink is not None:
        # The sink receives the full unfiltered mapping. Nothing from this
        # private observation is added to the tool result or model context.
        try:
            post_snapshot_sink(full_after)
        except Exception:
            logging.getLogger(__name__).warning("Post-command snapshot observer unavailable")
    for rel_path in set(before_snapshot) | set(after_snapshot):
        # An empty reservation the engine itself took back, or made, while
        # this ran is not something the command did. Only those exact files
        # count: one that was written to is another file to this check, and
        # one the engine made but did not remove itself is not excused.
        before, after = before_snapshot.get(rel_path), after_snapshot.get(rel_path)
        if (
            before != after
            and (before is None or is_reservation_file(root / rel_path, before, removed=True))
            and (after is None or is_reservation_file(root / rel_path, after, removed=False))
        ):
            before_snapshot.pop(rel_path, None)
            after_snapshot.pop(rel_path, None)
    return (
        result,
        _detect_command_mutation_paths(
            before=before_snapshot,
            after=after_snapshot,
        ),
    )
