from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .command_text import command_text
from .git_ops import GitOpsError
from .git_safe import build_git_cmd, build_git_process_env, configured_git_filter_drivers

PatchCaptureStatus = Literal["complete", "partial", "failed"]
CandidatePatchCompleteness = Literal["complete", "partial", "failed"]
CandidateDeltaPathKind = Literal[
    "committed",
    "staged",
    "unstaged",
    "deleted",
    "untracked_material",
    "untracked_generated",
    "unknown_binary_or_large",
    "ignored_generated",
    "ignored_material",
]


@dataclass(frozen=True)
class CandidateDeltaPath:
    path: str
    kind: CandidateDeltaPathKind
    tracked: bool
    classification: str = "unknown"
    size_bytes: int | None = None
    sha256: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "tracked": self.tracked,
            "classification": self.classification,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CandidateDeltaPath:
        return cls(
            path=str(payload.get("path") or ""),
            kind=_delta_path_kind(payload.get("kind")),
            tracked=bool(payload.get("tracked")),
            classification=str(payload.get("classification") or "unknown"),
            size_bytes=_optional_int(payload.get("size_bytes")),
            sha256=str(payload.get("sha256")) if payload.get("sha256") is not None else None,
            reason=str(payload.get("reason")) if payload.get("reason") is not None else None,
        )


@dataclass(frozen=True)
class CandidateEvidenceExclusion:
    path: str
    reason: str
    tracked: bool = False
    classification: str = "runtime_artifact"
    size_bytes: int | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "reason": self.reason,
            "tracked": self.tracked,
            "classification": self.classification,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CandidateEvidenceExclusion:
        return cls(
            path=str(payload.get("path") or ""),
            reason=str(payload.get("reason") or "excluded"),
            tracked=bool(payload.get("tracked")),
            classification=str(payload.get("classification") or "runtime_artifact"),
            size_bytes=_optional_int(payload.get("size_bytes")),
            sha256=str(payload.get("sha256")) if payload.get("sha256") is not None else None,
        )


@dataclass(frozen=True)
class CandidatePatchCaptureResult:
    status: PatchCaptureStatus
    material_patch_complete: bool
    patch_text_sha256: str
    reason_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "material_patch_complete": self.material_patch_complete,
            "patch_text_sha256": self.patch_text_sha256,
            "reason_codes": list(self.reason_codes),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CandidatePatchCaptureResult:
        status = _patch_status(payload.get("status"))
        return cls(
            status=status,
            material_patch_complete=bool(payload.get("material_patch_complete")),
            patch_text_sha256=str(payload.get("patch_text_sha256") or ""),
            reason_codes=_tuple_strs(payload.get("reason_codes")),
        )


