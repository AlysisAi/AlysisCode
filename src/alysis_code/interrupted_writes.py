"""What a prepared file change left behind when its worker was stopped half-way.

A change is written beside the file and then put in place by renames, so a file is
never half-written. A worker that is ended between two of those renames can still
leave the file missing under its own name, with the original beside it. Every name
such a change uses carries the identity of the change (``operation``), so exactly
its own leftovers are found again: :func:`settle` puts originals back and removes
the rest. It runs in the sandbox, like the change itself.

The host only looks: :func:`left_behind` lists names and :func:`outcome` compares
the files with their state before the change.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import Any

from .host_file_handles import guard_host_mutation, open_host_file_read
from .text_file_encoding import UTF8, encode_text_file
from .tools import fs

SETTLE_TOOL = "fs_settle"
_OPERATION = re.compile(r"[0-9a-f]{16}")
_PACKET = re.compile(r"\.alysis-file-request-([0-9a-f]{16})[0-9a-f]{16}\.json")
# Only its presence counts. What a patch changes is told by the note outside the project.
_STARTED = "files.json"
_EMPTY = hashlib.sha256(b"").hexdigest()


def operation_of_packet(name: str) -> str | None:
    """The identity both sides give the change that arrives in this request file."""
    match = _PACKET.fullmatch(name)
    return match.group(1) if match else None


@dataclass(frozen=True)
class TouchedFile:
    path: str
    # State before the change, as the approval saw it. None: there was no file.
    before: str | None
    mode: int | None
    # Content after the change; None: no file. Unknown for the files of a patch.
    after: str | None
    after_known: bool = True


def touched_files(tool: str, arguments: dict[str, Any]) -> list[TouchedFile]:
    """The files a prepared change concerns; empty when it can't leave one half-way."""

    def touched(condition: Any, path: Any, after: str | None, known: bool = True):
        if not isinstance(path, str) or not isinstance(condition, dict):
            return []
        return [
            TouchedFile(
                path=path,
                before=condition.get("content_sha256"),
                mode=condition.get("mode"),
                after=after,
                after_known=known,
            )
        ]

    path = arguments.get("path")
    condition = arguments.get("precondition")
    if tool in {"fs_write_prepared", "fs_edit_prepared"}:
        text = arguments.get("content" if tool == "fs_write_prepared" else "updated_content")
        try:
            data = encode_text_file(str(text), str(arguments.get("encoding") or UTF8))
        except (LookupError, ValueError):
            return touched(condition, path, None, False)
        return touched(condition, path, hashlib.sha256(data).hexdigest())
    if tool == "fs_delete":
        return touched(condition, path, None)
    if tool in {"fs_move", "fs_copy"}:
        source = arguments.get("source_precondition")
        content = source.get("content_sha256") if isinstance(source, dict) else None
        return [
            *touched(source, arguments.get("source_path"), None if tool == "fs_move" else content),
            *touched(
                arguments.get("destination_precondition"),
                arguments.get("destination_path"),
                content,
            ),
        ]
    if tool == "image_create_bytes" and isinstance(path, str):
        payload = base64.b64decode(str(arguments.get("payload") or ""))
        return [TouchedFile(path, None, None, hashlib.sha256(payload).hexdigest())]
    if tool == "git_apply_patch":
        return [
            file
            for item in arguments.get("preconditions") or []
            if isinstance(item, dict)
            for file in touched(item, item.get("path"), None, False)
        ]
    return []


def _own_siblings(target: Path, operation: str) -> list[Path]:
    try:
        names = os.listdir(target.parent)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [
        target.parent / name
        for name in names
        if fs.private_sibling_of(target.name, name, operation=operation)
    ]


def _own_packets(root: Path, operation: str) -> list[Path]:
    """The request file of the change, which stays when its engine is ended."""
    return [
        path
        for path in root.glob(f".alysis-file-request-{operation}*.json")
        if operation_of_packet(path.name) == operation
    ]