@dataclass(frozen=True)
class CandidateWorkingTreeDelta:
    base_revision: str
    final_head_revision: str | None
    head_changed_from_base: bool = False
    commits_ahead_count: int = 0
    raw_changed_paths: tuple[str, ...] = ()
    material_changed_paths: tuple[str, ...] = ()
    excluded_generated_paths: tuple[str, ...] = ()
    omitted_material_paths: tuple[str, ...] = ()
    tracked_changed_paths: tuple[str, ...] = ()
    staged_paths: tuple[str, ...] = ()
    unstaged_paths: tuple[str, ...] = ()
    deleted_paths: tuple[str, ...] = ()
    untracked_material_paths: tuple[str, ...] = ()
    untracked_generated_paths: tuple[str, ...] = ()
    ignored_generated_paths: tuple[str, ...] = ()
    unknown_binary_or_large_paths: tuple[str, ...] = ()
    path_entries: tuple[CandidateDeltaPath, ...] = ()
    excluded_paths: tuple[CandidateEvidenceExclusion, ...] = ()
    omitted_material_entries: tuple[CandidateEvidenceExclusion, ...] = ()
    patch_capture_status: PatchCaptureStatus = "complete"
    material_patch_complete: bool = True
    patch_reason_codes: tuple[str, ...] = ()
    state_descriptors: tuple[str, ...] = ()
    patch_text_sha256: str = ""
    material_changed_file_count: int = 0
    raw_changed_file_count: int = 0
    evidence_filter_policy_version: str = "candidate-working-tree-delta-v1"

    def __post_init__(self) -> None:
        material = _sorted_unique(self.material_changed_paths)
        raw = _sorted_unique(self.raw_changed_paths)
        object.__setattr__(self, "material_changed_paths", material)
        object.__setattr__(self, "raw_changed_paths", raw)
        object.__setattr__(self, "material_changed_file_count", len(material))
        object.__setattr__(self, "raw_changed_file_count", len(raw))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "base_revision": self.base_revision,
            "final_head_revision": self.final_head_revision,
            "head_changed_from_base": self.head_changed_from_base,
            "commits_ahead_count": self.commits_ahead_count,
            "raw_changed_paths": list(self.raw_changed_paths),
            "material_changed_paths": list(self.material_changed_paths),
            "excluded_generated_paths": list(self.excluded_generated_paths),
            "omitted_material_paths": list(self.omitted_material_paths),
            "tracked_changed_paths": list(self.tracked_changed_paths),
            "staged_paths": list(self.staged_paths),
            "unstaged_paths": list(self.unstaged_paths),
            "deleted_paths": list(self.deleted_paths),
            "untracked_material_paths": list(self.untracked_material_paths),
            "untracked_generated_paths": list(self.untracked_generated_paths),
            "ignored_generated_paths": list(self.ignored_generated_paths),
            "unknown_binary_or_large_paths": list(self.unknown_binary_or_large_paths),
            "path_entries": [item.to_dict() for item in self.path_entries],
            "excluded_paths": [item.to_dict() for item in self.excluded_paths],
            "omitted_material_entries": [item.to_dict() for item in self.omitted_material_entries],
            "patch_capture_status": self.patch_capture_status,
            "material_patch_complete": self.material_patch_complete,
            "patch_reason_codes": list(self.patch_reason_codes),
            "state_descriptors": list(self.state_descriptors),
            "patch_text_sha256": self.patch_text_sha256,
            "material_changed_file_count": self.material_changed_file_count,
            "raw_changed_file_count": self.raw_changed_file_count,
            "evidence_filter_policy_version": self.evidence_filter_policy_version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CandidateWorkingTreeDelta:
        return cls(
            base_revision=str(payload.get("base_revision") or ""),
            final_head_revision=(
                str(payload.get("final_head_revision"))
                if payload.get("final_head_revision") is not None
                else None
            ),
            head_changed_from_base=bool(payload.get("head_changed_from_base")),
            commits_ahead_count=_int(payload.get("commits_ahead_count")),
            raw_changed_paths=_tuple_strs(payload.get("raw_changed_paths")),
            material_changed_paths=_tuple_strs(payload.get("material_changed_paths")),
            excluded_generated_paths=_tuple_strs(payload.get("excluded_generated_paths")),
            omitted_material_paths=_tuple_strs(payload.get("omitted_material_paths")),
            tracked_changed_paths=_tuple_strs(payload.get("tracked_changed_paths")),
            staged_paths=_tuple_strs(payload.get("staged_paths")),
            unstaged_paths=_tuple_strs(payload.get("unstaged_paths")),
            deleted_paths=_tuple_strs(payload.get("deleted_paths")),
            untracked_material_paths=_tuple_strs(payload.get("untracked_material_paths")),
            untracked_generated_paths=_tuple_strs(payload.get("untracked_generated_paths")),
            ignored_generated_paths=_tuple_strs(payload.get("ignored_generated_paths")),
            unknown_binary_or_large_paths=_tuple_strs(payload.get("unknown_binary_or_large_paths")),
            path_entries=tuple(
                CandidateDeltaPath.from_dict(item)
                for item in _tuple_dicts(payload.get("path_entries"))
            ),
            excluded_paths=tuple(
                CandidateEvidenceExclusion.from_dict(item)
                for item in _tuple_dicts(payload.get("excluded_paths"))
            ),
            omitted_material_entries=tuple(
                CandidateEvidenceExclusion.from_dict(item)
                for item in _tuple_dicts(payload.get("omitted_material_entries"))
            ),
            patch_capture_status=_patch_status(payload.get("patch_capture_status")),
            material_patch_complete=bool(payload.get("material_patch_complete")),
            patch_reason_codes=_tuple_strs(payload.get("patch_reason_codes")),
            state_descriptors=_tuple_strs(payload.get("state_descriptors")),
            patch_text_sha256=str(payload.get("patch_text_sha256") or ""),
        )