def left_names(root: Path, operation: str, files: list[TouchedFile]) -> list[str]:
    found = [
        *_own_packets(root, operation),
        *root.glob(f"{fs.PATCH_WORK_PREFIX}{operation}-*"),
        *(path for file in files for path in _own_siblings(root / file.path, operation)),
    ]
    return sorted({path.name for path in found})


def left_behind(root: Path, operation: str, files: list[TouchedFile]) -> bool:
    return bool(left_names(root, operation, files))


def _digest(path: Path) -> str:
    with open_host_file_read(path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _original_bytes(copy: Path, file: TouchedFile) -> bytes | None:
    """The content from before the change, or ``None`` if the copy no longer holds it.

    The copy lies in the project, where a command can write, so by now it may be anything: also a
    link or a pipe. ``file`` was noted outside, where no command reaches. Whatever is put back is
    written from these bytes, because the copy itself can still be open elsewhere.
    """
    try:
        if not stat.S_ISREG(copy.lstat().st_mode):
            return None
        with open_host_file_read(copy) as stream:
            data = stream.read()
    except FileNotFoundError:
        return None
    return data if hashlib.sha256(data).hexdigest() == file.before else None


def settle(
    *,
    root: Path,
    operation: str,
    tool: str,
    files: list[dict[str, Any]],
    instructions: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Finish or take back what ``operation`` left.

    ``kept`` names the originals that stay beside a file somebody else has written since,
    ``waiting`` where the content of a file is that could not be put back now, and ``altered``
    the copies that no longer hold what the file held before. Those are never put back: nobody
    allowed their content. ``instructions`` are the files among them that later chats read as
    instructions.
    """
    if _OPERATION.fullmatch(operation) is None:
        raise ValueError("Invalid operation identity")
    targets = [
        (fs._resolve_under_root(root, file.path), file)
        for file in (TouchedFile(**item) for item in files)
    ]
    for target, _ in targets:
        guard_host_mutation(target)
    for packet in _own_packets(root, operation):
        packet.unlink()
    if tool == "git_apply_patch":
        kept, waiting, altered = [], [], []
        for work in root.glob(f"{fs.PATCH_WORK_PREFIX}{operation}-*"):
            if work.is_symlink() or work.is_junction():
                continue  # not made by this change
            restored = restore_patched_files(
                root, work, [file for _, file in targets], keep_beside=True
            )
            kept += restored.kept
            waiting += restored.waiting
            altered += restored.altered
            if not restored.waiting and not restored.altered:
                remove_tree(work)
        return {"kept": kept, "waiting": waiting, "altered": altered}
    moved = None
    if tool == "fs_move" and len(targets) == 2:
        # Without hard links the move is one rename. With them the moved file has
        # both names for an instant, and only the leftover one has to go.
        moved = next(
            (
                sibling
                for sibling in _own_siblings(targets[0][0], operation)
                if sibling.name.endswith(".displaced")
                and targets[1][0].exists()
                and os.path.samefile(sibling, targets[1][0])
            ),
            None,
        )
    kept, waiting, altered = [], [], []
    for target, file in targets:
        siblings = _own_siblings(target, operation)
        copies = [sibling for sibling in siblings if not sibling.name.endswith(".displaced")]
        for sibling in siblings:
            if sibling in copies:
                continue
            if sibling == moved:
                sibling.unlink()
                continue
            if not stat.S_ISREG(sibling.lstat().st_mode):
                altered.append(sibling.name)
                continue
            content = _digest(sibling)
            # The name is reserved with an empty file before the original moves there.
            reserved_only = content == _EMPTY and file.before != _EMPTY
            if not os.path.lexists(target) and not reserved_only:
                if content != file.before:
                    altered.append(sibling.name)
                elif not _put_back(root, target, sibling, file, anew=file.path in instructions):
                    waiting.append(sibling.name)
            elif reserved_only or (
                content == file.before and _is_as_this_change_left_it(target, file)
            ):
                sibling.unlink()
            elif content == file.before and _is_mix_of(target, sibling, copies):
                # Written in place (fs._write_into_file): the old text goes back the same way.
                try:
                    original = _original_bytes(sibling, file)
                    if original is None:
                        raise OSError("The copy changed")
                    with target.open("r+b", buffering=0) as stream:
                        fs.overwrite(stream.fileno(), original)
                except OSError:
                    waiting.append(sibling.name)
                    copies = []  # still needed to know the file again
                else:
                    sibling.unlink()
            else:
                # Somebody wrote the file while it was being replaced, or after that.
                kept.append(sibling.name)
        for copy in copies:
            if copy.is_dir() and not copy.is_symlink():
                altered.append(copy.name)  # not made by this change, which writes files only
            else:
                copy.unlink()
    return {"kept": kept, "waiting": waiting, "altered": altered}


def _put_back(root: Path, target: Path, sibling: Path, file: TouchedFile, *, anew: bool) -> bool:
    """Give a missing file its content again; whether that worked.

    ``anew``: as a new file, because a command may still hold the copy open or have given it
    another name, and could go on writing to the file that way.
    """
    if not anew:
        # The file itself comes back, with its other names, also on a full disk.
        return fs._restore_displaced_no_replace(sibling, target)
    original = _original_bytes(sibling, file)
    if original is None:
        return False
    try:
        _write_original(
            root, target, original, file, fs.capture_file_precondition(root=root, path=file.path)
        )
        sibling.unlink()
    except (fs.FsError, OSError):
        return False
    return True


def _write_original(
    root: Path, target: Path, data: bytes, file: TouchedFile, current: fs.FilePrecondition
) -> None:
    fs._atomic_replace_bytes(target, data, root=root, precondition=current)
    if os.name != "nt" and file.mode is not None:
        target.chmod(file.mode)


def _is_mix_of(target: Path, old: Path, copies: list[Path]) -> bool:
    """Whether every part of the file is from the old text or from a new one, at its place."""
    if not target.is_file() or target.is_symlink():
        return False
    now, before = target.read_bytes(), old.read_bytes()
    for after in (copy.read_bytes() for copy in copies):
        sizes = sorted((len(before), len(after)))
        if sizes[0] <= len(now) <= sizes[1] and all(
            byte in pair for byte, *pair in zip_longest(now, before[: len(now)], after[: len(now)])
        ):
            return True
    return False


def _is_as_this_change_left_it(target: Path, file: TouchedFile) -> bool:
    if not file.after_known or file.after is None:
        return file.after_known  # deleted on purpose; what is there now is somebody's new file
    return target.is_file() and _digest(target) in {file.after, file.before}


def keep_originals(
    root: Path, work: Path, files: list[Any], after: Mapping[str, bytes | None] | None
) -> None:
    """Copy what a patch is about to change, so that an ended Git can be taken back.

    Git removes a file and writes it anew, one after the other. ``after`` is what it will have
    written (``None``: no file), or ``None`` as a whole when that can't be told beforehand.
    """
    originals = work / "originals"
    originals.mkdir()
    for number, file in enumerate(files):
        if file.exists:
            with open_host_file_read(root / file.path) as stream:
                (originals / str(number)).write_bytes(stream.read())
        data = after.get(file.path) if after is not None else None
        if data is not None:
            (originals / f"{number}.after").write_bytes(data)
    # Written last: while it is missing, Git has not started.
    (work / _STARTED).touch()


def patch_is_done(work: Path) -> None:
    """Git has written every file: from here on there is nothing to take back."""
    (work / _STARTED).unlink()


@dataclass(frozen=True)
class RestoredFiles:
    kept: list[str]
    waiting: list[str]
    altered: list[str]


def restore_patched_files(
    root: Path, work: Path, files: list[TouchedFile], *, keep_beside: bool = False
) -> RestoredFiles:
    """Give the files of a patch whose Git was ended the content they had before.

    Only what Git left is replaced: a missing file, or the new content or its beginning. Anything
    else somebody wrote since, and it stays. ``keep_beside`` puts the original next to it. A file
    that can't be written now doesn't keep the others from being put back. ``files`` are in the
    order in which ``keep_originals`` got them.
    """
    if not (work / _STARTED).exists():
        return RestoredFiles([], [], [])
    kept, waiting, altered = [], [], []
    for number, file in enumerate(files):
        if (work / "originals" / f"{number}.done").exists():
            continue
        original = work / "originals" / str(number)
        try:
            if file.before is not None and _original_bytes(original, file) is None:
                current = fs.capture_file_precondition(root=root, path=file.path)
                gone = not current.exists or _is_from_git(
                    fs._resolve_under_root(root, file.path), original.with_suffix(".after")
                )
                if gone and current.content_sha256 != file.before:
                    altered.append(f"{file.path} ({original.relative_to(work.parent).as_posix()})")
                continue
            beside = _restore_patched_file(root, file, original, keep_beside=keep_beside)
            _settled(original)
        except (fs.FsError, OSError):
            waiting.append(f"{file.path} ({original.relative_to(work.parent).as_posix()})")
        else:
            kept += beside
    return RestoredFiles(kept, waiting, altered)


def _settled(original: Path) -> None:
    """Whatever is written to this file from now on is new work, also while another one waits.

    A new name needs no room, unlike a note on a disk that may be full."""
    for copy in (original, original.with_suffix(".after")):
        if copy.exists():
            copy.rename(original.with_suffix(".done"))
            return


def _restore_patched_file(
    root: Path, file: TouchedFile, original: Path, *, keep_beside: bool
) -> list[str]:
    target = fs._resolve_under_root(root, file.path)
    current = fs.capture_file_precondition(root=root, path=file.path)
    if current.content_sha256 == file.before:
        return []
    if current.exists and not _is_from_git(target, original.with_suffix(".after")):
        if file.before is None or not keep_beside:
            return []
        data = _original_or_error(original, file)
        beside = fs._private_sibling(target, ".displaced")
        descriptor = os.open(
            beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        if os.name != "nt" and file.mode is not None:
            beside.chmod(file.mode)
        return [beside.name]
    if file.before is None:
        fs.fs_delete(root=root, path=file.path, precondition=current)
        return []
    _write_original(root, target, _original_or_error(original, file), file, current)
    return []


def _original_or_error(original: Path, file: TouchedFile) -> bytes:
    data = _original_bytes(original, file)
    if data is None:
        raise fs.FsError(f"The copy of {file.path} changed")
    return data


def _is_from_git(target: Path, after: Path) -> bool:
    if after.is_symlink() or not after.is_file():
        return False
    with open_host_file_read(target) as stream:
        return after.read_bytes().startswith(stream.read())


def remove_tree(folder: Path) -> None:
    # Git writes its objects read-only, which Windows refuses to delete.
    for directory, _, names in os.walk(folder):
        for name in names:
            os.chmod(
                Path(directory, name), stat.S_IREAD | stat.S_IWRITE, follow_symlinks=os.name == "nt"
            )
    shutil.rmtree(folder)


def outcome(root: Path, files: list[TouchedFile]) -> str:
    """What is true of the files now, for the model that asked for the change."""
    unchanged, finished, unclear = [], [], []
    for file in files:
        try:
            now = fs.capture_file_precondition(root=root, path=file.path).content_sha256
        except (fs.FsError, OSError):
            unclear.append(file.path)
            continue
        if now == file.before:
            unchanged.append(file)
        elif file.after_known and now == file.after:
            finished.append(file)
        else:
            unclear.append(file.path)
    if unclear:
        return (
            f"Read {', '.join(unclear)} before going on: the content is neither what it was "
            "before nor what this step was to write."
        )
    pending = [file for file in unchanged if not file.after_known or file.after != file.before]
    if finished and not pending:
        return (
            f"The change to {', '.join(file.path for file in finished)} is complete, although "
            "the step was stopped before it could say so. Read the result before going on."
        )
    if finished:
        return (
            f"Only part of it was done: {', '.join(file.path for file in finished)} changed, "
            f"{', '.join(file.path for file in pending)} did not."
        )
    names = ", ".join(file.path for file in files)
    state = (
        f"{names} is as it was before" if len(files) == 1 else f"{names} are as they were before"
    )
    return f"Nothing was saved: {state}. The same step can be tried again."