@dataclass(frozen=True)
class CandidateGitState:
    base_ref: str
    head_ref: str | None
    base_ref_available: bool = False
    git_commit_created: bool = False
    status_porcelain: str = ""
    changed_files: tuple[str, ...] = ()
    committed_files: tuple[str, ...] = ()
    staged_files: tuple[str, ...] = ()
    unstaged_files: tuple[str, ...] = ()
    untracked_files: tuple[str, ...] = ()
    patch_text: str = ""
    patch_capture_status: PatchCaptureStatus = "complete"
    reason_codes: tuple[str, ...] = ()
    state_descriptors: tuple[str, ...] = ()
    raw_changed_paths: tuple[str, ...] = ()
    material_changed_paths: tuple[str, ...] = ()
    excluded_generated_paths: tuple[str, ...] = ()
    omitted_material_paths: tuple[str, ...] = ()
    tracked_changed_paths: tuple[str, ...] = ()
    deleted_paths: tuple[str, ...] = ()
    untracked_material_paths: tuple[str, ...] = ()
    untracked_generated_paths: tuple[str, ...] = ()
    unknown_binary_or_large_paths: tuple[str, ...] = ()
    material_patch_complete: bool = True
    patch_text_sha256: str = ""
    material_changed_file_count: int = 0
    raw_changed_file_count: int = 0
    evidence_filter_policy_version: str = "candidate-working-tree-delta-v1"
    working_tree_delta: CandidateWorkingTreeDelta | None = None
    retained_ignored_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        material = _sorted_unique(self.material_changed_paths or self.changed_files)
        raw = _sorted_unique(self.raw_changed_paths or self.changed_files)
        object.__setattr__(self, "changed_files", material)
        object.__setattr__(self, "material_changed_paths", material)
        object.__setattr__(self, "raw_changed_paths", raw)
        object.__setattr__(self, "committed_files", _sorted_unique(self.committed_files))
        object.__setattr__(self, "staged_files", _sorted_unique(self.staged_files))
        object.__setattr__(self, "unstaged_files", _sorted_unique(self.unstaged_files))
        object.__setattr__(self, "untracked_files", _sorted_unique(self.untracked_files))
        object.__setattr__(self, "material_changed_file_count", len(material))
        object.__setattr__(self, "raw_changed_file_count", len(raw))
        if not self.patch_text_sha256:
            object.__setattr__(self, "patch_text_sha256", _sha256_text(self.patch_text))
        if self.working_tree_delta is None:
            object.__setattr__(
                self,
                "working_tree_delta",
                CandidateWorkingTreeDelta(
                    base_revision=self.base_ref,
                    final_head_revision=self.head_ref,
                    head_changed_from_base=self.git_commit_created,
                    raw_changed_paths=raw,
                    material_changed_paths=material,
                    excluded_generated_paths=self.excluded_generated_paths,
                    omitted_material_paths=self.omitted_material_paths,
                    tracked_changed_paths=self.tracked_changed_paths,
                    staged_paths=self.staged_files,
                    unstaged_paths=self.unstaged_files,
                    deleted_paths=self.deleted_paths,
                    untracked_material_paths=self.untracked_material_paths,
                    untracked_generated_paths=self.untracked_generated_paths,
                    unknown_binary_or_large_paths=self.unknown_binary_or_large_paths,
                    patch_capture_status=self.patch_capture_status,
                    material_patch_complete=self.material_patch_complete,
                    patch_reason_codes=self.reason_codes,
                    state_descriptors=self.state_descriptors,
                    patch_text_sha256=self.patch_text_sha256,
                ),
            )

    @property
    def git_status_after(self) -> str:
        return self.status_porcelain

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "base_ref_available": self.base_ref_available,
            "git_commit_created": self.git_commit_created,
            "status_porcelain": self.status_porcelain,
            "git_status_after": self.status_porcelain,
            "changed_files": list(self.changed_files),
            "committed_files": list(self.committed_files),
            "staged_files": list(self.staged_files),
            "unstaged_files": list(self.unstaged_files),
            "untracked_files": list(self.untracked_files),
            "patch_text": self.patch_text,
            "patch_capture_status": self.patch_capture_status,
            "reason_codes": list(self.reason_codes),
            "state_descriptors": list(self.state_descriptors),
            "raw_changed_paths": list(self.raw_changed_paths),
            "material_changed_paths": list(self.material_changed_paths),
            "excluded_generated_paths": list(self.excluded_generated_paths),
            "omitted_material_paths": list(self.omitted_material_paths),
            "tracked_changed_paths": list(self.tracked_changed_paths),
            "deleted_paths": list(self.deleted_paths),
            "untracked_material_paths": list(self.untracked_material_paths),
            "untracked_generated_paths": list(self.untracked_generated_paths),
            "unknown_binary_or_large_paths": list(self.unknown_binary_or_large_paths),
            "material_patch_complete": self.material_patch_complete,
            "retained_ignored_paths": list(self.retained_ignored_paths),
            "patch_text_sha256": self.patch_text_sha256,
            "material_changed_file_count": self.material_changed_file_count,
            "raw_changed_file_count": self.raw_changed_file_count,
            "evidence_filter_policy_version": self.evidence_filter_policy_version,
            "working_tree_delta": (
                self.working_tree_delta.to_dict() if self.working_tree_delta is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CandidateGitState:
        status = str(
            payload.get("status_porcelain")
            if payload.get("status_porcelain") is not None
            else payload.get("git_status_after") or ""
        )
        delta_payload = payload.get("working_tree_delta")
        delta = (
            CandidateWorkingTreeDelta.from_dict(delta_payload)
            if isinstance(delta_payload, dict)
            else None
        )
        patch_status = _patch_status(payload.get("patch_capture_status"))
        return cls(
            base_ref=str(payload.get("base_ref") or ""),
            head_ref=str(payload.get("head_ref")) if payload.get("head_ref") is not None else None,
            base_ref_available=bool(payload.get("base_ref_available") or payload.get("base_ref")),
            git_commit_created=bool(payload.get("git_commit_created")),
            status_porcelain=status,
            changed_files=_tuple_strs(
                payload.get("changed_files")
                if payload.get("changed_files") is not None
                else payload.get("material_changed_paths")
            ),
            committed_files=_tuple_strs(payload.get("committed_files")),
            staged_files=_tuple_strs(payload.get("staged_files")),
            unstaged_files=_tuple_strs(payload.get("unstaged_files")),
            untracked_files=_tuple_strs(payload.get("untracked_files")),
            patch_text=str(payload.get("patch_text") or ""),
            patch_capture_status=patch_status,
            reason_codes=_tuple_strs(payload.get("reason_codes")),
            state_descriptors=_tuple_strs(payload.get("state_descriptors")),
            raw_changed_paths=_tuple_strs(payload.get("raw_changed_paths")),
            material_changed_paths=_tuple_strs(payload.get("material_changed_paths")),
            excluded_generated_paths=_tuple_strs(payload.get("excluded_generated_paths")),
            omitted_material_paths=_tuple_strs(payload.get("omitted_material_paths")),
            tracked_changed_paths=_tuple_strs(payload.get("tracked_changed_paths")),
            deleted_paths=_tuple_strs(payload.get("deleted_paths")),
            untracked_material_paths=_tuple_strs(payload.get("untracked_material_paths")),
            untracked_generated_paths=_tuple_strs(payload.get("untracked_generated_paths")),
            unknown_binary_or_large_paths=_tuple_strs(payload.get("unknown_binary_or_large_paths")),
            material_patch_complete=bool(payload.get("material_patch_complete", True)),
            patch_text_sha256=str(payload.get("patch_text_sha256") or ""),
            evidence_filter_policy_version=str(
                payload.get("evidence_filter_policy_version") or "candidate-working-tree-delta-v1"
            ),
            working_tree_delta=delta,
            retained_ignored_paths=_tuple_strs(payload.get("retained_ignored_paths")),
        )


class WorkspaceSnapshotError(GitOpsError):
    def __init__(self, reason: str, *, paths: tuple[str, ...] = (), detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.paths = paths


def _snapshot_git(
    root: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> str:
    try:
        result = subprocess.run(
            build_git_cmd(root, args, env=env, disable_filters=True),
            env=build_git_process_env(env),
            input=input_text.encode("utf-8") if input_text is not None else None,
            capture_output=True,
            check=False,
        )
        output = result.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceSnapshotError("workspace_snapshot_unreadable") from exc
    if result.returncode:
        raise WorkspaceSnapshotError(
            "workspace_snapshot_git_failed",
            detail=(
                "Git snapshot failed (external Git filters are disabled): "
                + result.stderr.decode("utf-8", errors="replace").strip()
            ),
        )
    return output


def ignored_workspace_paths(root: Path) -> tuple[str, ...]:
    return tuple(
        path.rstrip("/")
        for path in _snapshot_git(
            root, ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"]
        ).split("\0")
        if path
    )


def _check_snapshot_files(root: Path, *, excluded_paths: tuple[str, ...]) -> None:
    """Do not let Git's silent omission of special files prove an empty delta."""
    ignored = ignored_workspace_paths(root)
    excluded = {path.rstrip("/") for path in (*ignored, *excluded_paths) if path}
    # Git's own administrative namespace is not candidate output.
    excluded.add(".git")
    unsupported: list[str] = []
    pending = [root]
    try:
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    relative = path.relative_to(root).as_posix()
                    if relative in excluded:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif not (entry.is_file(follow_symlinks=False) or entry.is_symlink()):
                        unsupported.append(relative)
    except OSError as exc:
        raise WorkspaceSnapshotError("workspace_snapshot_unreadable") from exc
    if unsupported:
        raise WorkspaceSnapshotError("unsupported_workspace_file", paths=tuple(sorted(unsupported)))


def _check_snapshot_filters(root: Path, *, pathspecs: list[str]) -> None:
    # Git status may recognize a size change without converting file content.
    # Resolve attributes against the actual index before a HEAD-based temporary
    # index can lose an index-only .gitattributes fallback.
    try:
        drivers = configured_git_filter_drivers(root)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceSnapshotError("workspace_snapshot_unreadable") from exc
    if not drivers:
        return
    paths = _snapshot_git(
        root,
        [
            "--no-optional-locks",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *pathspecs,
        ],
    )
    attributes = _snapshot_git(
        root, ["check-attr", "-z", "--stdin", "filter"], input_text=paths
    ).split("\0")
    if attributes[-1] != "" or (len(attributes) - 1) % 3:
        raise WorkspaceSnapshotError("workspace_snapshot_unreadable")
    affected = tuple(
        sorted(
            {
                attributes[index]
                for index in range(0, len(attributes) - 1, 3)
                if attributes[index + 2] in drivers
            }
        )
    )
    if affected:
        raise WorkspaceSnapshotError(
            "workspace_snapshot_git_failed",
            paths=affected,
            detail="Git snapshot refused: external Git filters are disabled for isolated workspaces",
        )


def _working_tree_snapshot(
    root: Path, *, base_ref: str, excluded_paths: tuple[str, ...] = ()
) -> str:
    _check_snapshot_files(root, excluded_paths=excluded_paths)
    pathspecs = [".", *(f":(top,exclude,literal){path}" for path in excluded_paths)]
    _check_snapshot_filters(root, pathspecs=pathspecs)
    # A separate index preserves both staged and unstaged parent work. Git handles
    # binary data, modes, names and ignored paths; no filename classifier is used.
    with tempfile.TemporaryDirectory(prefix="alysis-git-snapshot-") as scratch:
        env = build_git_process_env()
        env["GIT_INDEX_FILE"] = os.fspath(Path(scratch) / "index")
        _snapshot_git(root, ["read-tree", base_ref], env=env)
        _snapshot_git(root, ["add", "--all", "--", *pathspecs], env=env)
        tree = _snapshot_git(root, ["write-tree"], env=env).strip()
        gitlinks = tuple(
            entry.split("\t", 1)[1]
            for entry in _snapshot_git(root, ["ls-tree", "-r", "-z", tree]).split("\0")
            if entry.startswith("160000 ") and "\t" in entry
        )
        if gitlinks:
            # A gitlink cannot preserve nested working files in a detached
            # worktree. Refuse instead of advertising an incomplete snapshot.
            raise WorkspaceSnapshotError("unsupported_workspace_submodule", paths=gitlinks)
        return tree


def snapshot_workspace_baseline(
    *, root: Path, parent_head: str, excluded_paths: tuple[str, ...] = ()
) -> str:
    """Return a private commit for a stable parent working state, without moving refs."""
    tree = _working_tree_snapshot(root, base_ref=parent_head, excluded_paths=excluded_paths)
    if tree != _working_tree_snapshot(root, base_ref=parent_head, excluded_paths=excluded_paths):
        raise WorkspaceSnapshotError("workspace_changed_during_snapshot")
    if _snapshot_git(root, ["rev-parse", "HEAD"]).strip() != parent_head:
        raise WorkspaceSnapshotError("workspace_changed_during_snapshot")
    if tree == _snapshot_git(root, ["rev-parse", f"{parent_head}^{{tree}}"]).strip():
        return parent_head
    env = build_git_process_env()
    # Stable metadata makes equal working states against the same HEAD share a
    # baseline identity. commit-tree creates an object, not a parent commit/ref.
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Alysis workspace snapshot"
        env[f"GIT_{role}_EMAIL"] = "snapshot@alysis.invalid"
        env[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00+0000"
    return _snapshot_git(
        root,
        [
            "commit-tree",
            "--no-gpg-sign",
            tree,
            "-p",
            parent_head,
            "-m",
            "Isolated workspace baseline",
        ],
        env=env,
    ).strip()


def capture_isolated_workspace_git_state(
    *, worktree_path: Path, base_ref: str
) -> CandidateGitState:
    """Capture the net child delta, including new binary files, from its baseline."""
    head_ref: str | None = None
    paths: tuple[str, ...] = ()
    try:
        head_ref = _snapshot_git(worktree_path, ["rev-parse", "HEAD"]).strip()
        tree = _working_tree_snapshot(worktree_path, base_ref=head_ref)
        if tree != _working_tree_snapshot(worktree_path, base_ref=head_ref):
            raise WorkspaceSnapshotError("workspace_changed_during_snapshot")
        paths = tuple(
            path
            for path in _snapshot_git(
                worktree_path, ["diff", "--no-renames", "--name-only", "-z", base_ref, tree]
            ).split("\0")
            if path
        )
        patch = _snapshot_git(
            worktree_path,
            [
                "diff",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--no-color",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                base_ref,
                tree,
            ],
        )
        # Ignored parent setup is absent from the initial child worktree. Any
        # ignored child output could be the requested deliverable; preserve it
        # without guessing intent from filenames or embedding it in a patch.
        ignored_paths = ignored_workspace_paths(worktree_path)
    except WorkspaceSnapshotError as exc:
        return CandidateGitState(
            base_ref=base_ref,
            head_ref=head_ref,
            patch_capture_status="failed",
            material_patch_complete=False,
            raw_changed_paths=exc.paths or paths,
            omitted_material_paths=exc.paths or paths,
            reason_codes=(exc.reason,),
        )
    return CandidateGitState(
        base_ref=base_ref,
        head_ref=head_ref,
        base_ref_available=True,
        git_commit_created=head_ref != base_ref,
        patch_text=patch,
        material_changed_paths=paths,
        raw_changed_paths=tuple(sorted(set(paths) | set(ignored_paths))),
        retained_ignored_paths=ignored_paths,
        patch_capture_status="complete" if patch or not paths else "failed",
        material_patch_complete=bool(patch) or not paths,
        evidence_filter_policy_version="isolated-workspace-git-snapshot-v1",
    )


def _run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        build_git_cmd(root, args),
        check=False,
        capture_output=True,
        **command_text(),
        env={
            **os.environ,
            **build_git_process_env(),
        },
    )


def _normalize_rel_path(path: str) -> str:
    normalized = str(path or "").replace("\\", "/").strip().strip("/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _patch_status(value: object) -> PatchCaptureStatus:
    raw = str(value or "complete")
    if raw == "ok":
        return "complete"
    if raw in {"complete", "partial", "failed"}:
        return raw  # type: ignore[return-value]
    return "failed"


def _delta_path_kind(value: object) -> CandidateDeltaPathKind:
    raw = str(value or "untracked_material")
    allowed = {
        "committed",
        "staged",
        "unstaged",
        "deleted",
        "untracked_material",
        "untracked_generated",
        "unknown_binary_or_large",
        "ignored_generated",
        "ignored_material",
    }
    return raw if raw in allowed else "untracked_material"  # type: ignore[return-value]


def _tuple_strs(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        normalized = _normalize_rel_path(value)
        return (normalized,) if normalized else ()
    if not isinstance(value, (list, tuple, set)):
        text = _normalize_rel_path(str(value))
        return (text,) if text else ()
    return _sorted_unique(_normalize_rel_path(str(item)) for item in value if str(item).strip())


def _tuple_dicts(value: object) -> tuple[dict[str, object], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict(item) for item in value if isinstance(item, dict))


def _sorted_unique(values: object) -> tuple[str, ...]:
    if isinstance(values, set):
        iterable = values
    else:
        iterable = values if isinstance(values, (list, tuple, set)) else tuple(values)  # type: ignore[arg-type]
    return tuple(sorted({str(item) for item in iterable if str(item).strip()}))


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
